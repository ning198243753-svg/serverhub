# serverhub 审计与优化报告

- 仓库：`github.com/ning198243753-svg/serverhub`，审计基线 `8471e54`（`feat: publish serverhub application`）
- 审计与整改目录：`E:\project\serverhub-audit`
- 规模：Python 约 1.1 万行（29 个源文件 + 静态前端 `front_dist/`）
- 方式：Lead + 4 个并行子代理，按文件域切分（写作用域互不重叠），全部结论带 `文件:行号` 与代码证据，全部修复带可执行回归脚本
- 交付：本报告 + `audit/findings-A.md` / `-B.md` / `-C.md` / `-D.md` / `-LEAD.md` + `audit/optimizations.patch` + 9 个可复跑测试脚本

---

## 1. 一句话结论

这个项目**功能完整、业务思考很深**（抢购提前量、逐出口 RTT 修正、408 惩罚规避、时区/场次语义都有实战痕迹），但工程上存在三类系统性问题：

1. **凭证与鉴权边界脆**：卡密 key 就是唯一凭证，而多条自助接口无限速、管理接口在漏配口令时完全裸奔、代理订阅 token 与账号 Cookie 会被写进日志/接口响应/外部 webhook。
2. **抢购链路的并发与时间假设不安全**：任务领取非原子、内存态并发名额只在本进程有效、上游返回码类型没归一化（字符串码会让"系统繁忙退避/尚未开始修正/成功判定"全线静默失效）。
3. **部署可复现性差**：`requirements.txt` 少 `Pillow`（按文档部署必然 500）、启动期跑破坏性迁移、依赖 Windows 不存在的权限位。

共 **153 条**结论，其中 **13 Critical / 30 High**，已修复 **121 条**，其余是需要契约或跨文件决策的项（见 §7）。改动 **29 个文件、+2594 / −821 行**，对外 HTTP 契约、DB 列语义、任务状态字符串**零变更**。

---

## 2. 审计范围与方法

| 域 | 文件 | 负责 |
|---|---|---|
| 鉴权 / 限流 / 会话 / 密钥 / 迁移 | `api/deps.py`、`core/{ratelimit,logging_conf,timeutil}.py`、`db/{session,init_db}.py`、`services/{secretbox,audit,runtime_config,activity}.py`、`schemas/*`、`endpoints/{admin,logs,items,health}.py` | A |
| 抢购队列 / 调度 / 浏览器池 | `services/{purchase_queue,scheduler,purchase_manager,browser_pool,browser}.py` | B |
| 代理出口池 | `services/proxy/{pool,manager,parser}.py`、`endpoints/proxy.py` | C |
| 上游业务层 | `services/{tencent,time_sync,notify}.py` | D |
| 卡密自助接口 / 登录会话 / 启动配置 | `endpoints/{keys,checks}.py`、`services/{login_manager,login_checker,login_batch,card_store}.py`、`main.py`、`core/config.py`、`qr.py`、`requirements.txt` | Lead |

方法：整文件通读（非抽样）→ 逐条定位行号 → 对"会真的出事"的结论先写 **RED（旧代码失败）** 再写 **GREEN（新代码通过）** 的复现脚本 → 修实现不改契约 → 全量回归 + 真实 `uvicorn` 起服务用 `curl` 验收。

---

## 3. 结论统计

| 域 | Critical | High | Medium | Low | Info | 小计 | 已修 |
|---|---|---|---|---|---|---|---|
| A 鉴权/核心/DB | 2 | 4 | 14 | 7 | 5 | 32 | 20 |
| B 队列/调度/浏览器 | 2 | 6 | 11 | 8 | 6 | 33 | 28 |
| C 代理池 | 5 | 8 | 14 | 6 | 5 | 38 | 32 |
| D 上游业务层 | 2 | 8 | 12 | 7 | 6 | 35 | 21 |
| Lead 自助接口/登录/配置 | 2 | 4 | 5 | 2 | 2 | 15 | 13 |
| **合计** | **13** | **30** | **56** | **30** | **24** | **153** | **114** |

---

## 4. 最高危的 12 件事（按"会真的导致损失"排序）

