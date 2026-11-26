"""数据访问、换报与跨构建复用核心逻辑。

换报规则（全部在单个 SQLite 写事务内完成）：

1. 同号重发：不删除、不写入、不改任何结果，返回 ``duplicate_unchanged``。
2. 更高尝试号：删除该分片旧报告的命中明细，写入新报告明细并更新 attempts，
   成功后整体切换；事务期间读请求通过 WAL 看到完整旧版，异常回滚沿用旧版。
3. 更低尝试号：拒绝（``superseded_attempt``），当前生效报告不动。
4. 当前生效为复用报告时：该分片首次实跑上报（任意合法尝试号）直接接替，
   之后按本轮尝试号走上述规则。

“某行/分支是否覆盖”按全部已收齐（或当前已收到）分片的命中明细聚合：
只有当一条目失去最后一份命中时，它才会从未覆盖状态的视角变回未覆盖——
换报只删旧报告 + 加新报告，聚合结果天然满足这一性质。

跨构建复用（CI 中断后另开构建补跑）：

- 两个构建须登记同一指纹（代码/测试配置/分片方案），预期分片数一致，
  且登记的文件清单（可执行行与分支）完全相同；
- 所选分片在来源须有实跑生效的报告（复用报告不能再被复用），
  在目标须尚无报告；
- 整批在一个事务内校验并写入：任一校验失败或写入异常都整体回滚，
  目标构建保持不变；
- 复用是快照拷贝：来源之后的换报不影响目标；复用报告计入收齐，
  并在构建状态中标明来源构建与尝试号；
- 成功复用与复用被接替都会推进目标构建的覆盖版本号。
"""

from __future__ import annotations

import sqlite3

from .db import write_transaction
from .schemas import BuildManifestRequest, CoverageFile, ReportUploadRequest


class ConflictError(Exception):
    """与既有数据冲突（构建已登记、分片号越界、尝试号过旧等）。"""


class NotFoundError(Exception):
    """构建不存在。"""


# ---------------------------------------------------------------- 构建登记

def register_build(conn: sqlite3.Connection, manifest: BuildManifestRequest) -> int:
    with write_transaction(conn) as tx:
        exists = tx.execute(
            "SELECT 1 FROM builds WHERE build_id = ?", (manifest.build_id,)
        ).fetchone()
        if exists is not None:
            raise ConflictError(f"构建 {manifest.build_id} 已登记，登记不可修改")

        tx.execute(
            "INSERT INTO builds (build_id, expected_shards, fingerprint) "
            "VALUES (?, ?, ?)",
            (manifest.build_id, manifest.expected_shards, manifest.fingerprint),
        )

        file_rows: list[tuple] = []
        for f in manifest.files:
            for line_no in dict.fromkeys(f.executable_lines):  # 去重保序
                file_rows.append((manifest.build_id, f.path, "line", line_no, None))
            for src, dst in dict.fromkeys(f.normalized_branches()):
                file_rows.append(
                    (manifest.build_id, f.path, "branch", src, dst)
                )
        tx.executemany(
            "INSERT INTO build_files (build_id, path, kind, line_no, branch_no) "
            "VALUES (?, ?, ?, ?, ?)",
            file_rows,
        )
        return len(manifest.files)


def get_build(conn: sqlite3.Connection, build_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM builds WHERE build_id = ?", (build_id,)
    ).fetchone()


def get_shard_attempt(
    conn: sqlite3.Connection, build_id: str, shard: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM reports WHERE build_id = ? AND shard = ?",
        (build_id, shard),
    ).fetchone()


def build_status(conn: sqlite3.Connection, build_id: str) -> dict:
    build = get_build(conn, build_id)
    if build is None:
        raise NotFoundError(f"构建 {build_id} 不存在")
    shard_rows = conn.execute(
        "SELECT shard, attempt, origin, source_build_id, source_attempt, "
        "received_at FROM reports WHERE build_id = ? ORDER BY shard",
        (build_id,),
    ).fetchall()
    return {
        "build_id": build_id,
        "expected_shards": build["expected_shards"],
        "received_shards": len(shard_rows),
        "complete": len(shard_rows) >= build["expected_shards"],
        "coverage_version": build["coverage_version"],
        "fingerprint": build["fingerprint"],
        "shards": [dict(r) for r in shard_rows],
    }


