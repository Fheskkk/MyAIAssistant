#!/usr/bin/env bash
# 起本地 Mock LLM（OpenAI 兼容最小集：chat/completions 支持 stream、embeddings、models）。
# 不联网、不花钱，回复内容形如「我收到了你的消息：「xxx」」。
set -euo pipefail

: "${QA_DIR:?先 source qa.env}"
: "${QA_PY:?先 source qa.env}"
: "${QA_MOCK_PORT:=8899}"

mkdir -p "$QA_DIR/logs"
echo "== Mock LLM :${QA_MOCK_PORT}（日志 $QA_DIR/logs/mock_llm.log）=="
exec env MOCK_LLM_PORT="$QA_MOCK_PORT" "$QA_PY" "$QA_DIR/scripts/mock_llm.py" \
  >"$QA_DIR/logs/mock_llm.log" 2>&1