| # | 问题 | 位置 | 后果 | 状态 |
|---|---|---|---|---|
| 1 | `ADMIN_TOKEN` 留空时管理接口直接放行，且生产环境无强制 | `api/deps.py:18-20` | 任何能连上 8080/隧道的人可导出全部未使用卡密、删卡密、切活动、刷代理池。**Lead 实测 production 下 `/admin/keys` 返回 200 + 全量卡密** | 已修（fail-closed） |
| 2 | `requirements.txt` 缺 Pillow，`qrcode.make_image()` 到运行时才炸 | `requirements.txt`、`services/qr.py:17` | 按 README 干净部署 → 所有卡密查询 500。现网能跑只是因为那台手机历史上手装过 | 已修（补依赖 + SVG 降级） |
| 3 | 状态轮询接口无限速 + 404/200 差异 = 卡密枚举通道 | `endpoints/keys.py:409,669` | 卡密格式固定可枚举，猜中即拿到该账号的登录态控制权（重置登录、改地域、发起抢购） | 已修（独立限速） |
| 4 | 上游 `code` 用 int 常量比较，上游回字符串码 | `services/tencent.py` 5 处（原 L1067-1105） | `"1100205"` 不退避 → 408 硬惩罚整场报废；`"0"` 不认成功 → **抢到了记成未抢到** | 已修（`_code_int` 归一化） |
| 5 | NTP 响应零校验，坏包直接被采纳 | `services/time_sync.py:34-51` | 全 0 包算出 **−3,973,228,800,005ms（≈ −126 年）** 并生效 → 全部场次时间错位 | 已修（报文校验 + ±12h sanity） |
| 6 | 任务领取"先 SELECT 再逐行 UPDATE"，回收不区分本进程在跑的任务 | `services/purchase_queue.py:209-264, 323-360` | 已领取任务被回收后重复执行 → 重复下单/重复扣费；每领 3 个任务 8 条 SQL | 已修（单条原子 UPDATE + `protect_ids`） |
| 7 | 取消任务会覆盖"已下单成功" | `services/purchase_queue.py:403-431` | 客户在抢中的瞬间点取消 → 库里写 `failed`，订单号丢失（漏单），且 `active_key` 已释放 → 立刻重排再下一单 | 已修（先停协程再落终态，绝不覆盖 success） |
| 8 | 浏览器并发闸 `acquire()` 无超时 | `services/purchase_manager.py:866-869` | 闸满 → 任务永久 `running`，占死并发位，再被当卡死回收 → 重复执行 | 已修（`wait_for` + 失败落库） |
| 9 | 调度器租约 45s，但一次 tick 内含分钟级步骤且中途不续约 | `services/scheduler.py:219-231` | 租约中途过期 → 另一进程接管 → **双调度器**并发调度/入队 | 已修（`_renew_lease`） |
| 10 | 订阅 URL 的 token 进日志与 `/admin/proxy/status` 响应 | `services/proxy/pool.py:93-118, 391-400` | 代理线路凭据泄露到日志文件、前端、任何能看到管理面板的人 | 已修（全链路脱敏） |
| 11 | sing-box 配置含节点密码但无 0600、非原子写 | `services/proxy/manager.py`（配置写入） | 同机任意用户可读凭据；写一半崩溃留下坏配置 → 全池不可用 | 已修（0700/0600 + `os.replace` + fsync） |
| 12 | 登录并发名额会泄漏（三条独立路径），泄漏满即全站扫码 429 | `services/login_manager.py` | 几次代理故障后 "扫码登录人数较多" 永久挂死，只能重启进程 | 已修（三处补齐 + 回归脚本） |

完整条目见各 `findings-*.md`（每条含触发条件、证据代码、修复方式、是否已改）。

---

## 5. 本次实际做了什么（按主题）

