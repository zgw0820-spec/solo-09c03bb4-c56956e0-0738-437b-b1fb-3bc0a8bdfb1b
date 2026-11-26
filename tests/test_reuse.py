"""跨构建分片复用：校验、原子性、快照隔离与接替语义测试。"""

from __future__ import annotations

import pytest

FP = "git:abc123|cfg:py311|shards:2"

FILES = [
    {
        "path": "src/calc.py",
        "executable_lines": [1, 2, 3, 4, 5, 6, 7],
        "branches": [[3, 4], [3, 5], [6, 7]],
    },
    {"path": "src/util.py", "executable_lines": [1, 2, 3], "branches": []},
]

# 来源 shard0 attempt2 的生效内容：缺行 7 与分支 3->5
SRC_SHARD0_A2 = {
    "files": {
        "src/calc.py": {
            "executed_lines": [1, 2, 3, 4, 5, 6],
            "executed_branches": [[3, 4], [6, 7]],
        }
    }
}
SRC_SHARD0_A1 = {
    "files": {
        "src/calc.py": {
            "executed_lines": [1, 2, 3, 5, 6, 7],
            "executed_branches": [[3, 5], [6, 7]],
        }
    }
}
SRC_SHARD1_A1 = {
    "files": {
        "src/util.py": {"executed_lines": [1, 2, 3], "executed_branches": []}
    }
}
# 目标补跑 shard0 的实跑报告：全覆盖
RERUN_FULL = {
    "files": {
        "src/calc.py": {
            "executed_lines": [1, 2, 3, 4, 5, 6, 7],
            "executed_branches": [[3, 4], [3, 5], [6, 7]],
        }
    }
}


def _register(client, build_id, fingerprint=FP, files=None, expected_shards=2):
    body = {
        "build_id": build_id,
        "expected_shards": expected_shards,
        "files": FILES if files is None else files,
    }
    if fingerprint is not None:
        body["fingerprint"] = fingerprint
    return client.post("/builds", json=body)


def _upload(client, build, shard, attempt, body):
    return client.post(
        f"/builds/{build}/shards/{shard}/attempts/{attempt}", json=body
    )


def _reuse(client, target, source, shards):
    return client.post(
        f"/builds/{target}/reuse",
        json={"source_build_id": source, "shards": shards},
    )


@pytest.fixture()
def source_done(client):
    """来源构建：shard0 生效 attempt2，shard1 生效 attempt1，已收齐。"""
    assert _register(client, "src").status_code == 201
    assert _upload(client, "src", 0, 1, SRC_SHARD0_A1).status_code == 200
    assert _upload(client, "src", 0, 2, SRC_SHARD0_A2).status_code == 200
    assert _upload(client, "src", 1, 1, SRC_SHARD1_A1).status_code == 200
    return client


# ------------------------------------------------------------ 正向流程

def test_reuse_partial_then_real_run_completes_build(client, source_done):
    """CI 中断后另开构建：复用已完成分片，其余分片实跑补跑。"""
    _register(client, "dst")

    r = _reuse(client, "dst", "src", [0])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "reused"
    assert body["reused_shards"] == [{"shard": 0, "source_attempt": 2}]
    assert body["received_shards"] == 1
    assert body["complete"] is False

    # 构建状态注明来源构建与尝试号
    status = client.get("/builds/dst").json()
    shard0 = status["shards"][0]
    assert shard0["origin"] == "reuse"
    assert shard0["source_build_id"] == "src"
    assert shard0["source_attempt"] == 2
    assert shard0["attempt"] == 2

    # 其余分片实跑补跑后收齐（复用报告计入收齐）
    assert _upload(client, "dst", 1, 1, SRC_SHARD1_A1).status_code == 200
    status = client.get("/builds/dst").json()
    assert status["complete"] is True

    # 未覆盖结果与来源构建一致（复用的是来源 attempt2 的快照）
    unc = client.get("/builds/dst/uncovered/src/calc.py").json()
    assert unc["complete"] is True
    assert unc["uncovered_lines"] == [7]
    assert unc["uncovered_branches"] == [[3, 5]]


