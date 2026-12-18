#!/usr/bin/env bash
# 建库 + 跑迁移（幂等）。前提：qa.env 已 source，PostgreSQL 已起来。
#
#   PostgreSQL 两种起法（任选）：
#   A. 仓库 compose.yaml：  (cd "$QA_REPO" && docker compose up -d postgres)
#      容器为 pgvector/pgvector:pg16，宿主端口缺省 55432，用户/库/口令 assistant。
#   B. 已有 PG（需装 pgvector）：自己确认 QA_PG_* 指向它。
#
# 本脚本用补丁里的代码建库并应用 migrations/*.sql（含 005_pgvector、014/015），
# 不写任何仓库文件。
set -euo pipefail

: "${QA_REPO:?先 source qa.env}"
: "${QA_PY:?先 source qa.env}"
: "${QA_PG_HOST:?}" "${QA_PG_PORT:?}" "${QA_PG_USER:?}" "${QA_PG_DB:?}"

echo "== 等待 PostgreSQL ${QA_PG_HOST}:${QA_PG_PORT} =="
for _ in $(seq 1 60); do
  if "$QA_PY" - "$@" <<'PY' 2>/dev/null
import os, socket, sys
sock = socket.create_connection((os.environ["QA_PG_HOST"], int(os.environ["QA_PG_PORT"])), timeout=1)
sock.close()
PY
  then break; fi
  sleep 1
done

echo "== 建库（缺则建）${QA_PG_DB} =="
"$QA_PY" - <<'PY'
import os
import psycopg

host = os.environ["QA_PG_HOST"]; port = os.environ["QA_PG_PORT"]
user = os.environ["QA_PG_USER"]; pwd = os.environ.get("QA_PG_PASSWORD", "")
db = os.environ["QA_PG_DB"]
admin = f"postgresql://{user}:{pwd}@{host}:{port}/postgres"
with psycopg.connect(admin, autocommit=True) as conn:
    if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db,)).fetchone():
        conn.execute(f'CREATE DATABASE "{db}"')
        print(f"created database {db}")
    else:
        print(f"database {db} already exists")
PY

echo "== 应用 migrations/*.sql =="
cd "$QA_REPO"
"$QA_PY" - <<'PY'
import os
from src.storage.pg_event_store import apply_migrations

apply_migrations(os.environ["QA_PG_DSN"])
print("migrations applied")
PY

echo "== 内置库种子（default / diary / gallery；幂等）=="
"$QA_PY" - <<'PYSEED'
import os
import psycopg

rows = [
    ("default", "默认知识库", "聊天上传与未指定库的资料落点", "text", "default", "upload"),
    ("diary", "日记", "日记原文与索引，只能从日记页操作", "text", "diary", "diary"),
    ("gallery", "图库", "收藏、相册导入与上传的图片", "image", "gallery", "gallery"),
]
with psycopg.connect(os.environ["QA_PG_DSN"], autocommit=True) as conn:
    for library_id, name, description, type_, builtin, source_kind in rows:
        conn.execute(
            "INSERT INTO knowledge_libraries"
            " (library_id, name, description, type, builtin, source_kind)"
            " VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (library_id) DO NOTHING",
            (library_id, name, description, type_, builtin, source_kind),
        )
    present = [r[0] for r in conn.execute(
        "SELECT library_id FROM knowledge_libraries WHERE builtin IS NOT NULL"
        " ORDER BY library_id").fetchall()]
print("builtin libraries:", present)
PYSEED

echo "== 校验 =="
"$QA_PY" - <<'PY'
import os
import psycopg

with psycopg.connect(os.environ["QA_PG_DSN"]) as conn:
    rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
    ext = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
print("schema_migrations:", len(rows), "条")
print("pgvector:", ext[0] if ext else "缺失")
PY