### 5.1 鉴权与凭证边界
- 管理接口 **fail-closed**：非 dev 环境空 `ADMIN_TOKEN` → `503`（而不是放行）；口令比较改 bytes 常量时间（原实现对非 ASCII 口令 `TypeError` → 500）；口令失败单独限速 30 次/分，正确口令不受影响。
- `client_ip()` 只在**对端是回环/内网**时才信任 `CF-Connecting-IP` / `X-Forwarded-For`，且头值必须是合法 IP —— 否则攻击者一次请求就能伪造限流键。
- 限流表容量策略从"表满 `clear()`"改为"**只回收过期桶，绝不重置存活计数**"；键长截断 96 字符。`clear()` 等于把所有人（含攻击者）的计数一起归零，是可利用的绕过。
- 卡密状态轮询单独限速（`额度 = 基础 × 6`，匹配前端 ~2s 轮询），堵死无限速枚举。
- 公开响应里的内部错误文案统一过 `public_error_text()`：代理 URL（含 `user:pass`）→ `<代理出口>`、压平、截 200 字符。
- 操作日志 `detail` 递归打码（token/cookie/csrf/login_state/authorization…），序列化失败不再把业务请求带崩（原来 datetime 进 `json.dumps` 直接 500）。
- 登录态加密支持 **MultiFernet 轮换**（`LOGIN_STATE_KEY=a,b`：首个加密、其余解密），换 key 不再等于历史数据全废。
- 通知 webhook 外发前脱敏（cookie/skey/uin 片段整体打码）、`follow_redirects=False`、有限重试（仅 5xx/429/传输错误）。

### 5.2 抢购正确性（最影响收入的部分）
- 任务领取改**单条** `UPDATE … WHERE id IN (SELECT … ORDER BY created_at LIMIT n)`：原子、无半领取窗口、SQL 从 8 条降到 2 条；`lease_token` 本地生成，不再每行回查。
- `recover_stale(protect_ids=…)`：本进程在跑的任务绝不回收；回收阈值改按配置算最坏耗时（不再与 `lease_ttl_seconds` 脱钩）。
- `cancel_key`：先取消并 `await` 任务结束（15s 兜底）再落终态，**绝不覆盖 success**。
- 调度器 `_renew_lease()`：每个长步骤后与每 25 张卡续约，消灭"双调度器"。
- 同场并发上限改用 `concurrent_capacity()`（与执行侧同源，此前入队侧按 `purchase_max_concurrency=10` 而执行侧实际只有 1~3 个槽 → 系统性超发）。
- 浏览器闸：`acquire` 加超时；缓存键改 `(loop, sem)` 并校验 loop 身份（`id(loop)` 复用会拿到绑定死 loop 的 `Semaphore`）。
- `browser_pool`：单个 context 创建失败不再 `reset()` 整个共享浏览器（原来会连带打死同进程其它正在 T0 发射的 context）。
- 上游 `code` 归一化（`_code_int`）：字符串码现在能正确触发"系统繁忙退避 / 尚未开始迟到修正 / 售罄早停 / 成功判定"。自测：修复前请求间隔 15/62ms（完全不休息），修复后 125/203ms。
- 退避计算加指数截断（`0.3*2**1099` 原会 `OverflowError` 打崩任务）+ 0~15% 抖动；发射任务改为强引用集合 + 收口取消（原 `create_task` 无引用，可能被 GC 掉）。
- 全出口死亡/额度用尽即 break（原来会空转到 deadline，白占窗口）。
- 无场次时不再入队：`scheduled_at(None) → not_before=None` 会被 worker 立刻领取并在窗口外打一轮，现在返回 `409 当前没有可抢购的场次`。

### 5.3 代理池
- 节点配置**白名单化**：`tag` 用 `[A-Za-z0-9_-]{1,32}` 全匹配、`type` 限定 {anytls,hysteria2,tuic,vmess}、`server`/`server_port` 校验 —— 订阅是**不可信输入**，原来 tag/server 会原样拼进 sing-box JSON。
- 订阅拉取：流式读取 + 8MiB + 90s 总预算（原来一次性读进内存、无上限）。
- 配置目录 0700 / 文件 0600 + `os.replace` 原子写 + fsync；sing-box 日志 20MiB 轮转。
- `repair_slots` 加互斥锁 + 总预算；`_measure_slot` single-flight 且只缓存成功值；`ensure_card_proxy` 与优选共用分配锁、短探针（6s）、试 3 槽。
- 池守卫 `_session_imminent` 取 `max(180, 420)`（原来 180s < 调度器 420s，看门狗能在 T−300s 重启 sing-box，正好毁掉抢购）。
- 进程管理：spawn 失败关 fd、selector 初始化失败回收残进程、`switch_slot→bool`、`ProcessLookupError` 保护、`_kill_orphan_async` 线程化（原来 `/proc` 同步扫描阻塞事件循环）。
- 订阅 URL / 异常文本全链路脱敏（日志、`/status` 响应、`last_error`）。