def test_reuse_all_shards_completes_without_real_run(client, source_done):
    _register(client, "dst")
    r = _reuse(client, "dst", "src", [0, 1])
    assert r.status_code == 200
    assert r.json()["complete"] is True
    status = client.get("/builds/dst").json()
    assert status["received_shards"] == 2
    assert all(s["origin"] == "reuse" for s in status["shards"])
    # 收齐后即可查未覆盖，无需任何实跑
    unc = client.get("/builds/dst/uncovered/src/util.py").json()
    assert unc["complete"] is True
    assert unc["uncovered_lines"] == []


def test_reuse_and_supersede_advance_coverage_version(client, source_done):
    _register(client, "dst")
    v0 = client.get("/builds/dst").json()["coverage_version"]

    _reuse(client, "dst", "src", [0])
    v1 = client.get("/builds/dst").json()["coverage_version"]
    assert v1 > v0, "成功复用应推进覆盖版本"

    # 首次实跑接替复用报告：即使尝试号小于来源生效尝试号也接受
    r = _upload(client, "dst", 0, 1, RERUN_FULL)
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "accepted"
    assert body["previous_attempt"] == 2
    assert body["previous_origin"] == "reuse"

    v2 = client.get("/builds/dst").json()["coverage_version"]
    assert v2 > v1, "接替复用报告应推进覆盖版本"

    shard0 = client.get("/builds/dst").json()["shards"][0]
    assert shard0["origin"] == "run"
    assert shard0["attempt"] == 1
    assert shard0["source_build_id"] is None
    assert shard0["source_attempt"] is None


def test_supersede_then_new_round_attempt_rules(client, source_done):
    """接替后按本轮尝试号换报：同号幂等、更旧拒绝、更高接受。"""
    _register(client, "dst")
    _reuse(client, "dst", "src", [0])  # 来源生效 attempt=2

    # 本轮首次实跑 attempt1 接替（不受来源 attempt2 约束）
    assert _upload(client, "dst", 0, 1, RERUN_FULL).status_code == 200

    # 同号重发幂等
    r = _upload(client, "dst", 0, 1, RERUN_FULL)
    assert r.json()["status"] == "duplicate_unchanged"

    # 更高尝试号换报生效
    partial = {
        "files": {"src/calc.py": {"executed_lines": [1, 2, 3, 5],
                                  "executed_branches": [[3, 5]]}}
    }
    assert _upload(client, "dst", 0, 2, partial).status_code == 200

    # 更旧尝试号被拒
    assert _upload(client, "dst", 0, 1, RERUN_FULL).status_code == 409

    # 聚合内容以本轮 attempt2 为准
    _upload(client, "dst", 1, 1, SRC_SHARD1_A1)
    unc = client.get("/builds/dst/uncovered/src/calc.py").json()
    assert unc["uncovered_lines"] == [4, 6, 7]
    assert unc["uncovered_branches"] == [[3, 4], [6, 7]]


def test_source_rereport_after_reuse_does_not_affect_target(client, source_done):
    """复用是快照：来源之后换报不影响目标。"""
    _register(client, "dst")
    _reuse(client, "dst", "src", [0, 1])
    before = client.get("/builds/dst/uncovered/src/calc.py").json()
    assert before["uncovered_lines"] == [7]

    # 来源换报为全覆盖
    _upload(client, "src", 0, 3, RERUN_FULL)
    src_unc = client.get("/builds/src/uncovered/src/calc.py").json()
    assert src_unc["uncovered_lines"] == []

    after = client.get("/builds/dst/uncovered/src/calc.py").json()
    assert after == before
    assert after["uncovered_lines"] == [7]


# ------------------------------------------------------------ 校验拒绝

def test_reuse_requires_same_fingerprint(client, source_done):
    _register(client, "dst-bad", fingerprint="git:other|cfg:py311|shards:2")
    r = _reuse(client, "dst-bad", "src", [0])
    assert r.status_code == 409
    assert "指纹" in r.json()["detail"]


