#!/usr/bin/env bash
# 统一入口：按配置自动选中沙箱后端后启动 hive.py
#
#   scripts/run_hive.sh --config config-daytona.yaml    # -> daytona 后端
#   scripts/run_hive.sh --config config.yaml            # -> 控制面后端
#
# 判定规则：配置里出现 daytona 小节就用 daytona 后端，否则用控制面后端。
# 也可用 HIVE_SANDBOX_BACKEND=daytona|controlplane 强制指定。
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

CONFIG=""
for ((i = 1; i <= $#; i++)); do
  if [[ "${!i}" == "--config" ]]; then
    j=$((i + 1))
    CONFIG="${!j}"
  fi
done

backend="${HIVE_SANDBOX_BACKEND:-}"
if [[ -z "$backend" ]]; then
  if [[ -n "$CONFIG" ]] && grep -qE '^daytona:' "$CONFIG" 2>/dev/null; then
    backend="daytona"
  else
    backend="controlplane"
  fi
fi

PYTHON_BIN="${HIVE_PYTHON:-$REPO_ROOT/.venv/bin/python}"
[[ -x "$PYTHON_BIN" ]] || PYTHON_BIN="python3"

if [[ "$backend" == "daytona" ]]; then
  export PYTHONPATH="$REPO_ROOT/sandbox_backends/daytona${PYTHONPATH:+:$PYTHONPATH}"
fi

echo "[run_hive] backend=$backend config=${CONFIG:-<none>}"
exec "$PYTHON_BIN" "$REPO_ROOT/hive.py" "$@"
