#!/usr/bin/env bash
# 健康检查 + 一次真实链路自测（发消息 → 落库 → 拉历史 → 搜索）。
# 只读 + 一条测试消息；不删任何数据。
set -euo pipefail

: "${QA_BACKEND:?先 source qa.env}"
: "${QA_TOKEN:?先 source qa.env}"
: "${QA_DIR:?先 source qa.env}"
: "${QA_PY:?先 source qa.env}"

AUTH=(-H "Authorization: Bearer ${QA_TOKEN}")

echo "== 后端 /version =="
code=$(curl -s -o /dev/null -w "%{http_code}" "${AUTH[@]}" "$QA_BACKEND/version")
echo "GET /version -> $code（401 = 进程在、令牌不对；200 = 健康）"

echo "== 连接档案自检（前端代理是否通）=="
pc_code=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:${QA_PC_PORT:-5173}/" || true)
echo "PC 界面 http://127.0.0.1:${QA_PC_PORT:-5173}/ -> ${pc_code:-未启动}"
mb_code=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:${QA_MOBILE_PORT:-5180}/" || true)
echo "安卓界面 http://127.0.0.1:${QA_MOBILE_PORT:-5180}/ -> ${mb_code:-未启动}"

echo "== 发一条消息（走 Mock LLM）=="
"$QA_PY" - <<'PY'
import json, os, time, urllib.parse, urllib.request

backend = os.environ["QA_BACKEND"].rstrip("/")
token = os.environ["QA_TOKEN"]
headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(backend + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read() or b"{}")


session = call("POST", "/session")["session_id"]
print("session:", session)
text = "QA 自测：你好"
call("POST", "/chat", {"session_id": session, "text": text, "client_message_id": "qa-check-1"})

hit = None
for _ in range(30):
    time.sleep(1)
    page = call("GET", "/history?limit=20")
    messages = page.get("messages") or []
    if any(text in (m.get("content") or "") for m in messages) and any(
        m.get("role") == "assistant" for m in messages
    ):
        hit = page
        break

if hit is None:
    raise SystemExit("FAILED: 30s 内没有看到用户消息 + 助手回复落库")

user = next(m for m in hit["messages"] if text in (m.get("content") or ""))
assistant = next(m for m in hit["messages"] if m.get("role") == "assistant")
print("user  message:", user["content"][:40])
print("assistant :", (assistant.get("content") or "")[:60])
print("total     :", hit.get("total"))

result = call("GET", "/history/search?q=" + urllib.parse.quote("你好") + "&limit=5")
print("search total:", result.get("total"), "items:", len(result.get("items") or []))
first = (result.get("items") or [{}])[0]
print("search anchor:", first.get("event_id"), "| excerpt:", (first.get("excerpt") or "")[:40])
anchored = call("GET", "/history?limit=5&anchor=" + urllib.parse.quote(first["event_id"]))
print("anchor page:", [m.get("event_id") for m in anchored.get("messages") or []], "has_newer:", anchored.get("has_newer"))
print("OK")
PY

echo "== 知识库/图库实体面（A9a；503 = 装配失败）=="
for path in "/knowledge/libraries" "/knowledge/libraries/gallery/items"; do
  code=$(curl -s -o /dev/null -w "%{http_code}" "${AUTH[@]}" "$QA_BACKEND$path")
  echo "GET $path -> $code"
done
curl -s "${AUTH[@]}" "$QA_BACKEND/knowledge/libraries" \
  | "$QA_PY" -c 'import json,sys; data=json.load(sys.stdin); ids=[l.get("library_id") for l in (data.get("libraries") or [])]; print("libraries:", ids); print("gallery 在位:", "gallery" in ids)'

echo "== 面板地址 =="
echo "电脑端：http://localhost:${QA_PC_PORT:-5173}/"
echo "安卓端：http://localhost:${QA_MOBILE_PORT:-5180}/"
echo "令牌：${QA_TOKEN}"
