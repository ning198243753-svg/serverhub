# serverhub

serverhub 是一个基于 FastAPI 的活动购买与账号任务管理服务，配套一个由后端直接托管的管理后台。项目当前从手机上的运行版本整理而来，保留了实际运行的后端业务代码和 `front_dist/` 前端构建产物。

## 功能概览

- 卡密创建、查询、激活和状态管理
- 登录二维码生成、登录态保存与周期性登录检测
- 购买任务入队、租约、并发控制和调度执行
- 浏览器通道与 HTTP 通道两种任务执行模式
- 腾讯云活动接口调用、时间同步和结果记录
- 代理出口池管理，可选接入 sing-box
- 操作日志、健康检查、Webhook 通知
- FastAPI OpenAPI 文档与单端口 SPA 管理后台

## 项目结构

```text
serverhub/
├── app/
│   ├── api/                  # API 依赖、路由和接口实现
│   │   └── v1/endpoints/     # health、keys、admin、checks、logs、proxy 等接口
│   ├── core/                 # 配置、日志、限流、时间处理
│   ├── db/                   # SQLAlchemy 异步会话和数据库初始化/迁移
│   ├── models/               # 数据库模型
│   ├── schemas/              # Pydantic 请求与响应模型
│   └── services/             # 登录、购买、浏览器、代理、调度等业务服务
├── front_dist/               # 已构建的管理后台静态文件
├── data/                     # 运行时数据库、活动配置和代理数据
├── logs/                     # 运行日志
├── .env.example              # 环境变量模板
├── main.py                   # Uvicorn 入口
├── requirements.txt          # Python 依赖
└── run.sh                    # 本地启动脚本
```

## 环境要求

- Python 3.10 或更高版本
- SQLite（默认）或可用的异步 PostgreSQL/MySQL 驱动
- 使用浏览器登录或浏览器购买模式时，需要 Playwright Chromium
- 启用代理池时，需要安装 sing-box，并准备代理订阅地址

## 快速启动

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

编辑 `.env`，至少设置以下值：

```dotenv
APP_ENV=production
DEBUG=false
ADMIN_TOKEN=请替换为随机长口令
LOGIN_STATE_KEY=请替换为Fernet密钥
DATABASE_URL=sqlite+aiosqlite:///./data/app.db
CORS_ORIGINS=["http://localhost:8080"]
SEED_DEMO_KEYS=false
```

生成 `LOGIN_STATE_KEY`：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

启动服务：

```bash
./run.sh
```

或者直接启动：

```bash
python -m uvicorn main:app --host 127.0.0.1 --port 8080
```

启动后访问：

- 管理后台：`http://127.0.0.1:8080/`
- 健康检查：`http://127.0.0.1:8080/api/v1/health`
- Swagger 文档：`http://127.0.0.1:8080/docs`
- ReDoc：`http://127.0.0.1:8080/redoc`

## 手机部署

手机上的运行环境使用 root/chroot 方式启动，核心流程等价于：

```sh
cd /path/to/serverhub
export PYTHONPATH=.
export TZ=Asia/Shanghai
python3 -m uvicorn main:app --host 127.0.0.1 --port 8080
```

建议将项目放在独立目录中，并把数据库、日志和代理运行数据放在项目目录下：

```sh
mkdir -p data logs data/singbox
cp .env.example .env
# 编辑 .env 后启动
./run.sh
```

若使用 Android 的 `adb` 上传项目，可执行：

```bash
adb push . /data/local/tmp/serverhub-app/
```

实际生产启动时，请根据手机上的 Python、Chromium、sing-box 和网络隧道路径调整启动脚本。仓库不包含这些二进制运行时，也不包含手机上的原数据库和日志。

## 配置说明

| 配置 | 作用 |
| --- | --- |
| `ADMIN_TOKEN` | 管理接口请求头 `X-Admin-Token` 使用的口令 |
| `LOGIN_STATE_KEY` | 使用 Fernet 加密登录态；已有加密数据时不要随意更换 |
| `DATABASE_URL` | 异步数据库连接，默认使用 SQLite |
| `CORS_ORIGINS` | 允许访问 API 的前端来源列表 |
| `PURCHASE_HTTP_FIRST` | 是否优先使用 HTTP 购买通道 |
| `PROXY_ENABLED` | 是否启用 sing-box 代理出口池 |
| `PROXY_SUBSCRIPTION_URL` | 代理订阅地址，建议只写入服务器本地 `.env` |
| `SEED_DEMO_KEYS` | 空数据库初始化时是否写入演示卡密 |

管理接口默认读取 `X-Admin-Token`。生产环境应设置非空的 `ADMIN_TOKEN`，并通过 HTTPS 或受信任的内网隧道访问服务。

### 加固后的默认行为（与旧版本不同，升级时请注意）