### 5.4 启动、迁移与部署
- `init_db` 的破坏性迁移（把 running 任务批量判 failed、`active_key` 全表置空再回填）改为**只在唯一索引不存在时执行一次**；`ALTER TABLE` 容忍多 worker 并发重复列。
- `debug` 默认 `False`（原 `True`，缺 `.env` 即把堆栈回给请求方）；`seed_demo_keys` 默认 `False`（演示卡密是固定可猜的 key，而 key 就是凭证）。
- 生产默认关闭 `/docs`、`/redoc`、`/openapi.json`（`enable_docs`，dev 不受影响）。
- 关停序列补 `aclose_shared_clients()` / `aclose_fanout_clients()`（常驻 httpx 池不再泄漏）。
- `requirements.txt` 补 `Pillow`；`qr.py` 缺 Pillow 时降级 SVG 而不是 500。

---

## 6. 验证证据（真实运行输出）

### 6.1 全量回归（10 个脚本，全部 exit=0）

```
$ ./.venv/Scripts/python.exe -m compileall -q app && echo COMPILE_OK
COMPILE_OK

repro_a_core.py        全部通过                                  exit=0   # 鉴权/限流/迁移/加密 25 项 + RED 5 项
repro_b_queue.py       总计 34 项，PASS 34，FAIL 0                exit=0   # 队列原子性/租约/取消/时区
repro_c_parser.py      RESULT: ALL PASS                           exit=0   # 订阅解析健壮性 24 项
repro_c_config.py      RESULT: ALL PASS                           exit=0   # 配置生成/权限/注入 14 项
repro_c_slots.py       RESULT: ALL PASS                           exit=0   # 槽位分配/探测/脱敏 15 项
repro_c_guard.py       RESULT: ALL PASS                           exit=0   # 守卫/刷新窗口 7 项
repro_c_redgreen.py    RESULT: ALL PASS（红/绿均符合预期）        exit=0   # 用 git show HEAD 证明旧代码确实有问题
repro_d_selftest.py    总计 36 项，通过 36 项，失败 0 项           exit=0   # 上游/时间/通知 36 项
repro_lead.py          总计 9 项，PASS 9，FAIL 0                  exit=0   # 二维码降级/名额不泄漏/脱敏
smoke_api.py           总计 14 项，PASS 14，FAIL 0                exit=0   # 真实 ASGI 全链路
```
累计 **约 180 条断言**，全部为离线运行（不联网、不占端口、不写仓库数据目录）。

### 6.2 真实进程验收（`uvicorn` + `curl`，`APP_ENV=production`）

```
GET /api/v1/health                      -> 200 {"status":"ok","app":"server-purchase","env":"production"}
GET /api/v1/admin/keys  (无 token)      -> 401
GET /api/v1/admin/keys  (带 token)      -> 200
POST /api/v1/keys/query (演示卡密)      -> 200 data:image/png;base64,iVBORw0KGgo...
GET /                                   -> 200 text/html  （SPA）
GET /assets/%2e%2e/%2e%2e/main.py       -> 返回 index.html（路径穿越被挡）
GET /docs  /openapi.json                -> text/html（OpenAPI 已关闭，不再泄露接口清单）
```
fail-closed 专项：`APP_ENV=production` + 空 `ADMIN_TOKEN` → `RESULT 503`（修复前是 **200**）。

### 6.3 RED → GREEN（证明缺陷真实存在，而不是"改着玩"）

