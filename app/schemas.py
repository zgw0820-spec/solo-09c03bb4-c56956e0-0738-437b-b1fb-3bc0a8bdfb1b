"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


# ---------- 构建登记 ----------

class FileManifest(BaseModel):
    """一个文件在构建登记时声明的可执行行与分支。

    分支用二元组 [源行号, 目标行号] 表示，与 coverage.py 的 arcs 概念一致。
    """

    path: str = Field(..., min_length=1)
    executable_lines: list[int] = Field(default_factory=list)
    branches: list[list[int]] = Field(default_factory=list)

    def normalized_branches(self) -> list[tuple[int, int]]:
        return [(int(src), int(dst)) for src, dst in self.branches]


class BuildManifestRequest(BaseModel):
    build_id: str = Field(..., min_length=1)
    expected_shards: int = Field(..., gt=0)
    # CI 可选附带的指纹：标识代码版本、测试配置与分片方案。
    # 跨构建复用要求来源与目标登记了同一指纹。
    fingerprint: str | None = Field(default=None, min_length=1)
    files: list[FileManifest] = Field(default_factory=list)


class BuildResponse(BaseModel):
    build_id: str
    expected_shards: int
    registered_files: int
    fingerprint: str | None = None


# ---------- 报告上报 ----------

class ReportUploadRequest(BaseModel):
    """上报体：分片号、尝试号 + coverage.py 风格 JSON（顶层 files）。"""

    build_id: str = Field(..., min_length=1)
    shard: int = Field(..., ge=0)
    attempt: int = Field(..., ge=1)
    files: dict[str, "CoverageFile"]


class CoverageFile(BaseModel):
    # coverage.py: executed_lines 含已执行行；executed_branches 为命中的 arc 列表
    executed_lines: list[int] = Field(default_factory=list)
    executed_branches: list[list[int]] = Field(default_factory=list)
    # 允许携带但本服务不依赖的 coverage.py 原生字段
    summary: dict | None = None
    missing_lines: list[int] | None = None
    excluded_lines: list[int] | None = None
    missing_branches: list[list[int]] | None = None


class ReportAccepted(BaseModel):
    build_id: str
    shard: int
    attempt: int
    status: str  # accepted | superseded_attempt | duplicate_unchanged
    previous_attempt: int | None = None
    # 被替换报告的来源：run=实跑，reuse=复用（首次实跑接替复用报告时为 reuse）
    previous_origin: str | None = None
    files_in_report: int


# ---------- 跨构建分片复用 ----------

class ReuseRequest(BaseModel):
    """把来源构建中已实跑完成的分片复用到目标构建（路径参数）。"""

    source_build_id: str = Field(..., min_length=1)
    shards: list[int] = Field(..., min_length=1)

    @field_validator("shards")
    @classmethod
    def _shards_wellformed(cls, v: list[int]) -> list[int]:
        if any(s < 0 for s in v):
            raise ValueError("分片号必须为非负整数")
        if len(set(v)) != len(v):
            raise ValueError("分片号列表存在重复")
        return v


class ReusedShard(BaseModel):
    shard: int
    source_attempt: int  # 复用时刻来源构建该分片生效的尝试号


class ReuseResponse(BaseModel):
    build_id: str
    source_build_id: str
    status: str  # reused
    reused_shards: list[ReusedShard]
    expected_shards: int
    received_shards: int
    complete: bool
    coverage_version: int


# ---------- 查询 ----------

class UncoveredItem(BaseModel):
    kind: str  # line | branch
    line_no: int
    branch_no: int | None = None  # 分支的目标行号


class UncoveredResponse(BaseModel):
    build_id: str
    path: str
    complete: bool
    expected_shards: int
    received_shards: int
    coverage_version: int
    uncovered_lines: list[int]
    uncovered_branches: list[list[int]]


class BuildStatus(BaseModel):
    build_id: str
    expected_shards: int
    received_shards: int
    complete: bool
    coverage_version: int
    fingerprint: str | None = None
    shards: list["ShardStatus"]


class ShardStatus(BaseModel):
    shard: int
    attempt: int
    origin: str = "run"  # run=实跑 | reuse=复用
    # 仅 origin='reuse' 时有值：来源构建与复用时刻来源生效的尝试号
    source_build_id: str | None = None
    source_attempt: int | None = None
    received_at: str


ReportUploadRequest.model_rebuild()
BuildStatus.model_rebuild()