def _bump_coverage_version(tx: sqlite3.Connection, build_id: str) -> None:
    """覆盖数据版本号 +1：每次有效变更（接受上报/换报、复用、接替）调用。"""
    tx.execute(
        "UPDATE builds SET coverage_version = coverage_version + 1 "
        "WHERE build_id = ?",
        (build_id,),
    )


# ---------------------------------------------------------------- 报告换报

def _file_hit_rows(
    build_id: str, shard: int, files: dict[str, CoverageFile]
) -> list[tuple]:
    rows: list[tuple] = []
    for path, data in files.items():
        for line_no in dict.fromkeys(data.executed_lines):
            rows.append((build_id, shard, path, "line", line_no, None))
        for src, dst in dict.fromkeys(
            (b[0], b[1]) for b in data.executed_branches
        ):
            rows.append((build_id, shard, path, "branch", src, dst))
    return rows


def replace_report(
    conn: sqlite3.Connection, req: ReportUploadRequest
) -> dict:
    """登记/替换一份分片报告，返回事务结果说明。"""
    with write_transaction(conn) as tx:
        build = get_build(tx, req.build_id)
        if build is None:
            raise NotFoundError(f"构建 {req.build_id} 不存在，请先登记")
        if not (0 <= req.shard < build["expected_shards"]):
            raise ConflictError(
                f"分片号 {req.shard} 越界：该构建预期 "
                f"0..{build['expected_shards'] - 1}"
            )

        current = get_shard_attempt(tx, req.build_id, req.shard)
        previous_attempt = current["attempt"] if current else None
        previous_origin = current["origin"] if current else None

        if current is not None and current["origin"] == "run":
            # 实跑生效报告：按尝试号裁决。
            if req.attempt < current["attempt"]:
                raise ConflictError(
                    f"分片 {req.shard} 已生效尝试号 {current['attempt']}，"
                    f"拒绝更旧的尝试号 {req.attempt}（只接受更高尝试号换报）"
                )
            if req.attempt == current["attempt"]:
                # 同号重发：幂等，不改任何结果。
                return {
                    "build_id": req.build_id,
                    "shard": req.shard,
                    "attempt": req.attempt,
                    "status": "duplicate_unchanged",
                    "previous_attempt": previous_attempt,
                    "previous_origin": previous_origin,
                    "files_in_report": len(req.files),
                }
        # 当前生效为复用报告时，首次实跑上报（任意合法尝试号）直接接替，
        # 从这次上报起按本轮尝试号换报。

        # 更高尝试号（或首次上报、接替复用）：只动该分片自己的明细。
        # 行/分支失去的仅是这份旧报告的命中；其他分片的命中原样保留，
        # 因此条目只有在失去最后一份命中时才会在聚合中变回未覆盖。
        tx.execute(
            "DELETE FROM coverage_rows WHERE build_id = ? AND shard = ?",
            (req.build_id, req.shard),
        )
        hit_rows = _file_hit_rows(req.build_id, req.shard, req.files)
        tx.executemany(
            "INSERT INTO coverage_rows "
            "(build_id, shard, path, kind, line_no, branch_no) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            hit_rows,
        )
        # 实跑上报一律落为 origin='run' 并清掉复用来源标记。
        tx.execute(
            "INSERT INTO reports (build_id, shard, attempt, origin, "
            "source_build_id, source_attempt) "
            "VALUES (?, ?, ?, 'run', NULL, NULL) "
            "ON CONFLICT(build_id, shard) DO UPDATE SET "
            "attempt = excluded.attempt, origin = 'run', "
            "source_build_id = NULL, source_attempt = NULL, "
            "received_at = datetime('now')",
            (req.build_id, req.shard, req.attempt),
        )
        _bump_coverage_version(tx, req.build_id)
        return {
            "build_id": req.build_id,
            "shard": req.shard,
            "attempt": req.attempt,
            "status": "accepted",
            "previous_attempt": previous_attempt,
            "previous_origin": previous_origin,
            "files_in_report": len(req.files),
        }