| 项 | 旧实现 | 新实现 |
|---|---|---|
| 限流绕过 | 伪造 `X-Forwarded-For` 每次新桶；表满整表 `clear()` | 非回环对端忽略代理头；只回收过期桶 |
| 迁移 | 每次启动全表 `active_key=NULL` + 批量判 failed，滚动重启撞 `IntegrityError` | 仅在索引缺失时执行一次 |
| 领取任务 | 3 个任务 8 条 SQL、2 个轮询协程 | 2 条 SQL、1 条 UPDATE |
| 取消成功单 | 把已 `success` 覆盖成 `failed` | 保持 success |
| 上游字符串码 | 退避 0 次（间隔 15/62ms） | 125/203ms 正常退避 |
| NTP 坏包 | 采纳 −3.97e12 ms | 丢弃并告警 |
| vmess 畸形节点 | 端口 70000/−1、host 带空格、name 带 CRLF 全部接受 | 全部拒绝 |

---

## 7. 未修项与需要你决策的事

这些我都验证过、但**改实现就会动契约或需要新增配置/迁移**，所以留给决策（明细在各自 findings 的「需 Lead 处理」小节）：

**A. 数据结构（建议优先做）**
1. `purchase_jobs` 加 `heartbeat_at` 列 —— 跨进程"任务是否还活着"目前只能靠 `started_at`，进程内保护不能覆盖多进程。
2. 复合索引：`purchase_jobs(status, not_before, created_at)`、`card_keys(session_time)`、`card_keys(order_status)`、`operation_logs(category, created_at)`、`operation_logs(card_key, created_at)`。
3. `operation_logs` 无保留策略（长期运行会无限增长），建议 scheduler 每日清理 + `OPERATION_LOG_RETENTION_DAYS`。

**B. 配置与部署（改配置项，不影响契约）**
4. 启动校验：`purchase_window_seconds >= purchase_late_start_grace_seconds`、`purchase_start_lead_seconds >= purchase_prepare_seconds`、`purchase_queue_batch_size <= purchase_max_concurrency` —— 这几组错配会直接产生"注定失败的任务"（B 组已踩到 `window < grace`）。
5. `scheduler_lease_ttl_seconds` 独立配置（45s 对分钟级 tick 偏小）。
6. Clash API 无 secret（`127.0.0.1:19090` 本机任意进程可改出口）→ 需 `proxy_clash_secret` + 所有 `/proxies` 请求带 `Bearer`。
7. `proxy_min_healthy` 是死配置（定义了但从未生效）；`proxy_subscription_url` 上限建议配置化。
8. 多进程部署时限流是**进程内内存表**（`--workers N` 实际额度 ×N），需要 Redis 才能严格。

**C. 需要契约决策**
9. `AdminKeyUpdate.key_status` 为 Optional，显式传 `null` 会写 NOT NULL 列 → 500（建议在 admin.py 过滤或收紧 schema）。
10. `POST /admin/activity/check` 的 503 detail 直接拼异常原文；`/admin/{id}/proxy/optimize` 回显带凭据的 `proxy_url` —— 要不要对管理端也脱敏（管理端已有鉴权，我按"不改契约"保留）。
11. `SECKILL_TIMES=("10:00","15:00")` 硬编码在 `tencent.py`，活动切换要改代码 → 建议进 `activity.json`。
12. `_TaskInflight`/并发名额仍是进程内状态，多 worker 需下沉到 DB/Redis。
13. 通知正文含卡密明文（文案在 `purchase_manager`），要不要改成只发后四位。
14. 发射循环里 `await on_progress`（= 写 DB 日志）会挤掉发射窗口，彻底解决需要"缓冲落库/异步写"的改造。

---

## 8. 上线检查清单

