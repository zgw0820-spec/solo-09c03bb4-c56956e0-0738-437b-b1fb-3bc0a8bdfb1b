# Coverage Collector

CI 合入前的覆盖收集服务：用 FastAPI 接收 [coverage.py](https://coverage.readthedocs.io/)
的 JSON 报告，按 **构建 / 分片 / 尝试号** 存入 SQLite，并在所有预期分片收齐后，
按文件返回未覆盖的行与分支。

## 核心语义

1. **先登记，后上报**：`POST /builds` 登记一个构建的预期分片数，以及每个文件的
   可执行行（`executable_lines`）与分支（`branches`，`[源行, 目标行]` 二元组）。
   未覆盖项始终以登记内容为准，上报数据只提供“命中”事实。
2. **收齐才可查**：已收到的分片数达到 `expected_shards` 前，未覆盖查询返回
   `complete=false` 且不给出明细，避免拿不完整数据阻塞/误导 CI。
3. **上报带分片号与尝试号**：
   `POST /builds/{build_id}/shards/{shard}/attempts/{attempt}`，请求体为
   `coverage json` 的原始产物（顶层 `files`，取其中 `executed_lines` 与
   `executed_branches`，其余字段忽略）。
4. **换报规则**：
   - 已生效的尝试只接受**更高尝试号**替代；更旧尝试号返回 `409`，当前结果不动；
   - **同号重发幂等**：返回 `duplicate_unchanged`，不删不写、结果不变。
5. **换报只影响该分片命中过的文件**：事务内仅删除/重建该分片自己的命中明细，
   其他分片数据不触碰。某条行/分支只有在失去**最后一份命中**时，才会在聚合
   结果中变回未覆盖。
6. **事务化与旧版可读**：换报在单个 `BEGIN IMMEDIATE` 事务内完成，配合 SQLite
   WAL，事务进行中读请求始终看到完整旧版；事务失败自动回滚，继续沿用旧版。
7. **跨构建分片复用**（CI 中断后另开构建补跑）：
   `POST /builds/{build_id}/reuse` 提交来源构建与要复用的分片号列表。
   - 登记时 CI 可附**指纹**（标识代码、测试配置与分片方案）；两个构建都须登记
     **同一指纹**，且预期分片数一致、登记的**文件清单（可执行行与分支）完全相同**；
   - 所选分片在**来源须有实跑生效的报告**（复用报告不能再次复用），
     在**目标须尚无报告**；
   - **整批生效**：全部校验与写入在一个事务内完成，任一校验失败或写入异常
     都整体回滚，目标构建保持不变；
   - 复用是**快照拷贝**：复用报告计入收齐，构建状态注明来源构建与尝试号；
     来源之后换报不影响目标；
   - 目标分片**首次实跑上报即接替**复用报告（任意合法尝试号均可），
     从这次上报起按本轮尝试号走换报规则；
   - 成功复用与接替都会**推进目标构建的覆盖版本号**（`coverage_version`
     为显式单调计数器，每次有效变更 +1）。

## 数据模型（SQLite）

| 表 | 作用 |
| --- | --- |
| `builds` | 构建 ID、预期分片数、可选指纹、覆盖版本计数器 |
| `build_files` | 登记的每文件可执行行/分支（未覆盖判定基准） |
| `reports` | 每个分片当前生效的尝试号（每分片至多一行）；`origin` 区分实跑/复用，复用时记录来源构建与来源尝试号 |
| `coverage_rows` | 各分片报告的命中明细（行/分支），换报时整体替换该分片部分；复用时从来源快照拷贝 |

旧版库文件打开时自动补列（`fingerprint`、`coverage_version`、`origin`、
`source_build_id`、`source_attempt`），可直接沿用已有 SQLite 库升级。

## API 一览

| 方法与路径 | 说明 |
| --- | --- |
| `GET /health` | 健康检查 |
| `POST /builds` | 登记构建（预期分片 + 文件清单，可附指纹 `fingerprint`） |
| `GET /builds/{build_id}` | 构建收齐状态、各分片生效尝试号与来源（实跑/复用）、覆盖版本号 |
| `GET /builds/{build_id}/files` | 登记过的文件列表 |
| `POST /builds/{build_id}/shards/{shard}/attempts/{attempt}` | 上报/换报；对复用中的分片首次实跑即接替 |
| `POST /builds/{build_id}/reuse` | 从来源构建整批复用指定分片（事务化，拒绝/失败时目标不变） |
| `GET /builds/{build_id}/uncovered/{path}` | 按文件查未覆盖行与分支 |

交互式文档：服务启动后访问 `http://localhost:8000/docs`。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 服务监听 http://localhost:8000，SQLite 数据持久化在 coverage-data 卷的 /data/coverage.db
```

## 本地运行（无 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
COVERAGE_DB_PATH=./data/coverage.db uvicorn app.main:app --host 0.0.0.0 --port 8000
```

环境变量：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `COVERAGE_DB_PATH` | `/data/coverage.db` | SQLite 数据库路径 |
| `COVERAGE_BUSY_TIMEOUT_MS` | `5000` | 写锁等待毫秒数，超时返回 503 提示重试 |

## 演示换报全流程

`demo/requests.sh` 是一组可直接执行的 curl 请求，覆盖：登记 → 未收齐拦截 →
两份分片收齐 → 旧版基线 → 同号重发幂等 → 旧尝试号被拒 → 高尝试号换报 →
未覆盖项翻转。

```bash
./demo/requests.sh
# 换报前后对比（src/calc.py）：
#   旧版：uncovered_lines=[4]，uncovered_branches=[[3,4]]
#   换报：uncovered_lines=[7]，uncovered_branches=[[3,5]]
#   （行4获得命中消失；行7与分支3->5失去最后一份命中，变回未覆盖）
```

`demo/coverage_reports/` 下是 coverage.py 风格的示例报告。

## 演示跨构建复用与接替

`demo/reuse_requests.sh` 演示 CI 中断后另开构建补跑的完整流程：
登记来源构建（附指纹）并跑完分片 → 另开目标构建（同一指纹与文件清单）→
整批复用已完成分片（计入收齐、状态注明来源构建与尝试号）→ 其余分片实跑
补跑收齐 → 来源换报不影响目标（快照）→ 目标分片首次实跑接替复用报告 →
此后按本轮尝试号换报；另附指纹不一致、批内越界整体拒绝、目标分片已有
报告等负向演示。

```bash
./demo/reuse_requests.sh
# 关键观察点（src/calc.py）：
#   复用后目标：uncovered_lines=[7]（与来源 attempt2 快照一致）
#   来源换报全覆盖后：来源 []，目标仍 [7]（快照隔离）
#   目标实跑接替（attempt1 全覆盖）：uncovered_lines=[]
#   目标 attempt2 部分覆盖换报：uncovered_lines=[4,6,7]
#   coverage_version 随复用、补跑、接替、换报逐步 +1
```

复用 API 请求示例：

```bash
curl -X POST http://localhost:8000/builds/demo-dst-001/reuse \
  -H 'Content-Type: application/json' \
  -d '{"source_build_id": "demo-src-001", "shards": [0]}'
```

## 测试

```bash
pip install -r requirements.txt
pytest -q
```

测试覆盖：登记幂等与冲突、收齐门禁、同号重发、旧号拒绝、换报命中翻转、
分片越界、畸形报告、事务失败回滚沿用旧版、WAL 下换报期间读到完整旧版、
并发换报串行化；跨构建复用的指纹/分片数/文件清单校验、整批原子性
（拒绝与写入失败均回滚）、复用快照隔离、复用计入收齐、首次实跑接替与
本轮尝试号换报、链式复用拒绝、旧版库文件自动迁移。

## 目录结构

```
app/
  config.py           # 环境变量配置
  db.py               # SQLite 连接、WAL、建表、旧库补列迁移、写事务
  schemas.py          # Pydantic 请求/响应模型
  coverage_parser.py  # coverage.py JSON 解析与校验
  repository.py       # 登记/换报/复用/查询核心逻辑
  main.py             # FastAPI 路由
demo/                 # 演示请求脚本（换报、跨构建复用与接替）与示例报告
tests/                # pytest 套件
```

## 已知限制 / 待补

- 单实例 + 单 SQLite 文件，未做多副本水平扩展（WAL 已支持单实例内读写并发）。
- 构建登记不可变更、不设过期清理；长期运行需要补 TTL/归档策略。
- 指纹由 CI 生成，服务只比对两构建登记值是否相等，不校验指纹与代码/
  测试配置的真实对应关系；未登记指纹的构建（含旧版库里的历史构建）
  不能参与复用。
- 复用不可单独撤销：目标分片的复用报告只能被该分片首次实跑上报接替。
- 上报文件路径若不在登记清单中，其命中会被保存但不参与未覆盖判定
  （未覆盖以登记基准为准），目前仅静默接受，可考虑加告警。
- 未接入鉴权，默认假定运行在可信 CI 内网。
- `Dockerfile`/`docker-compose.yml` 已提供并通过 YAML 与构建步骤静态核对，
  但当前开发沙箱无 Docker 守护进程，未做实际镜像构建验证（本地已用等价
  uvicorn 启动方式实测全部流程）。
