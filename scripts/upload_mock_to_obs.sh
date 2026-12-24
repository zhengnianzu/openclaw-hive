#!/usr/bin/env bash
# 把 LLM-mock-server 的**运行时**文件上传到 OBS，供 hive.py 下发到每个沙箱。
#
# 用法：
#   scripts/upload_mock_to_obs.sh [版本目录名]        # 默认 0916
#
# 落点： obs://s3-asset-b-hd-cce-aifm-nlp-exp/task_data/src/llm-mock-server/<版本>/
# 对应 job 里的 mock.obs_dir = task_data/src/llm-mock-server/<版本>
#
# 为什么只传运行时文件：mock_llm_server.mjs 直接 import ./src/*.ts，靠 Node 22+ 的
# 类型擦除执行，**纯标准库、零依赖、零构建**。tests/、src/bin.ts、src/invariant.ts、
# tsconfig.json、tsdown.config.ts、README* 都是 dev-only，传上去只会拖慢下载。
#
# 换一版剧本（agent.json/sim.json/eval.json 随任务场景变）就换目录名，
# job 里 mock.obs_dir 指哪个用哪个，不必重建镜像。
set -euo pipefail

SRC="${MOCK_SRC:?请设置 MOCK_SRC 指向 llm-mock-server 目录}"
BUCKET="${MOCK_BUCKET:-obs://s3-asset-b-hd-cce-aifm-nlp-exp}"
SCRIPT_DIR_SRC="${MOCK_SCRIPTS:-$SRC/examples/scripts}"
OBSUTIL="${OBSUTIL:-obsutil}"

VER="${1:-0916}"
DST="$BUCKET/task_data/src/llm-mock-server/$VER"

for f in mock_llm_server.mjs package.json src/cli.ts src/index.ts src/script.ts; do
    [ -f "$SRC/$f" ] || { echo "缺少 $SRC/$f" >&2; exit 1; }
done
[ -d "$SCRIPT_DIR_SRC" ] || { echo "缺少剧本目录 $SCRIPT_DIR_SRC" >&2; exit 1; }
ls "$SCRIPT_DIR_SRC"/*.json >/dev/null 2>&1 || { echo "$SCRIPT_DIR_SRC 下没有 .json 剧本" >&2; exit 1; }

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT

mkdir -p "$STAGE/src" "$STAGE/scripts"
# package.json 必须带上：它里面的 "type": "module" 决定了 .ts 被当 ESM 解析
cp "$SRC/mock_llm_server.mjs" "$SRC/package.json" "$STAGE/"
cp "$SRC/src/cli.ts" "$SRC/src/index.ts" "$SRC/src/script.ts" "$STAGE/src/"
cp "$SCRIPT_DIR_SRC"/*.json "$STAGE/scripts/"

echo "→ 上传 $STAGE/ → $DST/"
find "$STAGE" -type f | sed "s|$STAGE/||" | sort

# 逐个传，路径可预期。
# 注意 obsutil 的目录语义：`cp <源目录> <目标前缀> -r` 会把**源目录名**追加到目标前缀后。
# 所以 src/ 与 scripts/ 的目标要写**父前缀** $DST（而不是 $DST/src），否则会落成
# $DST/src/src/... —— 这和 api_external.md 里记的「OBS 目录多套了一层」是同一个坑。
"$OBSUTIL" cp "$STAGE/mock_llm_server.mjs" "$DST/mock_llm_server.mjs" -f -u
"$OBSUTIL" cp "$STAGE/package.json"        "$DST/package.json"        -f -u
"$OBSUTIL" cp "$STAGE/src"     "$DST" -r -f -u
"$OBSUTIL" cp "$STAGE/scripts" "$DST" -r -f -u

echo
echo "→ OBS 实际布局（应只有 src/ 和 scripts/ 各一层，不能再嵌一层）："
"$OBSUTIL" ls "$DST/" || true

cat <<EOF

完成。job 里这样用：

  "mock": {
    "enabled": true,
    "obs_dir": "task_data/src/llm-mock-server/$VER"
  }

base_url 不用手填，平台会渲染成 http://127.0.0.1:18555/{agent,sim,eval}/v1。
EOF