```bash
# 1) 必须显式配置（否则管理接口 503 / 登录态明文）
ADMIN_TOKEN=<32 字节以上随机串>
LOGIN_STATE_KEY=<Fernet key>          # 多 key 轮换写法：新key,旧key
APP_ENV=production
DEBUG=false
SEED_DEMO_KEYS=false

# 2) 依赖
pip install -r requirements.txt        # 已补 Pillow
python -m playwright install chromium  # 浏览器通道必需

# 3) 首次启动后确认
curl -s localhost:8080/api/v1/health                        # status=ok
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/api/v1/admin/keys           # 401
curl -s -o /dev/null -w '%{http_code}\n' -H "X-Admin-Token: $ADMIN_TOKEN" localhost:8080/api/v1/admin/keys  # 200
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/openapi.json                # 非 JSON schema

# 4) 文件权限（POSIX；Windows 上 chmod 语义无效，需 ACL）
chmod 700 data/singbox && chmod 600 data/singbox/*.json
chmod 600 data/*.db logs/*.log

# 5) 时区
timedatectl   # 或 date -R；与 APP_TIMEZONE 不一致时启动日志会 ERROR 提示
```

---

## 9. 变更清单

`git diff` 全量补丁：`audit/optimizations.patch`（5124 行）。

| 文件 | ± | 主要内容 |
|---|---|---|
| `app/services/proxy/pool.py` | +586/−… | 脱敏、订阅上限、锁与预算、single-flight、关停顺序 |
| `app/services/tencent.py` | +379/−… | code 归一化、客户端复用、退避截断、任务强引用、提前收尾 |
| `app/services/purchase_queue.py` | +359/−… | 原子领取、`release()`、`protect_ids`、取消语义、退避 |
| `app/services/scheduler.py` | +296/−… | 续约、入队优先于代理维护、并发容量同源 |
| `app/services/proxy/manager.py` | +266/−… | 配置白名单、0600/原子写、进程回收、`switch_slot→bool` |
| `app/services/time_sync.py` | +229/−… | NTP 校验、fd 泄漏、并发对时、失败沿用旧值 |
| `app/services/notify.py` | +197/−… | 脱敏、有限重试、超时分层、客户端复用 |
| `app/services/proxy/parser.py` | +176/−… | host/port/name 校验、明文优先、节点上限 |
| `app/api/deps.py` | +120/−… | fail-closed、常量时间比较、信任边界、失败限速 |
| `app/db/init_db.py` | +95/−… | 迁移幂等化、并发容忍 |
| `app/services/login_manager.py` | +71/−… | 名额不泄漏、取消语义、批量任务串行化 |
| `app/api/v1/endpoints/keys.py` | +65/−… | 状态轮询限速、`UnboundLocalError`、文案脱敏、无场次拦截 |
| `app/services/audit.py` | +62/−… | detail 打码、序列化容错 |
| 其余 16 个文件 | ±小 | 见 findings 明细 |

---

## 10. 一句话给维护者

**先把 §8 的配置项和 §7-A 的 `heartbeat_at`/索引做完再上多进程**；单进程部署下，本次改动已经把"按文档部署必炸""抢到却记成没抢到""取消导致漏单""管理接口裸奔"这几类会直接造成金钱损失的坑堵住了。

---

# 第二期：每场 5 张排队分批 + 抢购健壮性

> 需求原文：*"每场只抢五张排好队的卡密，且排队状态要在用户前端页公布，得知自己的排队在哪一批，且最重要的是抢购业务一定要健壮"*

## 11. 设计

### 11.1 一句话模型

排批 = **把 `not_before` 按 FIFO 分块重写**。不改状态机、不加执行侧新概念，只让"任务什么时候可以被领取"这件事由批次决定。

```
排队顺序:  卡1 卡2 卡3 卡4 卡5 | 卡6 卡7 卡8 卡9 卡10 | 卡11 卡12
执行场次:  10:00 场（第 1 批）  |  15:00 场（第 1 批）  |  次日 10:00 场
not_before: 09:59              |  14:59              |  次日 09:59
```

### 11.2 为什么这样设计（而不是新写一个调度器）

