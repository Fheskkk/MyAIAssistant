#!/usr/bin/env bash
# 起电脑端界面（浏览器预览，0.0.0.0:QA_PC_PORT，同源代理到 QA_BACKEND）。
#
# 依赖解析：Vite 配置在 <qa>/scripts/pc/ 下，裸包按同目录的 node_modules 找。
# 脚本会把仓库前端的 node_modules 软链过来（不复制、不打包；与安卓界面各用一个链接，
# 两边可以同时起）。
set -euo pipefail

: "${QA_REPO:?先 source qa.env}"
: "${QA_DIR:?先 source qa.env}"
: "${QA_TOKEN:?先 source qa.env}"
: "${QA_BACKEND:=http://127.0.0.1:8800}"
: "${QA_PC_PORT:=5173}"

VITE_BIN="$QA_REPO/frontend/node_modules/.bin/vite"
if [ ! -x "$VITE_BIN" ]; then
  echo "缺少 $VITE_BIN：先在 $QA_REPO/frontend 里 npm install" >&2
  exit 1
fi
ln -sfn "$QA_REPO/frontend/node_modules" "$QA_DIR/scripts/pc/node_modules"

mkdir -p "$QA_DIR/logs"
echo "== 电脑端 0.0.0.0:${QA_PC_PORT} → ${QA_BACKEND}（日志 $QA_DIR/logs/pc-vite.log）=="
cd "$QA_DIR/scripts/pc"
exec env QA_REPO="$QA_REPO" QA_BACKEND="$QA_BACKEND" QA_TOKEN="$QA_TOKEN" QA_PC_PORT="$QA_PC_PORT" \
  "$VITE_BIN" --config "$QA_DIR/scripts/pc/vite.config.ts" --mode test \
  >"$QA_DIR/logs/pc-vite.log" 2>&1
