# 手机端部署记录（2026-11-27）

目标：把审计整改 + 分批排队的新版本部署到当前在用的手机上，并先确认隧道状态。

---

## 1. 现场勘察结果

| 项 | 实际情况 |
| --- | --- |
| 设备 | vivo V2171A（PD2171）/ Android 12 / arm64 / KernelSU root，`adb` 序列号 `3460731842002KJ` |
| 部署根目录 | `/data/local/tmp/serverhub` |
| 运行时 | `rootfs/` Ubuntu chroot，代码在 **`rootfs/opt/app`**（= chroot 内 `/opt/app`），**没有 bind 挂载** |
| 应用进程 | `/opt/app/.venv/bin/python -m uvicorn main:app --host 127.0.0.1 --port **8000** --workers 1` |
| 端口 | **8000**（注意：仓库 README 写的是 8080，以设备现状为准） |
| 自启/守护 | KernelSU 模块 `/data/adb/modules/serverhub/service.sh`：30s 巡检，pidfile 死则 `start.sh`，健康检查连续 3 次非 200 则 `restart.sh` |
| 数据 | `rootfs/opt/app/data/app.db`（SQLite，WAL 模式）+ `activity.json` |
| 配置 | `rootfs/opt/app/.env`（`APP_ENV=production`、`DATABASE_URL=sqlite+aiosqlite:////opt/app/data/app.db`、`LOGIN_MAX_CONCURRENCY=2`、`BROWSER_IDLE_SHUTDOWN_SECONDS=15`） |
| venv | `/opt/app/.venv`，Python 3.12 + **Pillow 13.0.0** + FastAPI 0.162.0（ARM64 轮子） |
| 浏览器 | `/opt/app/.pw-browsers`（Playwright Chromium arm64） |
| 公网入口 | `https://svr.moon7.us.ci` |

## 2. cloudflared 检查

| 项 | 结果 |
| --- | --- |
| 进程 | `cloudflared tunnel --no-autoupdate run --token <...>`，PID 11787，部署全程未重启 |
| 二进制 | `rootfs/usr/local/bin/cloudflared`（37 MB，2026-11-14） |
| 配置方式 | **纯 token 模式**：`rootfs/etc/` 下没有 `config.yml`，ingress 规则在 Cloudflare 面板里配 |
| 隧道健康 | 日志里 108 次 `Registered tunnel connection`，最近一次 `quic / lax08 / connIndex=1` |
| 与后端映射 | 公网 `GET /api/v1/health` → `200 {"status":"ok","app":"serverhub","env":"production"}`，说明 ingress 指向 `127.0.0.1:8000` 且正确 |
| 已知噪声 | 出现过 `Failed to refresh DNS local resolver: lookup region1.v2.argotunnel.com i/o timeout`（2026-11-27T08:23Z）——是 DNS 刷新超时，隧道本身仍在服务（公网请求 200），cloudflared 会自动重试 |
| 卫生问题（未改） | token 走 `--token` 参数，等于出现在 `/proc/<pid>/cmdline` 里，本机任意进程可读。token 文件本身是 600，但命令行不是。若要收紧可改为 `tunnel --config` + credentials 文件，或用一个只读该文件的守护包装；本次不动，避免动守护链路 |

**结论：cloudflared 不需要动。** 隧道与后端映射都是好的，重启应用不会影响隧道。

## 3. 更新方式：原地更新（不撤掉重装）

| 方案 | 代价与风险 | 结论 |
| --- | --- | --- |
| **原地更新**（替换 `/opt/app/{app,main.py,requirements.txt}`，保留其余） | 停机 ≈ 20s（应用重启）；`.venv` / `.pw-browsers` / 数据库 / `.env` 全部保留 | ✅ 采用 |
| 撤掉重装（删 `/opt/app` 重新 apt+pip+playwright+建库） | ARM64 轮子与 Chromium 需要重新下载（README 里的 `setup_apt.sh`/`setup_pip.sh`/`setup_pw.sh` 全链路），停机 10 分钟级；现有 venv 已被验证可用（含 Pillow），重建只会引入新变量 | ❌ 不采用 |

重装唯一可能的好处是"干净"，但当前 chroot 没有污染迹象（Python 3.12 + 依赖版本与仓库一致），为了这点收益承担 10 分钟级停机和 ARM 依赖风险不值得。

## 4. 部署前发现的**关键前提**：手机上有仓库里没有的热修

