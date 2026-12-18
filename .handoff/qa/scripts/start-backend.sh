#!/usr/bin/env bash
# 起后端（web 感官 + FastAPI，0.0.0.0:QA_BACKEND_PORT）。
# 运行时目录放 QA_DIR/runtime（配置覆盖层/数据/日志都在这里，仓库零改动）。
set -euo pipefail

: "${QA_REPO:?先 source qa.env}"
: "${QA_PY:?先 source qa.env}"
: "${QA_TOKEN:?先 source qa.env}"
: "${QA_PG_DSN:?先 source qa.env}"
: "${QA_DIR:?先 source qa.env}"
: "${QA_BACKEND_PORT:=8800}"

RUNTIME="$QA_DIR/runtime"
mkdir -p "$RUNTIME/configs" "$RUNTIME/data" "$RUNTIME/logs"
# 覆盖层：把模型渠道指到本地 Mock（含模型库），并补齐语音默认
cp "$QA_DIR/scripts/configs/models.local.yaml" "$RUNTIME/configs/models.local.yaml"
cp "$QA_DIR/scripts/configs/speech.local.yaml" "$RUNTIME/configs/speech.local.yaml"

echo "== 后端 0.0.0.0:${QA_BACKEND_PORT}（运行时 $RUNTIME）=="
cd "$QA_REPO"
exec env \
  ASSISTANT_RUNTIME_DIR="$RUNTIME" \
  ASSISTANT_HEADLESS=1 \
  ASSISTANT_ENABLE_WEB=1 \
  ASSISTANT_API_TOKEN="$QA_TOKEN" \
  ASSISTANT_WEB_HOST=0.0.0.0 \
  ASSISTANT_WEB_PORT="$QA_BACKEND_PORT" \
  ASSISTANT_POSTGRES_DSN="$QA_PG_DSN" \
  "$QA_PY" -m src.main 2>&1 | tee -a "$QA_DIR/logs/backend.log"
