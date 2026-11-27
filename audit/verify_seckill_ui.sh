#!/system/bin/sh
# 抢购参数面板上线后的最终验收（设备内运行，不输出密钥）
set -u
R=/data/local/tmp/serverhub/rootfs
P=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
chroot "$R" /usr/bin/env -i PATH="$P" HOME=/root TZ=Asia/Shanghai bash -c '
TOKEN=$(sed -n "s/^ADMIN_TOKEN=//p" /opt/app/.env | tr -d "\r\"")
BASE=http://127.0.0.1:8000/api/v1/admin/seckill

echo "== 页面资源"
curl -s -m 5 -o /dev/null -w "index=%{http_code} " http://127.0.0.1:8000/
curl -s -m 5 -o /dev/null -w "spa_route=%{http_code}\n" http://127.0.0.1:8000/admin/seckill

echo "== 配置接口"
curl -s -m 10 -o /tmp/f.json -w "config=%{http_code}\n" -H "X-Admin-Token: $TOKEN" $BASE/config
cd /opt/app && .venv/bin/python - <<"PY"
import json
d = json.load(open("/tmp/f.json"))
v = d["values"]
print("keys", len(v), "| schema", len(d["schema"]), "| groups",
      sorted({s["group"] for s in d["schema"]}))
print("mode", v["purchase_mode"], "batch", v["purchase_batch_size"])
print("http: direct_cap", v["seckill_http_max_inflight_direct"],
      "conc", v["seckill_http_concurrency"],
      "burst", v["seckill_http_burst_concurrency"],
      "interval", v["seckill_http_interval_ms"])
print("browser: adv", v["seckill_advance_ms"], "conc", v["seckill_concurrency"],
      "interval", v["seckill_round_interval_ms"], "dur", v["seckill_duration"])
print("headers_patch", v["seckill_http_browser_headers"])
PY
'