手机代码最后改动是 2026-11-17，而仓库基线提交是 2026-11-12。逐文件比对（`diff -rq`）发现手机上多出 **4 个文件**的本地修复：

| 文件 | 手机端热修内容 |
| --- | --- |
| `app/core/config.py` | `browser_idle_shutdown_seconds: 3.0 → 15.0`（3s 太短，扫码刷新/切 tab 的空窗会把正在扫码的浏览器销毁） |
| `app/services/tencent.py` | 扫码快路径：新增 `open_login_page` / `start_for_qr` / `_find_qr_box` / `_switch_to_qr_tab` / `_qr_expired` / `_refresh_qr_in_place`；`capture_login_qr(attempts, force_fresh)` 重写——不再等 `networkidle`(15s)、不再回退整页截图 |
| `app/services/login_manager.py` | 用 `start_for_qr()` 起会话；轮询改 1s、页面断开立刻失败而不是空转 300s、停在登录页时不做跳转；新增 `refresh_qr()` |
| `app/api/v1/endpoints/keys.py` | 新增 `POST /keys/{key}/login/qr`（复用会话刷新二维码，不重建浏览器上下文） |

**如果直接覆盖部署，这些热修会被 11-12 的旧实现回退**（扫码从 3.7s 退化回 15~45s，且刷新二维码功能消失）。所以先在审计版本上**逐条移植**这 4 处，再部署。移植后本地自检：

```
start_for_qr True open_login_page True _find_qr_box True _refresh_qr_in_place True
capture sig (self, attempts: int = 2, force_fresh: bool = False) -> str | None
refresh_qr True
route ['/keys/{key}/login/qr']
idle_shutdown 15.0
```

## 5. 执行过程

脚本：`audit/deploy_phone_update.sh`（设备内运行，日志落在 `/data/local/tmp/serverhub/logs/deploy-<ts>.log`）

1. **先停看门狗**（`service.sh`）——否则它每 30s 会把应用拉起来，导致覆盖到一半就跑着新旧混合代码
2. 停 uvicorn（pidfile），确认 `health` 不再 200
3. 备份：`app.bak.<ts>` / `main.py.bak.<ts>` / `requirements.txt.bak.<ts>` / `data/app.db.bak.<ts>`
4. 解包覆盖 `app/`、`main.py`、`requirements.txt`、`README.md`、`.env.example`；清 `__pycache__`。**不碰** `.env`、`data/`、`logs/`、`.venv`、`.pw-browsers`、`front_dist`
5. 设备内自检：`compileall` → `import app.main` → `import PIL`（Pillow 13.0.0 已存在，无需 pip）
6. `start.sh` 启动，轮询 health 直到 200
7. 重新拉起看门狗
8. 迁移由应用启动时自动完成（`init_db`），宿主侧拉库核对

部署日志关键行：

```
stop watchdog pid=2192
stop uvicorn pid=26230
health after stop: 000
backup done: app.bak.20261127-231858 / app.db.bak.20261127-231858
extracted: 20 service files
COMPILE_OK
IMPORT_OK
pillow 13.0.0 fastapi 0.162.0
抢购 worker 已启动: phone-1-18941
health after start: 200
watchdog restarted
NTP 对齐腾讯官方时间源: 偏差 -561ms
```

## 6. 验收证据（部署后实测）

| 检查 | 结果 |
| --- | --- |
| 进程 | uvicorn PID 18941（port 8000）+ cloudflared PID 11787（未重启） |
| 本地健康 | `health=200` |
| 公网健康 | `https://svr.moon7.us.ci/api/v1/health` → `200 {"status":"ok","app":"serverhub","env":"production"}` |
| 公网首页 | `200 text/html`（SPA 正常） |
| OpenAPI 关闭 | 本地与公网 `/openapi.json` 均返回 SPA HTML（不再是 JSON schema）✅ 新行为生效 |
| 管理鉴权 | 无 token `401`；带 token `200`（token 只在设备内读取，未输出） |
| 新端点 | `GET /api/v1/admin/queue/batches` → `{"batch_size":5,"capacity_per_session":5,"sessions":[],"unassigned":[]}` |
| 卡密查询 | 公网 `POST /keys/query` → `200` + `data:image/png;base64,...`（Pillow 正常） |
| 抢购状态 | 公网返回 idle，且含新字段 `batch_no/batch_size/batch_session/queue_position/queue_ahead/in_batch_position`（均为 null） |
| 迁移 | `purchase_jobs` 新列 `batch_session / batch_no / heartbeat_at` 全部就位，索引 10 条，数据 `jobs=0 cards=1` |
| **扫码快路径**（关键回归） | `POST /keys/{key}/login/start` → `200 / 3.75s`，`status=waiting_qr` + 二维码；日志：`登录页已打开 870ms`、`二维码就地刷新 1341ms`、`从启动到出码 3719ms` |
| **新刷新端点** | `POST /keys/{key}/login/qr` → `200 / 0.21s`；日志 `二维码就地刷新 191ms`、`二维码已刷新` |
| 清理 | 验收后已 `POST /login/reset`（200），不留会话与浏览器进程 |
| 错误扫描 | `app.log` 中 `traceback` / `Internal Server Error` 计数 **0** |

