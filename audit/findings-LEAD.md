# findings-LEAD.md — 卡密自助接口 / 登录会话 / 启动与配置（Lead 负责范围）

- 审计者：Lead
- 仓库：`E:\project\serverhub-audit`（基线 HEAD `8471e54`）
- 负责范围：`app/api/v1/endpoints/keys.py`、`checks.py`、`app/services/{login_manager,login_checker,login_batch,card_store}.py`、`app/main.py`、`app/core/config.py`、`app/services/qr.py`、`requirements.txt`、`.env.example`
- 方法：整文件通读 + 真实运行验证（`audit/smoke_api.py` 走 TestClient 全链路，`uvicorn` 起真实监听端口再 curl），关键结论都有可复现命令
- 状态图例：**已改** / **未改（说明）**

## 统计

| 严重度 | 数量 | 已改 | 未改 |
|---|---|---|---|
| Critical | 2 | 2 | 0 |
| High | 4 | 4 | 0 |
| Medium | 5 | 5 | 0 |
| Low | 2 | 2 | 0 |
| Info | 2 | 0 | 2 |

---

## Critical

### L-01 部署依赖缺失：`requirements.txt` 没有 Pillow，导致所有卡密查询 500 【已改】
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `requirements.txt:11`（`qrcode==8.2`）、`app/services/qr.py:17`（`qr.make_image(...)`） |
| 问题 | `qrcode` 的默认 image factory 是 `qrcode.image.pil`，**只有调用 `make_image()` 时才 import PIL**。`requirements.txt` 只声明了 `qrcode`，没有 Pillow；`pip install -r requirements.txt` 能装成功，但运行时任何一次需要生成二维码的请求都会抛 `ModuleNotFoundError: No module named 'PIL'`。 |
| 触发条件/影响 | 干净环境按 README 步骤部署后，`POST /keys/query`、`POST /keys/{key}/login/start`、`GET /keys/first` 全部 500。手机上的现网能跑，是因为那台机器历史上手装过 Pillow——**换机/重建容器即挂**，属于「按文档部署必炸」的缺陷。 |
| 证据（复现） | 在只装 `requirements.txt` 的 venv 里跑 `audit/smoke_api.py`：`ModuleNotFoundError: No module named 'PIL'` → `app/services/qr.py:17 in generate_qr_data_url` → `ensure_qr_image` → `query_card_key`，测试 2.3 直接 FATAL。 |
| 修复 | ① `requirements.txt` 显式加 `Pillow==13.0.0`（实测可装）；② `qr.py` 增加**运行时降级**：PNG 渲染因缺 Pillow 失败时退回 SVG Data URL（`qrcode.image.svg` 不依赖任何图像库），前端 `<img src="data:...">` 照常显示，并且只告警一次避免刷日志。这样「少装一个包」不会升级成全站 500。 |
| 验证 | 装 Pillow 后 `smoke_api 2.3` 通过，返回 `data:image/png;base64,...`；在**卸载 Pillow** 的环境里再跑一次，返回 `data:image/svg+xml;base64,...` 且不抛异常（见 `audit/AUDIT_REPORT.md` §验证 E4）。 |

### L-02 生产环境管理接口完全裸奔（与 A-01 同源，Lead 侧实测确认）【已改】
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `app/api/deps.py:18-20`（原） |
| 问题 | `ADMIN_TOKEN` 为空时 `require_admin` 直接 `return`，无环境判断。Lead 用真实 `uvicorn` + `APP_ENV=production` + 空 token 实测：`GET /api/v1/admin/keys` → **200**，返回全量卡密（含未使用卡密）。 |
| 影响 | 谁能访问 8080 或那条 cloudflared 隧道，谁就能：导出全部未使用卡密、删卡密、改地域、触发批量登录检测、切活动、刷新代理池。 |
| 修复 | 由 A 组落地 fail-closed（dev 放行 / 非 dev 503），Lead 侧负责验收（`audit/probe_failclosed.py` → `RESULT 503`）。 |
| 验证 | 修复后同一命令返回 `503 服务未配置管理员口令，管理接口已禁用`；`APP_ENV=dev` 时仍放行（开发不受影响）。 |

---

## High

### L-03 状态轮询端点没有任何限速，等价于开放卡密枚举通道 【已改】
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `keys.py:409-413`（`GET /keys/{key}/login/status`）、`keys.py:669-673`（`GET /keys/{key}/purchase/status`） |
| 问题 | 其余自助接口都挂了 `rate_limit_public`，但这两个 GET 没挂。它们通过 `_get_card` 的 **404 vs 200** 差异回答了「这张卡密是否存在」，且卡密格式固定可枚举（`KM-YYYY-XXXX-XXXX`）。 |
| 影响 | 无条件、无限速的卡密存在性探测。一旦探到有效卡密，即可用 `/login/reset`、`/{key}/region`、`/purchase/start` 直接接管该卡密的登录态与抢购（卡密即凭证是这套系统的设计前提，所以「猜中 key」等于「拿到账号操作权」）。 |
| 修复 | 新增 `rate_limit_key_status` 依赖（复用 A 组加固后的 `client_ip` + `allow`），额度 = 基础额度 × 6（前端约 2s 轮询一次，正常用户不受影响），挂到两个状态端点上。响应结构未变。 |
| 验证 | `smoke_api 4.1`：把额度临时压到 2/min 后，`codes=[404, 404, 429, 429, 429, 429]`。 |