| 行为 | 旧版本 | 现在 |
| --- | --- | --- |
| `ADMIN_TOKEN` 为空 | 管理接口**无鉴权** | `APP_ENV=dev` 仍放行；非 dev 直接返回 `503`（失败关闭） |
| `/docs`、`/redoc`、`/openapi.json` | 始终开启 | dev 开启；生产需显式 `ENABLE_DOCS=true` |
| `DEBUG` 缺省值 | `true`（异常堆栈回给请求方） | `false` |
| `SEED_DEMO_KEYS` 缺省值 | `true`（写入固定可猜的演示卡密） | `false` |
| `LOGIN_STATE_KEY` | 单一 Fernet key | 支持 `新key,旧key`（首个加密、其余解密），可轮换 |
| 卡密状态轮询接口 | 无限速 | 独立限速（基础额度 × 6/分钟） |

推荐的生产配置：

```dotenv
APP_ENV=production
DEBUG=false
ADMIN_TOKEN=<32 字节以上随机串>
LOGIN_STATE_KEY=<Fernet key>
ENABLE_DOCS=false
SEED_DEMO_KEYS=false
PUBLIC_RATE_LIMIT_PER_MINUTE=120
```

代理节点配置文件含线路凭据，部署后请收紧权限（POSIX）：

```bash
chmod 700 data/singbox && chmod 600 data/singbox/*.json
chmod 600 data/*.db logs/*.log
```

### 审计报告

本仓库附带完整审计与优化记录（含 153 条结论、约 180 条离线回归断言）：

- `audit/AUDIT_REPORT.md` —— 总报告（结论统计、高危清单、验证证据、上线检查清单）
- `audit/findings-A.md` … `findings-D.md`、`findings-LEAD.md` —— 分域明细
- `audit/optimizations.patch` —— 全量改动补丁
- `audit/repro_*.py`、`audit/smoke_api.py` —— 可复跑的回归脚本（离线、不联网）

## 排队与分批（每个场次只抢排好队的 N 张）

抢购不是"谁点得快谁先打"：所有卡密按入队顺序（`created_at`）排成一条 FIFO 队列，
按配置切成小队，**每个场次只执行一队**，排在后面的自动顺延到下一个场次。

```
排队顺序:  卡1 卡2 卡3 卡4 卡5 | 卡6 卡7 卡8 卡9 卡10 | 卡11 卡12
执行场次:  10:00 场（第 1 批）  |  15:00 场（第 1 批）  |  次日 10:00 场
```

| 配置 | 默认 | 作用 |
| --- | --- | --- |
| `PURCHASE_BATCH_SIZE` | 5 | 每个场次（每批）执行多少张卡密 |
| `PURCHASE_BATCHES_PER_SESSION` | 1 | 同一场次内分几波 |
| `PURCHASE_BATCH_WAVE_GAP_SECONDS` | 60 | 同场次相邻两波的错峰间隔（秒） |
| `PURCHASE_QUEUE_SESSIONS_AHEAD` | 24 | 分批向前看多少个场次 |

排批是**幂等 + 自愈**的：调度器每个 tick 都会重算一次，重复调用结果不变；
如果进程停机错过了某个场次，下一次 tick 会把这些卡密自动顺延到未来场次
（不会变成一条无用的"场次已结束"失败记录）。

### 用户怎么看到自己的批次

`GET /api/v1/keys/{key}/purchase/status` 与 `POST /api/v1/keys/{key}/purchase/start`
的响应里新增了这些字段（旧前端忽略即可，`message` 里也有人话版本）：

```json
{
  "status": "queued",
  "message": "排队中：第 1 批（2026-11-28 15:00 场次），每批 5 张，你在本批第 2 位，前面还有 6 张，预计 2026-11-28 14:59 开抢",
  "batch_no": 1,
  "batch_size": 5,
  "batch_session": "2026-11-28 15:00",
  "queue_position": 7,
  "queue_ahead": 6,
  "in_batch_position": 2,
  "scheduled_for": "2026-11-28 14:59:00"
}
```

因为批次文案直接落在既有的 `message` 字段里，**现有前端页面不需要改动**即可显示
"第几批 / 哪一场 / 本批第几位 / 前面还有几张"。管理后台另有
`GET /api/v1/admin/queue/batches` 可按场次/批次查看排队总览。

## 数据与安全边界

以下内容只属于本地运行数据，不应提交到 Git：

- `.env` 及任何包含口令、密钥、Cookie、代理订阅地址的配置
- `data/*.db`、SQLite WAL/SHM 文件
- `data/singbox/` 下的节点配置和日志
- `logs/` 下的运行日志
- Playwright 浏览器缓存、临时文件和 Python 缓存

`.gitignore` 已覆盖上述内容。登录态与数据库中的业务数据请按实际部署环境单独备份。

## 开发检查

```bash
python -m compileall -q app main.py
python -m uvicorn main:app --host 127.0.0.1 --port 8080
curl http://127.0.0.1:8080/api/v1/health
```

服务正常时，健康检查会返回包含 `status: "ok"` 的 JSON。首次启动会自动创建数据库表；是否写入演示卡密由 `SEED_DEMO_KEYS` 控制。

## 许可证

当前仓库未附带单独许可证文件。后续如需公开分发，请补充适用的许可证和第三方依赖声明。
