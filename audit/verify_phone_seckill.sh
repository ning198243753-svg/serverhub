#!/system/bin/sh
# 抢购参数在线可调 端点验收（设备内运行，不输出任何密钥）
set -u
R=/data/local/tmp/serverhub/rootfs
P=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

chroot "$R" /usr/bin/env -i PATH="$P" HOME=/root TZ=Asia/Shanghai bash -c '
TOKEN=$(sed -n "s/^ADMIN_TOKEN=//p" /opt/app/.env | tr -d "\r\"")
BASE=http://127.0.0.1:8000/api/v1/admin/seckill

echo "== GET /seckill/config"
curl -s -m 10 -o /tmp/sc.json -w "status=%{http_code}\n" -H "X-Admin-Token: $TOKEN" $BASE/config

cd /opt/app && .venv/bin/python - <<"PY"
import json
d = json.load(open("/tmp/sc.json"))
print("values_count", len(d["values"]))
print("schema_count", len(d["schema"]))
print("groups", sorted({s["group"] for s in d["schema"]}))
print("mode", d["values"]["purchase_mode"], "| http_start_conc", d["values"]["seckill_http_start_concurrency"])
PY

CUR=$(cd /opt/app && .venv/bin/python -c "import json;print(json.load(open(\"/tmp/sc.json\"))[\"values\"][\"seckill_http_start_concurrency\"])")
echo "== PATCH 同值（验证写入路径，不改变行为）-> $CUR"
curl -s -m 10 -o /tmp/sc2.json -w "patch=%{http_code}\n" -X PATCH -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d "{\"values\":{\"seckill_http_start_concurrency\":$CUR}}" $BASE/config
cd /opt/app && .venv/bin/python - <<"PY"
import json
d = json.load(open("/tmp/sc2.json"))
print("after_patch", d["values"]["seckill_http_start_concurrency"], "| runtime_keys", list(d["source"].items())[:1])
PY

echo "== PATCH 越界值（应 400 且不生效）"
curl -s -m 10 -o /tmp/sc3.json -w "reject=%{http_code}\n" -X PATCH -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d "{\"values\":{\"seckill_http_start_concurrency\":9999}}" $BASE/config
head -c 160 /tmp/sc3.json; echo

echo "== PATCH 白名单外键（应 400）"
curl -s -m 10 -o /tmp/sc4.json -w "blocked_key=%{http_code}\n" -X PATCH -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d "{\"values\":{\"admin_token\":\"pwned\"}}" $BASE/config
head -c 160 /tmp/sc4.json; echo
'