## 7. 回滚方法（一分钟内）

```sh
B=/data/local/tmp/serverhub; APP=$B/rootfs/opt/app
# 1) 停看门狗再停应用（同部署脚本前两步）
sh $B/rootfs/../../deploy_update.sh 里的停法，或：
PID=$(cat $B/run/uvicorn.pid); kill -TERM $PID
# 2) 还原
rm -rf $APP/app && cp -a $APP/app.bak.<ts> $APP/app
cp -a $APP/main.py.bak.<ts> $APP/main.py
cp -a $APP/requirements.txt.bak.<ts> $APP/requirements.txt
cp -a $APP/data/app.db.bak.<ts> $APP/data/app.db
# 3) 启动 + 恢复看门狗
sh $B/start.sh
nohup sh /data/adb/modules/serverhub/service.sh >> $B/logs/watchdog.log 2>&1 &
```

注意：新版本已给 `purchase_jobs` 加了 3 列与 10 条索引。回滚到旧代码**不会**因为这些列报错（SQLAlchemy 只映射已知列），但旧代码不会维护它们；如需彻底干净，可用 `app.db.bak.<ts>` 整库回滚（会丢掉部署后产生的数据）。

## 8. 遗留风险

1. `cloudflared` 的 token 在进程 cmdline 里（见 §2），本机任意进程可读；隧道本身的可用性没问题。
2. 看门狗在部署期间被临时停掉（约 20s），期间应用崩溃不会被自动拉起；本次停机窗口内已验证 health=200。
3. 手机 DB 目前 `purchase_jobs=0`：分批/心跳逻辑在真实抢购前只有离线回归覆盖，建议下一场次前用一条测试卡密走一遍 `purchase/start` → `purchase/status` 观察 `batch_no` 是否正确。
4. `front_dist/` 未重建（仓库里没有前端源码），批次信息靠 `message` 字段展示；管理台的 `queue/batches` 可视化要等前端重建。
5. 备份文件会累积（`app.bak.*` / `app.db.bak.*`），建议保留最近 2 份后清理。

---

## 9. 第二次原地更新（2026-11-27 23:44）：抢购通道修复 + 参数在线可调

同一套流程（`audit/deploy_phone_update.sh`）再跑一次，备份为
`app.bak.20261127-234441` / `app.db.bak.20261127-234441`。

内容：
- `_wait_until_session_start` 两段式（粗等留 50ms + 2ms 单调收尾）
- 开售前识别 CSRF 已失效 → **T0 之前**改道浏览器
- `|offset| ≥ 300ms` 时把对时偏差写进任务日志
- 抢购参数在线可调：`/api/v1/admin/seckill/config`（GET/PATCH）、`/admin/seckill/reset`

设备端验收（`audit/verify_phone_seckill.sh`，实测）：

```
GET  /admin/seckill/config  -> 200，values 41 键 / schema 41 条 / 6 组
      purchase_mode=http（来自 .env 的 PURCHASE_HTTP_FIRST=true）
PATCH 同值                 -> 200（写入路径通，行为不变）
PATCH 越界 9999            -> 400 参数校验失败（不生效）
PATCH admin_token（白名单外）-> 400 不在可在线调整的白名单里
```

其余回归复用 `audit/verify_phone.sh`：health 200（本地+公网）、无 token 401、
带 token 200、`/admin/queue/batches` 正常、卡密查询返回 PNG 二维码、
`/login/qr` 200、迁移三列 + 10 索引在位、`purchase_jobs` 仍为 0 行。

清理：取证用的 `/sdcard/seckill_audit/`（含 app.db 快照，里面有登录态）与所有
`/sdcard/*.tgz`、`*.sh` 已删除，避免世界可读的卡上残留业务数据。

