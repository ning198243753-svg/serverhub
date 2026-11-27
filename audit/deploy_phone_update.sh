#!/system/bin/sh
# serverhub 手机端「原地更新」脚本（保留 .env / data / logs / .venv / .pw-browsers）
# 用法（root）: sh /data/local/tmp/serverhub/deploy_update.sh
set -u

B=/data/local/tmp/serverhub
R=$B/rootfs
APP=$R/opt/app
TS=$(date +%Y%m%d-%H%M%S)
LOG=$B/logs/deploy-$TS.log
PKG=/sdcard/serverhub_code.tgz
INNER_PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

exec >> "$LOG" 2>&1
echo "===== deploy start $TS ====="

inner() {
  chroot "$R" /usr/bin/env -i \
    PATH="$INNER_PATH" HOME=/root TZ=Asia/Shanghai LANG=C.UTF-8 \
    PYTHONPATH=/opt/app PLAYWRIGHT_BROWSERS_PATH=/opt/app/.pw-browsers \
    bash -c "$1"
}

health() {
  chroot "$R" /usr/bin/env -i PATH=/usr/bin:/bin \
    curl -s -m 3 -o /dev/null -w '%{http_code}' http://127.0.0.1:8000/api/v1/health 2>/dev/null
}

# ---------- 1) 停看门狗（否则它会在换文件途中把应用拉起来） ----------
for p in $(ls /proc | grep -E '^[0-9]+$'); do
  c=$(tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null)
  case "$c" in
    *modules/serverhub/service.sh*) echo "stop watchdog pid=$p"; kill -TERM "$p" 2>/dev/null ;;
  esac
done
sleep 1

# ---------- 2) 停应用 ----------
PID=$(cat "$B/run/uvicorn.pid" 2>/dev/null)
if [ -n "${PID:-}" ]; then
  echo "stop uvicorn pid=$PID"
  kill -TERM "$PID" 2>/dev/null
fi
i=0
while [ "$i" -lt 20 ]; do
  [ "$(health)" != "200" ] && break
  sleep 0.5
  i=$((i + 1))
done
sleep 1
echo "health after stop: $(health)"
ps -A -o PID,NAME,ARGS 2>/dev/null | grep "uvicorn main:app" | grep -v grep

# ---------- 3) 备份代码与数据库 ----------
rm -rf "$APP/app.bak.$TS"
cp -a "$APP/app" "$APP/app.bak.$TS"
cp -a "$APP/main.py" "$APP/main.py.bak.$TS"
cp -a "$APP/requirements.txt" "$APP/requirements.txt.bak.$TS"
cp -a "$APP/data/app.db" "$APP/data/app.db.bak.$TS"
[ -f "$APP/data/app.db-wal" ] && cp -a "$APP/data/app.db-wal" "$APP/data/app.db-wal.bak.$TS"
echo "backup done: app.bak.$TS / app.db.bak.$TS"
ls -la "$APP/data" | tail -6

# ---------- 4) 覆盖代码 ----------
rm -rf "$APP/app/__pycache__"
tar xzf "$PKG" -C "$APP" || { echo "EXTRACT_FAIL"; exit 1; }
for d in $(find "$APP/app" -name '__pycache__' -type d 2>/dev/null); do rm -rf "$d"; done
echo "extracted: $(ls "$APP/app/services" | wc -l) service files"

# ---------- 5) 自检 ----------
inner 'cd /opt/app && .venv/bin/python -m compileall -q app && echo COMPILE_OK' || { echo "COMPILE_FAIL"; exit 1; }
inner 'cd /opt/app && .venv/bin/python -c "import app.main; print(\"IMPORT_OK\")"' || { echo "IMPORT_FAIL"; exit 1; }
inner 'cd /opt/app && .venv/bin/python -c "import PIL, fastapi; print(\"pillow\", PIL.__version__, \"fastapi\", fastapi.__version__)"'

# ---------- 6) 启动 ----------
sh "$B/start.sh"
i=0
CODE=""
while [ "$i" -lt 15 ]; do
  CODE=$(health)
  [ "$CODE" = "200" ] && break
  sleep 2
  i=$((i + 1))
done
echo "health after start: $CODE"

# ---------- 7) 恢复看门狗 ----------
nohup sh /data/adb/modules/serverhub/service.sh >> "$B/logs/watchdog.log" 2>&1 &
sleep 1
echo "watchdog restarted"

# ---------- 8) 迁移结果（由宿主侧拉库校验，见 audit/DEPLOY-NOTES.md）----------

echo "===== deploy end $TS (health=$CODE) ====="
