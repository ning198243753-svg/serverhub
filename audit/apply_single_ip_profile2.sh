#!/system/bin/sh
set -u
R=/data/local/tmp/serverhub/rootfs
P=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
chroot "$R" /usr/bin/env -i PATH="$P" HOME=/root TZ=Asia/Shanghai bash -c '
TOKEN=$(sed -n "s/^ADMIN_TOKEN=//p" /opt/app/.env | tr -d "\r\"")
BASE=http://127.0.0.1:8000/api/v1/admin/seckill
curl -s -m 10 -o /tmp/p.json -w "patch=%{http_code}\n" -X PATCH \
  -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d "{\"values\":{\"seckill_http_concurrency\":1,\"seckill_http_burst_concurrency\":1,\"seckill_http_interval_ms\":300,\"seckill_http_max_inflight_direct\":3}}" \
  $BASE/config
cd /opt/app && .venv/bin/python - <<"PY"
import json
d = json.load(open("/tmp/p.json"))
keys = ("seckill_http_concurrency","seckill_http_burst_concurrency",
        "seckill_http_interval_ms","seckill_http_max_inflight_direct",
        "seckill_http_start_concurrency","purchase_mode","purchase_batch_size")
print({k: d["values"][k] for k in keys})
PY
'