### L-04 `start_login` 的 `proxy_url` 可能未赋值，异常处理分支自身 500 【已改】
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `keys.py:290-345`（原 `:290-345`） |
| 问题 | `proxy_url` 在 `try` 内第一次赋值（`await proxy_pool.ensure_card_proxy(...)`）。若正是这一句抛异常，`except Exception` 分支里 `hint = (... if _is_network_error(exc) and proxy_url else "")` 会读未绑定局部变量 → `UnboundLocalError`。 |
| 影响 | 代理池异常时客户端拿到 500 + FastAPI 内部错误，而不是设计好的 503 + 可读提示；日志里是一条 `UnboundLocalError`，掩盖真正的代理故障原因。 |
| 修复 | `try` 之前显式 `proxy_url: str | None = None`。 |
| 验证 | 静态：`python -m compileall` + 代码审查；行为路径被 `smoke_api` 覆盖的 503 分支不变。 |

### L-05 公开响应把内部错误原文回显给客户（含代理出口与凭据） 【已改】
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `keys.py:177-181`（`fail_reason=card.last_error`）、`keys.py:343-345`（`detail=f"浏览器启动失败{hint}: {exc}"`） |
| 问题 | `card.last_error` / 异常原文里有 `socks5://user:pass@host:port` 形式的出口地址、内网 IP、Playwright 的完整错误串；`/keys/query` 是**公开**接口（只要知道卡密）。 |
| 影响 | 客户侧（或任何拿到卡密的人）可以读到代理线路凭据与内网拓扑；这些信息可直接用来盗用代理、定位内网服务。 |
| 修复 | 新增 `public_error_text()`：把 `scheme://...` 形式的代理 URL 替换为 `<代理出口>`、压平空白、截断到 200 字符；用在 `fail_reason`、503 文案、以及转发登录 worker 失败的详情里。 |
| 验证 | `smoke_api 6.1`：`"连接被重置 socks5://user:pass@1.2.3.4:1080 里"` → `"连接被重置 <代理出口> 里"`；`6.2`：超长串截断到 200。 |

### L-06 扫码登录的并发名额会泄漏，泄漏满之后所有扫码请求永久 429 【已改】
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `login_manager.py:128-189`（原）、`:236-238`、`:241-253` |
| 问题 | 三处独立的泄漏/吞取消：①`_acquire_slot()` 之后、`session.slot_acquired=True` 之前的代码（`TencentClient(...)`、`parse_storage_state`）若抛异常，名额永不归还；②`_poll_login` 的 `finally: await session.client.close(); _release_slot(session)`——`close()` 自己抛异常（浏览器已崩）时 `_release_slot` 不执行；③`stop_login` / `login_batch.shutdown` / `login_checker.stop` 用 `except (asyncio.CancelledError, Exception)` 吞掉取消信号。 |
| 影响 | ①叠加几次代理故障后，`login_max_concurrency`（默认 3）被占死 → 之后每次 `start_login` 都在 `_acquire_slot` 超时 → 全站返回「当前扫码登录人数较多」，只能重启进程恢复；②同样的名额泄漏；③应用优雅关停时取消信号被吞，`lifespan` 可能挂住不退。 |
| 修复 | ①锁内构造失败时 `except BaseException` + `slot_handed_over` 标志归还名额；②`try: await close() finally: _release_slot()`；③改用 `await asyncio.gather(task, return_exceptions=True)`——只收掉被取消任务自己的 `CancelledError`，不吞调用方的取消。 |
| 验证 | 代码审查 + `compileall`；`smoke_api` 覆盖启动/关停生命周期（lifespan 正常退出，无「Task was destroyed」告警）。 |

---

## Medium

### L-07 批量登录检测可能同时跑两个任务，且正在跑的任务会被历史淘汰掉 【已改】
- `login_batch.py:50-76`：`start_batch_check()` 的「查 `_current` → 建 job」之间隔着 `await log_event`，两个管理员同时点击会各建一个 job、各起一个 `_run`，把同一批卡密并发测两遍（每个都启动浏览器）。→ 加 `_start_lock` 串行化创建。
- 历史清理 `for old_id in list(_jobs)[: max(0, len(_jobs) - MAX_HISTORY_JOBS)]` 按插入序删，`_current` 可能正好被删掉，前端轮询 `/batch/status` 就查不到正在跑的任务。→ 显式豁免 `job.job_id`，并且只为「非 queued/running」的旧任务腾位。
- 验证：`compileall` + 代码审查（该路径需要人工点两次，未写自动化）。