def test_reuse_requires_fingerprint_on_both_builds(client, source_done):
    _register(client, "dst-nofp", fingerprint=None)
    r = _reuse(client, "dst-nofp", "src", [0])
    assert r.status_code == 409

    # 来源无指纹同样拒绝
    _register(client, "src-nofp", fingerprint=None)
    _upload(client, "src-nofp", 0, 1, SRC_SHARD0_A1)
    _register(client, "dst2")
    r = _reuse(client, "dst2", "src-nofp", [0])
    assert r.status_code == 409


def test_reuse_requires_identical_manifest(client, source_done):
    changed_lines = [dict(FILES[0], executable_lines=[1, 2, 3]), FILES[1]]
    _register(client, "dst-lines", files=changed_lines)
    assert _reuse(client, "dst-lines", "src", [0]).status_code == 409

    changed_branches = [dict(FILES[0], branches=[[3, 4]]), FILES[1]]
    _register(client, "dst-branches", files=changed_branches)
    assert _reuse(client, "dst-branches", "src", [0]).status_code == 409

    _register(client, "dst-shards", expected_shards=3)
    assert _reuse(client, "dst-shards", "src", [0]).status_code == 409


def test_reuse_source_shard_must_have_real_run_report(client, source_done):
    # 来源分片无报告
    _register(client, "src-empty")
    _register(client, "dst")
    r = _reuse(client, "dst", "src-empty", [0])
    assert r.status_code == 409

    # 链式复用拒绝：dst 从 src 复用后，third 不能再从 dst 复用同一分片
    _reuse(client, "dst", "src", [0])
    _register(client, "third")
    r = _reuse(client, "third", "dst", [0])
    assert r.status_code == 409
    assert "复用报告" in r.json()["detail"]


def test_reuse_target_shard_must_be_empty(client, source_done):
    _register(client, "dst")
    _upload(client, "dst", 0, 1, SRC_SHARD0_A1)
    r = _reuse(client, "dst", "src", [0])
    assert r.status_code == 409
    assert "已有报告" in r.json()["detail"]


def test_reuse_same_build_rejected(client, source_done):
    assert _reuse(client, "src", "src", [0]).status_code == 409


def test_reuse_unknown_builds_404(client, source_done):
    assert _reuse(client, "nope", "src", [0]).status_code == 404
    _register(client, "dst")
    assert _reuse(client, "dst", "nope", [0]).status_code == 404


def test_reuse_request_validation(client, source_done):
    _register(client, "dst")
    # 空列表 / 重复 / 负数 -> 422
    assert _reuse(client, "dst", "src", []).status_code == 422
    assert _reuse(client, "dst", "src", [0, 0]).status_code == 422
    assert _reuse(client, "dst", "src", [-1]).status_code == 422
    # 越界 -> 409
    assert _reuse(client, "dst", "src", [2]).status_code == 409


# ------------------------------------------------------------ 整批原子性

def test_reuse_batch_is_atomic_on_rejection(client, source_done):
    """整批生效：批内任一分片不满足条件，目标一个分片都不写入。"""
    _register(client, "dst")
    _upload(client, "dst", 1, 1, SRC_SHARD1_A1)  # shard1 已有报告

    r = _reuse(client, "dst", "src", [0, 1])
    assert r.status_code == 409

    status = client.get("/builds/dst").json()
    # 目标保持原样：只有原先的 shard1，shard0 未被写入
    assert [s["shard"] for s in status["shards"]] == [1]
    assert status["shards"][0]["origin"] == "run"

    # 批内含越界分片同样整体不生效
    _register(client, "dst2")
    assert _reuse(client, "dst2", "src", [0, 5]).status_code == 409
    assert client.get("/builds/dst2").json()["received_shards"] == 0


