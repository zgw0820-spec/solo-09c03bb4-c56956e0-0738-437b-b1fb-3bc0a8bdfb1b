#!/usr/bin/env bash
# 演示“CI 中断后另开构建补跑”的跨构建分片复用与接替流程（纯 curl，可直接执行）。
#
# 用法：
#   ./demo/reuse_requests.sh            # 默认 http://localhost:8000
#   BASE_URL=http://other:8000 ./demo/reuse_requests.sh
#   BUILD_SRC=src-x BUILD_DST=dst-x ./demo/reuse_requests.sh   # 换构建 ID 重复演示
#
# 流程：
#   1. 登记来源构建（带指纹：标识代码、测试配置与分片方案）并跑完两个分片
#   2. 登记目标构建（同一指纹、同一文件清单）——模拟中断后另开的补跑构建
#   3. 复用来源已完成的 shard0；shard1 实跑补跑 -> 收齐
#   4. 来源之后换报 -> 目标不受影响（复用是快照）
#   5. 目标 shard0 首次实跑 -> 接替复用报告，此后按本轮尝试号换报
#   6. 负向演示：指纹不一致 / 批内越界整体拒绝 / 目标分片已有报告
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
HERE="$(cd "$(dirname "$0")" && pwd)"
SRC="${BUILD_SRC:-demo-src-001}"
DST="${BUILD_DST:-demo-dst-001}"

hr() { printf '\n========== %s ==========\n' "$1"; }

hr "1. 登记来源构建 $SRC（附指纹）"
sed "s/demo-src-001/$SRC/" "$HERE/manifest_source.json" | \
curl -sS -X POST "$BASE_URL/builds" -H 'Content-Type: application/json' -d @- | jq .

hr "2a. 来源 shard 0：attempt 1 -> attempt 2 换报（生效 attempt 2，缺行7与分支3->5）"
curl -sS -X POST "$BASE_URL/builds/$SRC/shards/0/attempts/1" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_attempt1.json" | jq -c .
curl -sS -X POST "$BASE_URL/builds/$SRC/shards/0/attempts/2" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_attempt2.json" | jq -c .

hr "2b. 来源 shard 1 / attempt 1 -> 来源构建收齐"
curl -sS -X POST "$BASE_URL/builds/$SRC/shards/1/attempts/1" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard1_attempt1.json" | jq -c .
curl -sS "$BASE_URL/builds/$SRC" | jq '{complete, coverage_version, shards: [.shards[] | {shard, attempt, origin}]}'

hr "3. 登记目标构建 $DST（同一指纹、同一文件清单）"
sed "s/demo-dst-001/$DST/" "$HERE/manifest_target.json" | \
curl -sS -X POST "$BASE_URL/builds" -H 'Content-Type: application/json' -d @- | jq .

hr "4. 复用来源 shard 0 -> 目标（整批 API：POST /builds/$DST/reuse）"
curl -sS -X POST "$BASE_URL/builds/$DST/reuse" \
  -H 'Content-Type: application/json' \
  -d "{\"source_build_id\": \"$SRC\", \"shards\": [0]}" | jq .

hr "5. 目标状态：复用报告计入收齐进度，并注明来源构建与尝试号"
curl -sS "$BASE_URL/builds/$DST" | jq '{complete, coverage_version, shards}'

hr "6. 目标 shard 1 实跑补跑 attempt 1 -> 收齐"
curl -sS -X POST "$BASE_URL/builds/$DST/shards/1/attempts/1" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard1_attempt1.json" | jq -c .
curl -sS "$BASE_URL/builds/$DST" | jq '{complete, coverage_version}'

hr "7. 目标未覆盖项（与来源 attempt2 快照一致：行7、分支3->5 未覆盖）"
curl -sS "$BASE_URL/builds/$DST/uncovered/src/calc.py" | jq '{complete, coverage_version, uncovered_lines, uncovered_branches}'