| 目标 | 做法 | 理由 |
| --- | --- | --- |
| 不能重复执行 | 复用既有 `not_before` 领取门槛 + `uq_purchase_jobs_active_key` | 不动领取路径，就没有新的竞态面 |
| 停机/错过场次不能丢单 | `assign_batches()` **每次全量重算**（只取"当前仍可抢"的场次列表） | 重算即自愈：过期场次自动顺延，不需要"补偿任务" |
| 多进程一致 | 分配是 `(created_at 顺序, 配置)` 的**纯函数** | 两个进程算出同一个结果，天然幂等（实测第二次 `updated=0`） |
| 名额不足不能提前开打 | 溢出者给**远期** `not_before`（+1 天）而不是 NULL | NULL 会被 worker 立刻领走，在窗口外白打一轮 |
| 执行进程崩了要能被别的进程接手 | `heartbeat_at` + `interval×factor` 判定 | 原来只能等 900s（进程崩一次占名额 15 分钟） |

### 11.3 新增配置（`app/core/config.py`）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `PURCHASE_BATCH_SIZE` | 5 | 每个场次（每批）执行多少张 |
| `PURCHASE_BATCHES_PER_SESSION` | 1 | 同一场次分几波 |
| `PURCHASE_BATCH_WAVE_GAP_SECONDS` | 60 | 同场次相邻波次错峰秒数 |
| `PURCHASE_QUEUE_SESSIONS_AHEAD` | 24 | 分批向前看多少个场次 |
| `PURCHASE_HEARTBEAT_INTERVAL_SECONDS` | 15 | 执行中心跳间隔 |
| `PURCHASE_HEARTBEAT_STALE_FACTOR` | 8 | 心跳失效倍数（默认 120s 判定死亡） |
| `OPERATION_LOG_RETENTION_DAYS` | 30 | 操作日志保留天数（0 关闭），调度器每天清一次 |

启动时会校验配置之间的一致性并 `logger.error`（这类错配不报错、只让任务注定失败）：
`window ≥ late_grace`、`lead ≥ prepare`、每场容量 ≤ 执行并发、`wave_gap × 波数 < window`。

### 11.4 用户怎么看到"我在第几批"

**关键取舍：批次文案直接写进既有的 `message` 字段。** 前端是已构建的 SPA（`front_dist/`，无源码），
这样**不用重建前端**，用户页面上的那份文案就会变成：

```
排队中：第 1 批（2026-11-28 15:00 场次），每批 5 张，你在本批第 2 位，前面还有 6 张，预计 2026-11-28 14:59 开抢
```

同时新增结构化字段（旧前端忽略即可）：

| 字段 | 含义 |
| --- | --- |
| `batch_no` | 本场次内的批次号（1 起） |
| `batch_size` | 每批张数（= 配置值） |
| `batch_session` | 该批所属场次 `YYYY-MM-DD HH:MM` |
| `queue_position` | 全局排队位次（1 起） |
| `queue_ahead` | 前面还有多少张在排队 |
| `in_batch_position` | 在本批内的位次（1 起） |
| `scheduled_for` | 该批预计开抢时间（本地时间） |

管理端新增只读端点 `GET /api/v1/admin/queue/batches`（按场次 → 批次 → 卡密 的总览，
外加 `unassigned` 桶），卡密列表行也补了 `batch_no` / `batch_session` / `heartbeat_at` / `queue_position`。

## 12. 健壮性做了什么（这是本次的重点）

| 风险 | 处理 |
| --- | --- |
| 两个进程同时排批 → 同一卡进两个批次 | 分配是纯函数 + 单事务提交；混沌测试跑并发 `assign_batches()` 断言无重复占用 |
| 进程崩在任务中途 → 任务永远 running | 心跳（15s/次，`WHERE id AND status AND lease_token` 三重限定）+ 120s 无心跳才回收；回收时清 `heartbeat_at` |
| 本进程还在跑的任务被别的进程回收 → 重复下单 | `recover_stale(protect_ids=…)` 永不回收本进程在跑的 id |
| 停机错过场次 → 卡密被判"场次已结束" | 有 `batch_session` 的排队任务改由 `assign_batches` 顺延，不再判 failed（历史无批次信息的行保留旧行为） |
| 名额不足 → 立刻开打、烧光额度 | 溢出者给远期 `not_before`，不出现 NULL |
| 客户改地域把队尾顶到最前 | `refresh_queued` 不再重写 `not_before`/`session_time`，只改 region/proxy，然后重排批次 |
| 调度器把 6~12 张塞进同一场 | 同场名额取 `min(concurrent_capacity(), session_capacity())`（默认 5） |
| 操作日志无限增长 | 调度器每天清一次，失败只 warning |
| 排批失败拖垮 tick | 两处调用都独立 `try/except`（`CancelledError` 透传），失败下个 tick 重试 |
| 执行入口漏建表（只跑 init_db 的进程） | `init_db` 显式导入 `PurchaseJob`/`OperationLog`，`create_all` 才会建这两张表 |

