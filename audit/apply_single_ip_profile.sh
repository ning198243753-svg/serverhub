#!/system/bin/sh
# 单 IP 场景的保守参数下发 + 验收（设备内运行，不输出密钥）
set -u
R=/data/local/tmp/serverhub/rootfs
P=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

chroot "$R" /usr/bin/env -i PATH="$P" HOME=/root TZ=Asia/Shanghai bash -c '
TOKEN=$(sed -n "s/^ADMIN_TOKEN=//p" /opt/app/.env | tr -d "\r\"")
BASE=http://127.0.0.1:8000/api/v1/admin/seckill

echo "== 1) 新键是否出现在 schema 里"
curl -s -m 10 -o /tmp/sc.json -H "X-Admin-Token: $TOKEN" $BASE/config
cd /opt/app && .venv/bin/python - <<"PY"
import json
d = json.load(open("/tmp/sc.json"))
ks = {s["key"] for s in d["schema"]}
for k in ("seckill_http_max_inflight_direct", "seckill_http_browser_headers"):
    print(("OK  " if k in ks else "MISS"), k)
print("total_keys", len(d["values"]))
print("before:", {k: d["values"][k] for k in
      ("seckill_http_max_inflight_direct","seckill_http_burst_concurrency",
       "seckill_http_concurrency","seckill_http_interval_ms")})
PY

echo "== 2) 下发单 IP 保守参数"
curl -s -m 10 -o /tmp/sc2.json -w "patch=%{http_code}\n" -X PATCH \
  -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d "{\"values\":{\"seckill_http_max_inflight_direct\":3,\"seckill_http_burst_concurrency\":2,\"seckill_http_concurrency\":2,\"seckill_http_interval_ms\":300}}" \
  $BASE/config
cd /opt/app && .venv/bin/python - <<"PY"
import json
d = json.load(open("/tmp/sc2.json"))
print("after:", {k: d["values"][k] for k in
      ("seckill_http_max_inflight_direct","seckill_http_burst_concurrency",
       "seckill_http_concurrency","seckill_http_interval_ms")})
print("source:", {k: v for k, v in d["source"].items() if "inflight_direct" in k or "burst" in k})
PY

echo "== 3) 落盘文件"
sed -n "1,40p" /opt/app/data/runtime.json 2>/dev/null || echo "(无 runtime.json)"

echo "== 4) 运行态健康"
curl -s -m 5 -o /dev/null -w "health=%{http_code}\n" http://127.0.0.1:8000/api/v1/health
'