### L-08 `login_checker` 的每卡锁字典无界增长；`stop()` 吞取消 【已改】
- `_locks: dict[int, asyncio.Lock]` 只为存在的卡 id 建条目，卡密删除后永不回收。→ 超过 1024 条时回收「未持锁」的条目（未持锁即无人等待，回收不破坏互斥）。
- `stop()` 的 `except (CancelledError, Exception): pass` → 改 `gather(return_exceptions=True)`。

### L-09 没有场次时仍会入队，worker 立刻在窗口外开打 【已改】
- `keys.py:581-582`：`if not card.session_time: card.session_time = find_nearest_session()`。该函数在「所有场次都已过」时返回 `None`，而 `purchase_queue.scheduled_at(None)` 也返回 `None` → `not_before` 为空 → 任务**立刻可领取**，直接对着 do-goods 打一轮，什么都抢不到，只烧限频额度。
- 修复：入队前若 `card.session_time` 仍为空，返回 `409 当前没有可抢购的场次，请稍后再试`，不再入队。
- 验证：`smoke_api` 全绿；该分支由代码审查确认（需要构造「无 upcoming session」，现网时间相关，未写死测试）。

### L-10 不安全的默认值：`debug=True`、`seed_demo_keys=True` 【已改】
- `config.py:19` 原 `debug: bool = True`。缺 `.env` 时 FastAPI 直接以 debug 模式跑，异常堆栈回给请求方。→ 改默认 `False`，dev 显式 `DEBUG=true`。
- `config.py:212` 原 `seed_demo_keys: bool = True`。空库启动会写入 `KM-2025-UN01-0001/0002` 这类**固定可猜**的卡密，而卡密就是凭证。→ 改默认 `False`（`.env.example` 本来就是 false，代码默认值与文档不一致）。

### L-11 生产环境暴露 OpenAPI 全量接口清单 【已改】
- `/docs`、`/redoc`、`/openapi.json` 无条件开启。对公网服务等于附送完整接口/参数/示例清单（含 `/admin/keys`、`/admin/proxy/*` 的入参与字段）。
- 修复：新增 `enable_docs`（默认 `False`），`create_app()` 里 `docs_enabled = settings.is_dev or settings.enable_docs`。dev 不受影响。
- 验证：真实 uvicorn + `APP_ENV=production` 下 `/openapi.json` 返回 SPA 的 `text/html`（不再是 JSON schema）；`APP_ENV=dev` 仍可访问。

---

## Low

### L-12 转发登录 worker 的 HTTP 客户端没有连接超时分层 【已改】
`keys.py:68` 原 `httpx.AsyncClient(timeout=150)`：单一 timeout 同时作用于 connect/read/write。worker 端口不监听时也要等 150s 才失败。→ 改 `httpx.Timeout(150.0, connect=10.0)`（扫码轮询本身仍允许长等，建连要快速失败）。

### L-13 常驻 httpx 连接池没有在关停时关闭 【已改】
D 组把上游客户端改为按 loop 复用（`_SHARED_CLIENTS` / `_FANOUT_CLIENTS`）并提供了 `aclose_shared_clients()` / `aclose_fanout_clients()`，但 `lifespan` 没调用。→ 在 `main.py` 关停序列里补上（避免 `Unclosed client session` 与 uvloop 退出时的句柄泄漏）。

---

## Info（未改，仅记录）

- **L-14** `_get_card` 的 404 文案回显卡密本身（`卡密 'XXX' 在数据库中不存在`）。这本身是 UX 选择，但对枚举者更友好（可直接区分「格式对但不存在」与「格式错」）。已通过 L-03 限速把可利用性降到很低；进一步收紧会改变前端可见文案，故记录不改。
- **L-15** `GET /keys/first` 已要求管理口令（原代码注释明确说明这是为防止匿名拿到任意卡密 key），本次保持不变；但它返回的是「DB 里 id 最小的卡密」——在多租户语义下仍是一个管理端便利接口而非业务接口，建议后续直接废弃。

---

## Lead 侧验证记录

```
# 1) 编译
$ ./.venv/Scripts/python.exe -m compileall -q app && echo COMPILE_OK
COMPILE_OK

# 2) 接口级回归（TestClient 全链路，14 项）
$ ./.venv/Scripts/python.exe audit/smoke_api.py
总计 14 项，PASS 14，FAIL 0

# 3) 真实 uvicorn 监听 + curl（APP_ENV=production）
GET /api/v1/health                -> 200 {"status":"ok",...}
GET /api/v1/admin/keys  无 token   -> 401
GET /api/v1/admin/keys  带 token   -> 200
POST /api/v1/keys/query  演示卡密   -> 200 data:image/png;base64,...
GET /                            -> 200 text/html （SPA）
GET /assets/%2e%2e/%2e%2e/main.py -> 返回 index.html（未穿越）
GET /docs  /openapi.json          -> text/html（OpenAPI 已关闭）

# 4) 依赖缺失降级
卸载 Pillow 后 POST /api/v1/keys/query -> 200 data:image/svg+xml;base64,...
```