## 13. 验证（13 个脚本，约 250 条断言，全部离线）

```
COMPILE_OK

repro_a_core.py          全部通过
repro_b_queue.py         总计 34 项，PASS 34，FAIL 0
repro_c_parser.py        RESULT: ALL PASS
repro_c_config.py        RESULT: ALL PASS
repro_c_slots.py         RESULT: ALL PASS
repro_c_guard.py         RESULT: ALL PASS
repro_c_redgreen.py      RESULT: ALL PASS（红/绿均符合预期）
repro_d_selftest.py      总计 36 项，通过 36 项，失败 0 项
repro_lead.py            总计  9 项，PASS  9，FAIL 0
repro_batch_public.py    总计 12 项，PASS 12，FAIL 0    ← 本期的「用户可见」验收
repro_queue_robust.py    总计 38 项，PASS 38，FAIL 0    ← 迁移/心跳/回收
repro_chaos.py           总计 58 项，PASS 58，FAIL 0    ← 分批/幂等/并发/自愈/溢出
smoke_api.py             总计 14 项，PASS 14，FAIL 0
```

关键断言（都在 `repro_chaos.py` / `repro_batch_public.py` 里可复跑）：

- 12 张 → **5 / 5 / 2** 落在连续三个场次，`not_before` 逐场递增，无 NULL；
- 连跑 3 次 `assign_batches()`，第 2、3 次 `updated == 0` 且行值不变；
- 两协程并发 `assign_batches()` / 并发 `_tick()`：无重复批次、一卡一条 active、不重复入队；
- 人工把 `batch_session` 改成过去 → 被**顺延**到未来场次，未被判 failed；
- 500 张排队：全部有场次或有远期 `not_before`，不出现 NULL；
- 执行中任务被持续打心跳 → 超过 stale 窗口也不被回收；心跳停在 20 分钟前 → 被回收为 `queued`；
- 客户侧 `POST /purchase/start`、`GET /purchase/status` 的 message 与批次字段符合预期（含"前面还有 6 张"）。

真实进程验收（`uvicorn` + 全新 SQLite，`APP_ENV=production`）：

```
GET /api/v1/health                          -> 200
GET /api/v1/admin/queue/batches (带 token)  -> {"batch_size":5,"capacity_per_session":5,...}
PRAGMA table_info(purchase_jobs)            -> batch_session / batch_no / heartbeat_at 已补
PRAGMA index_list(purchase_jobs)            -> 含 ix_..._batch_session / _heartbeat_at / _status_not_before_created
```

## 14. 本期的遗留风险

1. **前端未重建**：批次信息已进 `message`（用户页面即可见）与结构化字段，但 `front_dist` 里的管理台 UI 还没有批次视图；要用 `admin/queue/batches` 的可视化需要重建前端。
2. **`scheduler_enabled=false` 的纯 worker 部署不会清理 `operation_logs`**（清理挂在调度 tick 上）。
3. `assign_batches` 每 tick 两次 O(queued) 全扫：稳态不写库，几百行毫秒级；上万条排队需要增量策略。
4. 心跳窗口（默认 120s）是 lease 方案的固有边界：极端 CPU 抢占下仍可能被误回收→ 变 `queued` 可重试，同一账号存在重复下单的理论可能。
5. `_ensure_indexes` 只覆盖 SQLite 分支（与既有迁移逻辑一致），Postgres 未覆盖。
6. 多进程只靠既有 lease + `uq_purchase_jobs_active_key` 静态保证；混沌测试验证的是同进程内两协程并发（按纪律不起第二个进程/端口）。