# ---------------------------------------------------------------- 跨构建复用

def _manifests_match(
    tx: sqlite3.Connection, build_a: str, build_b: str
) -> bool:
    """两个构建登记的文件清单（含可执行行与分支）是否完全一致。"""
    row = tx.execute(
        """
        SELECT COUNT(*) AS c FROM (
            SELECT path, kind, line_no, branch_no FROM (
                SELECT path, kind, line_no, branch_no FROM build_files
                WHERE build_id = ?
                EXCEPT
                SELECT path, kind, line_no, branch_no FROM build_files
                WHERE build_id = ?
            )
            UNION ALL
            SELECT path, kind, line_no, branch_no FROM (
                SELECT path, kind, line_no, branch_no FROM build_files
                WHERE build_id = ?
                EXCEPT
                SELECT path, kind, line_no, branch_no FROM build_files
                WHERE build_id = ?
            )
        )
        """,
        (build_a, build_b, build_b, build_a),
    ).fetchone()
    return row["c"] == 0


def reuse_shards(
    conn: sqlite3.Connection,
    target_build_id: str,
    source_build_id: str,
    shards: list[int],
) -> dict:
    """把来源构建的已实跑分片复用到目标构建，整批在一个事务内生效。

    校验（任一失败即整体回滚，目标不变）：
    两构建存在且不同、登记同一指纹、预期分片数一致、文件清单一致；
    所选分片在来源有实跑生效报告、在目标尚无报告。
    """
    with write_transaction(conn) as tx:
        target = get_build(tx, target_build_id)
        if target is None:
            raise NotFoundError(f"目标构建 {target_build_id} 不存在，请先登记")
        source = get_build(tx, source_build_id)
        if source is None:
            raise NotFoundError(f"来源构建 {source_build_id} 不存在")
        if source_build_id == target_build_id:
            raise ConflictError("来源构建与目标构建不能是同一构建")

        if not source["fingerprint"] or not target["fingerprint"]:
            raise ConflictError(
                "两个构建都须在登记时附带指纹才能复用"
                f"（来源={source['fingerprint']!r}，目标={target['fingerprint']!r}）"
            )
        if source["fingerprint"] != target["fingerprint"]:
            raise ConflictError(
                "两个构建登记的指纹不一致，拒绝复用："
                f"来源={source['fingerprint']!r}，目标={target['fingerprint']!r}"
            )
        if source["expected_shards"] != target["expected_shards"]:
            raise ConflictError(
                "两个构建的预期分片数不一致："
                f"来源={source['expected_shards']}，目标={target['expected_shards']}"
            )
        if not _manifests_match(tx, source_build_id, target_build_id):
            raise ConflictError(
                "两个构建登记的文件清单（可执行行与分支）不一致，拒绝复用"
            )

        expected = target["expected_shards"]
        for shard in shards:
            if not (0 <= shard < expected):
                raise ConflictError(
                    f"分片号 {shard} 越界：预期 0..{expected - 1}"
                )

        # 先完成全部校验再写入，保证整批生效、拒绝时目标不变。
        source_reports: dict[int, sqlite3.Row] = {}
        for shard in shards:
            src = get_shard_attempt(tx, source_build_id, shard)
            if src is None:
                raise ConflictError(
                    f"来源构建 {source_build_id} 的分片 {shard} 尚无报告，"
                    f"只有实跑生效的报告才能复用"
                )
            if src["origin"] != "run":
                raise ConflictError(
                    f"来源构建 {source_build_id} 的分片 {shard} 生效的是复用报告"
                    f"（来自 {src['source_build_id']}），复用报告不能再次复用，"
                    f"请直接从实跑构建复用"
                )
            if get_shard_attempt(tx, target_build_id, shard) is not None:
                raise ConflictError(
                    f"目标构建 {target_build_id} 的分片 {shard} 已有报告，"
                    f"复用只适用于尚无报告的分片"
                )
            source_reports[shard] = src

        reused: list[dict] = []
        for shard in shards:
            src = source_reports[shard]
            # 快照拷贝命中明细：此后来源换报不影响目标。
            tx.execute(
                "INSERT INTO coverage_rows "
                "(build_id, shard, path, kind, line_no, branch_no) "
                "SELECT ?, shard, path, kind, line_no, branch_no "
                "FROM coverage_rows WHERE build_id = ? AND shard = ?",
                (target_build_id, source_build_id, shard),
            )
            tx.execute(
                "INSERT INTO reports (build_id, shard, attempt, origin, "
                "source_build_id, source_attempt) VALUES (?, ?, ?, 'reuse', ?, ?)",
                (
                    target_build_id,
                    shard,
                    src["attempt"],
                    source_build_id,
                    src["attempt"],
                ),
            )
            reused.append({"shard": shard, "source_attempt": src["attempt"]})

        _bump_coverage_version(tx, target_build_id)
        status = build_status(tx, target_build_id)
        return {
            "build_id": target_build_id,
            "source_build_id": source_build_id,
            "status": "reused",
            "reused_shards": reused,
            "expected_shards": status["expected_shards"],
            "received_shards": status["received_shards"],
            "complete": status["complete"],
            "coverage_version": status["coverage_version"],
        }


