#!/system/bin/sh
# serverhub 部署后验收（只读，不打印任何密钥）
set -u
B=/data/local/tmp/serverhub
R=$B/rootfs
INNER_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

inner() {
  chroot "$R" /usr/bin/env -i \
    PATH="$INNER_PATH" HOME=/root TZ=Asia/Shanghai LANG=C.UTF-8 \
    bash -c "$1"
}

echo "== 1) 进程与端口"
ps -A -o PID,NAME,ARGS 2>/dev/null | grep -E "uvicorn main:app|cloudflared tunnel" | grep -v grep

echo "== 2) 本地健康"
inner 'curl -s -m 5 -o /dev/null -w "health=%{http_code}\n" http://127.0.0.1:8000/api/v1/health'

echo "== 3) OpenAPI 是否已关闭（production 下应返回 SPA HTML 而不是 JSON schema）"
inner 'curl -s -m 5 http://127.0.0.1:8000/openapi.json | head -c 60; echo'

echo "== 4) 管理接口鉴权（无 token 应 401）"
inner 'curl -s -m 5 -o /dev/null -w "admin_no_token=%{http_code}\n" http://127.0.0.1:8000/api/v1/admin/keys'

echo "== 5) 带 token 的管理接口 + 新端点（token 只在设备内使用，不输出）"
inner 'TOKEN=$(grep "^ADMIN_TOKEN=" /opt/app/.env | cut -d= -f2- | tr -d "\r\"");
curl -s -m 8 -o /dev/null -w "admin_with_token=%{http_code}\n" -H "X-Admin-Token: $TOKEN" http://127.0.0.1:8000/api/v1/admin/keys;
curl -s -m 8 -H "X-Admin-Token: $TOKEN" http://127.0.0.1:8000/api/v1/admin/queue/batches | head -c 220; echo'

echo "== 6) 卡密查询（取库中第一条 key，验证二维码仍能生成）"
inner 'KEY=$(cd /opt/app && .venv/bin/python -c "import sqlite3;c=sqlite3.connect(\"data/app.db\");print(c.execute(\"select key from card_keys order by id limit 1\").fetchone()[0])");
echo "key=$KEY";
curl -s -m 20 -o /dev/null -w "query=%{http_code}\n" -X POST -H "Content-Type: application/json" -d "{\"key\":\"$KEY\"}" http://127.0.0.1:8000/api/v1/keys/query;
curl -s -m 20 -X POST -H "Content-Type: application/json" -d "{\"key\":\"$KEY\"}" http://127.0.0.1:8000/api/v1/keys/query | head -c 120; echo'

echo "== 7) 新端点 /login/qr 是否注册（不应 404）"
inner 'KEY=$(cd /opt/app && .venv/bin/python -c "import sqlite3;c=sqlite3.connect(\"data/app.db\");print(c.execute(\"select key from card_keys order by id limit 1\").fetchone()[0])");
curl -s -m 20 -o /dev/null -w "login_qr=%{http_code}\n" -X POST http://127.0.0.1:8000/api/v1/keys/$KEY/login/qr'

echo "== 8) 迁移：purchase_jobs 新列与索引"
inner 'cd /opt/app && .venv/bin/python -c "
import sqlite3
c = sqlite3.connect(\"data/app.db\")
cols = [r[1] for r in c.execute(\"PRAGMA table_info(purchase_jobs)\")]
print(\"new_cols\", [x for x in (\"batch_session\",\"batch_no\",\"heartbeat_at\") if x in cols])
print(\"idx_total\", len([r[1] for r in c.execute(\"PRAGMA index_list(purchase_jobs)\")]))
print(\"jobs\", c.execute(\"select count(*) from purchase_jobs\").fetchone()[0], \"cards\", c.execute(\"select count(*) from card_keys\").fetchone()[0])
"'

echo "== 9) 应用日志最近错误"
LOG=/opt/app/logs/app.log
inner "grep -iE 'error|traceback|exception' $LOG | tail -5" || echo "(无错误行)"
echo "== 10) 看门狗"
ps -A -o PID,NAME,ARGS 2>/dev/null | grep "service.sh" | grep -v grep
