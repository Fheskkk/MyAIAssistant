#!/usr/bin/env bash
# 起安卓界面（浏览器预览，0.0.0.0:QA_MOBILE_PORT，同源代理到 QA_BACKEND）。
# 正式形态是 Capacitor WebView 直连；这里只是把同一套界面放进浏览器看。
#
# 依赖解析：Vite 配置在 <qa>/scripts/mobile/ 下；脚本会把仓库安卓端的 node_modules
# 软链到同目录（与电脑端各用一个链接，两边可以同时起）。
set -euo pipefail

: "${QA_REPO:?先 source qa.env}"
: "${QA_DIR:?先 source qa.env}"
: "${QA_TOKEN:?先 source qa.env}"
: "${QA_BACKEND:=http://127.0.0.1:8800}"
: "${QA_MOBILE_PORT:=5180}"

VITE_BIN="$QA_REPO/mobile/node_modules/.bin/vite"
if [ ! -x "$VITE_BIN" ]; then
  echo "缺少 $VITE_BIN：先在 $QA_REPO/mobile 里 npm install" >&2
  exit 1
fi
ln -sfn "$QA_REPO/mobile/node_modules" "$QA_DIR/scripts/mobile/node_modules"

mkdir -p "$QA_DIR/logs"
echo "== 安卓界面 0.0.0.0:${QA_MOBILE_PORT} → ${QA_BACKEND}（日志 $QA_DIR/logs/mobile-vite.log）=="
cd "$QA_DIR/scripts/mobile"
exec env QA_REPO="$QA_REPO" QA_BACKEND="$QA_BACKEND" QA_TOKEN="$QA_TOKEN" QA_MOBILE_PORT="$QA_MOBILE_PORT" \
  "$VITE_BIN" --config "$QA_DIR/scripts/mobile/vite.config.ts" \
  >"$QA_DIR/logs/mobile-vite.log" 2>&1