def test_reuse_batch_rolls_back_on_write_failure(client, source_done):
    """写入中途失败：事务回滚，目标不变。"""
    from app import repository
    from app.db import get_conn

    _register(client, "dst")
    before = client.get("/builds/dst").json()

    def boom(_tx, _build_id):
        raise RuntimeError("模拟写入失败")

    # 在写库完成后、提交前制造异常，验证整体回滚
    import app.repository as repo_module

    original = repo_module._bump_coverage_version
    repo_module._bump_coverage_version = boom
    try:
        with pytest.raises(RuntimeError):
            repository.reuse_shards(get_conn(), "dst", "src", [0, 1])
    finally:
        repo_module._bump_coverage_version = original

    after = client.get("/builds/dst").json()
    assert after == before
    assert after["received_shards"] == 0


# ------------------------------------------------------------ 旧库迁移

OLD_SCHEMA = """
CREATE TABLE builds (
    build_id        TEXT PRIMARY KEY,
    expected_shards INTEGER NOT NULL CHECK (expected_shards > 0),
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE build_files (
    build_id        TEXT NOT NULL REFERENCES builds(build_id) ON DELETE CASCADE,
    path            TEXT NOT NULL,
    kind            TEXT NOT NULL CHECK (kind IN ('line', 'branch')),
    line_no         INTEGER NOT NULL,
    branch_no       INTEGER,
    UNIQUE (build_id, path, kind, line_no, branch_no)
);
CREATE TABLE reports (
    build_id    TEXT NOT NULL REFERENCES builds(build_id) ON DELETE CASCADE,
    shard       INTEGER NOT NULL CHECK (shard >= 0),
    attempt     INTEGER NOT NULL CHECK (attempt >= 1),
    received_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (build_id, shard)
);
CREATE TABLE coverage_rows (
    build_id  TEXT NOT NULL REFERENCES builds(build_id) ON DELETE CASCADE,
    shard     INTEGER NOT NULL,
    path      TEXT NOT NULL,
    kind      TEXT NOT NULL CHECK (kind IN ('line', 'branch')),
    line_no   INTEGER NOT NULL,
    branch_no INTEGER,
    UNIQUE (build_id, shard, path, kind, line_no, branch_no)
);
"""


def test_existing_db_file_is_migrated(client, tmp_path):
    """沿用已有 SQLite 库：旧版库文件打开后自动补列，新旧功能均可用。"""
    import sqlite3

    from app.db import reset_for_tests

    db_path = str(tmp_path / "old.db")
    legacy = sqlite3.connect(db_path)
    legacy.executescript(OLD_SCHEMA)
    # 旧版数据：一个无指纹的构建，一条实跑报告
    legacy.execute(
        "INSERT INTO builds (build_id, expected_shards) VALUES ('legacy', 1)"
    )
    legacy.execute(
        "INSERT INTO build_files VALUES ('legacy', 'a.py', 'line', 1, NULL)"
    )
    legacy.execute(
        "INSERT INTO reports (build_id, shard, attempt) VALUES ('legacy', 0, 1)"
    )
    legacy.execute(
        "INSERT INTO coverage_rows VALUES ('legacy', 0, 'a.py', 'line', 1, NULL)"
    )
    legacy.commit()
    legacy.close()

    reset_for_tests(db_path)  # 新代码打开旧库：触发补列迁移

    # 旧数据可读：origin 默认为 run，覆盖版本从 0 起步
    status = client.get("/builds/legacy").json()
    assert status["complete"] is True
    assert status["fingerprint"] is None
    assert status["shards"][0]["origin"] == "run"
    assert status["shards"][0]["source_build_id"] is None
    unc = client.get("/builds/legacy/uncovered/a.py").json()
    assert unc["uncovered_lines"] == []

    # 迁移后的库上，登记指纹 + 复用全流程可用
    _register(client, "mig-src")
    _register(client, "mig-dst")
    _upload(client, "mig-src", 0, 1, SRC_SHARD0_A1)
    _upload(client, "mig-src", 1, 1, SRC_SHARD1_A1)
    r = _reuse(client, "mig-dst", "mig-src", [0, 1])
    assert r.status_code == 200
    assert r.json()["complete"] is True

    # 无指纹的旧构建不能作为复用来源
    _register(client, "mig-dst2", expected_shards=1, files=[FILES[0]])
    assert _reuse(client, "mig-dst2", "legacy", [0]).status_code == 409