hr "8. 来源换报 shard0 attempt3（全覆盖）-> 目标不受影响（复用是快照）"
curl -sS -X POST "$BASE_URL/builds/$SRC/shards/0/attempts/3" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_full.json" | jq -c .
echo "来源 uncovered_lines: $(curl -sS "$BASE_URL/builds/$SRC/uncovered/src/calc.py" | jq -c .uncovered_lines)"
echo "目标 uncovered_lines: $(curl -sS "$BASE_URL/builds/$DST/uncovered/src/calc.py" | jq -c .uncovered_lines)  <- 仍为 [7]"

hr "9. 目标 shard0 首次实跑 attempt1（全覆盖）-> 接替复用报告（previous_origin=reuse）"
curl -sS -X POST "$BASE_URL/builds/$DST/shards/0/attempts/1" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_full.json" | jq .
curl -sS "$BASE_URL/builds/$DST" | jq '{complete, coverage_version, shards: [.shards[] | {shard, attempt, origin, source_build_id, source_attempt}]}'
curl -sS "$BASE_URL/builds/$DST/uncovered/src/calc.py" | jq '{coverage_version, uncovered_lines, uncovered_branches}'

hr "10. 接替后按本轮尝试号换报：同号重发 -> duplicate_unchanged"
curl -sS -X POST "$BASE_URL/builds/$DST/shards/0/attempts/1" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_full.json" | jq -c .

hr "11. 目标 shard0 attempt2（部分覆盖）-> 换报生效，未覆盖项翻转"
curl -sS -X POST "$BASE_URL/builds/$DST/shards/0/attempts/2" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_rerun_attempt2.json" | jq -c .
curl -sS "$BASE_URL/builds/$DST/uncovered/src/calc.py" | jq '{coverage_version, uncovered_lines, uncovered_branches}'

hr "12. 更旧尝试号 attempt1 -> 期望 409，当前结果不动"
curl -sS -o /dev/null -w 'HTTP %{http_code}\n' -X POST \
  "$BASE_URL/builds/$DST/shards/0/attempts/1" \
  -H 'Content-Type: application/json' -d @"$HERE/coverage_reports/shard0_full.json"

hr "13a. 负向：指纹不一致的构建拒绝复用 -> 期望 409"
sed "s/demo-dst-001/demo-dst-badfp/" "$HERE/manifest_target.json" | \
  sed 's/shards:2-v1/shards:2-OTHER/' | \
curl -sS -X POST "$BASE_URL/builds" -H 'Content-Type: application/json' -d @- > /dev/null
curl -sS -X POST "$BASE_URL/builds/demo-dst-badfp/reuse" \
  -H 'Content-Type: application/json' \
  -d "{\"source_build_id\": \"$SRC\", \"shards\": [0]}" | jq -c .

hr "13b. 负向：批内含越界分片 -> 整批拒绝，目标一个分片都不写入"
sed "s/demo-dst-001/demo-dst-atomic/" "$HERE/manifest_target.json" | \
curl -sS -X POST "$BASE_URL/builds" -H 'Content-Type: application/json' -d @- > /dev/null
curl -sS -X POST "$BASE_URL/builds/demo-dst-atomic/reuse" \
  -H 'Content-Type: application/json' \
  -d "{\"source_build_id\": \"$SRC\", \"shards\": [0, 5]}" | jq -c .
echo "拒绝后 demo-dst-atomic 已收分片数: $(curl -sS "$BASE_URL/builds/demo-dst-atomic" | jq .received_shards)（应为 0）"

hr "13c. 负向：目标分片已有报告，再复用 -> 期望 409"
curl -sS -X POST "$BASE_URL/builds/$DST/reuse" \
  -H 'Content-Type: application/json' \
  -d "{\"source_build_id\": \"$SRC\", \"shards\": [0]}" | jq -c .

hr "完成：复用 -> 快照隔离 -> 实跑接替 -> 本轮尝试号换报 全流程"