# ---------------------------------------------------------------- 未覆盖查询

def list_uncovered(
    conn: sqlite3.Connection, build_id: str, path: str
) -> dict:
    build = get_build(conn, build_id)
    if build is None:
        raise NotFoundError(f"构建 {build_id} 不存在")

    status = build_status(conn, build_id)
    if not status["complete"]:
        # 未收齐：按要求不提供逐文件未覆盖结果。
        return {
            "build_id": build_id,
            "path": path,
            "complete": False,
            "expected_shards": build["expected_shards"],
            "received_shards": status["received_shards"],
            "coverage_version": status["coverage_version"],
            "uncovered_lines": [],
            "uncovered_branches": [],
        }

    registered = conn.execute(
        "SELECT kind, line_no, branch_no FROM build_files "
        "WHERE build_id = ? AND path = ?",
        (build_id, path),
    ).fetchall()
    if not registered:
        raise NotFoundError(
            f"构建 {build_id} 的登记文件中没有 {path}，"
            f"未覆盖项以登记的可执行行/分支为准"
        )

    # 只统计当前各分片生效报告对该文件的命中。
    hits: set[tuple[str, int, int | None]] = {
        (r["kind"], r["line_no"], r["branch_no"])
        for r in conn.execute(
            "SELECT DISTINCT kind, line_no, branch_no FROM coverage_rows "
            "WHERE build_id = ? AND path = ?",
            (build_id, path),
        ).fetchall()
    }

    uncovered_lines: list[int] = []
    uncovered_branches: list[list[int]] = []
    for row in registered:
        key = (row["kind"], row["line_no"], row["branch_no"])
        if key in hits:
            continue
        if row["kind"] == "line":
            uncovered_lines.append(row["line_no"])
        else:
            uncovered_branches.append([row["line_no"], row["branch_no"]])

    uncovered_lines.sort()
    uncovered_branches.sort()
    return {
        "build_id": build_id,
        "path": path,
        "complete": True,
        "expected_shards": build["expected_shards"],
        "received_shards": status["received_shards"],
        "coverage_version": status["coverage_version"],
        "uncovered_lines": uncovered_lines,
        "uncovered_branches": uncovered_branches,
    }


def list_build_files(conn: sqlite3.Connection, build_id: str) -> list[str]:
    build = get_build(conn, build_id)
    if build is None:
        raise NotFoundError(f"构建 {build_id} 不存在")
    return [
        r["path"]
        for r in conn.execute(
            "SELECT DISTINCT path FROM build_files WHERE build_id = ? ORDER BY path",
            (build_id,),
        ).fetchall()
    ]
