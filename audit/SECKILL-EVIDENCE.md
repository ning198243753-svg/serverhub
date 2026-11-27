# 秒杀通道稳定性取证报告：HTTP 通道 vs 浏览器通道

- 取证时间：2026-11-27 23:30 起（Asia/Shanghai）
- 设备：`3460731842002KJ`（V2171A / PD2171），KernelSU `su` 可用，adb 1.0.41 在线
- 部署根：`/data/local/tmp/serverhub`，应用 chroot 内 `/opt/app`，端口 8000，`APP_ENV=production`
- 取证方式：**只读**。全部日志用 `adb exec-out su -c 'cat ...'` 流式拉取（未在设备上新建/修改日志文件）；DB 按任务许可先 `cp` 到 `/sdcard/seckill_audit/` 再 `adb pull`，本地以 `file:...?mode=ro` 只读打开。**未 kill 进程、未重启、未改 .env / DB / 代码。**
- 本地副本目录：`E:\project\tmp\seckill-raw\`（`rootfs_logs/`、`deploy_logs/`、`db/seckill_audit/`）。下文行号均指该副本，与设备文件逐字节一致（拉取后 `wc -l` 与设备端一致：48,876 / 53,729）。
- 代码行号：以 **`git HEAD e83c0dc`** 为准（`git show HEAD:app/services/purchase_manager.py` = 1,261 行），可复现。取证期间工作区被并行修改（`purchase_manager.py` 已 1,335 行），故行为描述一律按 HEAD 陈述，并在受影响处单独标注。

---

## 1. 数据可得性

### 1.1 日志文件清点（全部可用）

应用日志目录 `/data/local/tmp/serverhub/rootfs/opt/app/logs/`，共 11 个文件、**48,876 行**，覆盖 **2026-11-17 18:50 → 2026-11-27 23:30**（连续 11 天）：

| 文件 | 行数 | 起始 | 备注 |
|---|---|---|---|
| `app.log.2026-11-17` | 2,039 | 18:50:33 | 当天首次部署，含 10/12 次浏览器登录实测 |
| `app.log.2026-11-18` | 2,898 | 00:00:46 | 仅心跳 |
| `app.log.2026-11-19` | 5,164 | 00:00:52 | 仅心跳 |
| `app.log.2026-11-20` | 5,266 | 00:00:08 | 仅心跳 |
| `app.log.2026-11-21` | 5,026 | 00:00:17 | 仅心跳 |
| `app.log.2026-11-22` | 5,194 | 01:28:26 | 仅心跳（NTP 失败 609 次） |
| `app.log.2026-11-23` | 5,591 | 00:00:28 | 仅心跳 |
| `app.log.2026-11-24` | 3,901 | 00:00:16 | 仅心跳（NTP 失败 759 次） |
| `app.log.2026-11-25` | 4,570 | — | 仅心跳 |
| `app.log.2026-11-26` | 4,689 | 07:16:03 | 仅心跳（NTP 失败 852 次） |
| `app.log`（当前） | 4,538 | 11-27 00:43 | 含 11-27 23:18 重装 + 重启 |

部署根 `/data/local/tmp/serverhub/logs/`（watchdog 抓的 stdout，内容为 chroot 内 app.log 的镜像 + uvicorn stderr）：

| 文件 | 行数 | 覆盖 |
|---|---|---|
| `app.log` | **53,729** | 2026-11-14 16:01 → 11-27 23:30（比 rootfs 多出 11-14~11-17 16:01 的 dev 期） |
| `cloudflared.log` | 25,901 | 11-17T10:46Z → 11-27T08:23Z |
| `watchdog.log` | 60 | 11-17 17:59 起 |
| `boot.log` | 397 | 11-17 启动脚本输出 |
| `deploy-20261127-231858.log` | 29 | 11-27 重装日志 |

（另有 `deploy.log` / `rebuild.log` / `setup_apt|pip|pw.log`：设备上存在，属部署期输出，本次未拉取——不含业务数据。）

> 两个 app.log 是同一 logger 的两份输出：`deploy/app.log` 起点更早（11-14，`env=dev`），因此历史窗口取并集 = **2026-11-14 16:01 → 2026-11-27 23:30，共 13 天连续**。
> 保留策略 `LOG_RETENTION_DAYS=14`（设备 `.env`），故 **11-14 之前的数据已被轮转删除，不可得**。

### 1.2 数据库清点（**近乎全空，确认已被重装**）

只读打开 `app.db`（139,264 B）+ WAL（2,092,992 B，未 checkpoint），表行数：

| 表 | 行数 | 说明 |
|---|---|---|
| `purchase_jobs` | **0** | 抢购任务表完全为空 → 无任何抢购记录 |
| `operation_logs` | **48** | 仅 `system`(10) / `login`(35) / `admin`(3) 三类，**无 `purchase` 类** |
| `card_keys` | **1** | `KM-2025-AE94-FCC3`，`session_time=NULL`、`login_status=NULL`、`purchase_started_at=NULL`、`order_status=NULL` |
| `proxy_nodes` | **0** | 代理池未配置 |
| `worker_leases` | 1 | `scheduler` / `phone-1-18941` |

`operation_logs` 时间跨度仅两段：2026-11-17 10:50~11:30（重装前残留）与 2026-11-27 15:19~15:20。
证据：`app.db:operation_logs` 全 48 行 dump（本地 `db_dump.py` 输出），其中 `[login/login_start_fail] 启动扫码登录失败: Page.goto: Target page, context or browser has been closed`（id=12，created_at `2026-11-17 11:06:46.151449`）是库内唯一一条真实失败记录，属**浏览器通道登录阶段**。
目录里另有 `app.db.bak.20261127-231858`（139,264 B）与当日 `deploy-20261127-231858.log`，与 `app.log:4388-4397` 的 `init_db | Adding column purchase_jobs.batch_session/batch_no/heartbeat_at` 一致 → **11-27 23:18~23:19 做过一次重装/迁移，历史 purchase_jobs 已丢失**。

### 1.3 结论：证据路线

`purchase_jobs` = 0 行，按任务预案**切换到日志证据源**。日志 13 天连续、且生产日志级别为 `INFO`（`app.log:4388`：`日志初始化完成: level=INFO`），足以判定"是否发生过抢购尝试"：

- 抢购任务的所有阶段都会经 `PurchaseJob.log()` → `logger.info("purchase[%s] %s")`（`app/services/purchase_manager.py:54-56`，模块 logger 名 `app.services.purchase_manager`）。
- 全量日志（两份 app.log 合计 **102,605 行**，含互相重叠的部分；并集覆盖 13 天）中，`app.services.purchase_manager` 出现 **0 次**；子串 `purchase[` 出现 **0 次**。

**可用**：日志（13 天，102,605 行）、设备 `.env`、`activity.json`、DB 残留 48 行、云隧道日志。
**不可用**：`purchase_jobs` / `purchase` 类 `operation_logs`（被重装清空）、11-14 之前的日志（已轮转）。

---

## 2. 分场次明细表

### 2.1 抢购场次：**0 场**

在 13 天日志（两份 app.log 合计 102,605 行，含重叠）里，下列"抢购真的开打"必然出现的标记，**逐条为 0**：

| 关键标记 | 出现次数 | 代码出处（该标记必然落日志） |
|---|---|---|
| `抢购通道: HTTP` | **0** | `purchase_manager.py:813` |
| `抢购通道: 浏览器` | **0** | `purchase_manager.py:940` |
| `到点开抢（...），提前量 Xms` | **0** | `purchase_manager.py:838-847` |
| `T0 基准已锁定` | **0** | `purchase_manager.py:533-535`（齐射路径） |
| `齐射准备：` | **0** | `purchase_manager.py:516-522` |
| `调度抢购 key=... session=... region=...` | **0** | `scheduler.py:435-440` |
| `服务端拒绝：` / `HTTP 通道 CSRF 失效` / `HTTP 请求全部失败` | **0 / 0 / 0** | `purchase_manager.py:890 / 926 / 914` |
| `未抢到` | **0** | `purchase_manager.py:923` |
| `1100205` / `1101001` / `1100136` | **0 / 0 / 0** | 业务错误码，只会在抢购响应解析时落日志 |
| 关键词 `售罄` / `系统繁忙` / `尚未开始` / `CSRF` / `transport` | **0 / 0 / 0 / 0 / 0** | 同上（注：字面 `408`/`429`/`503` 会命中时间戳与本地端口，不可直接计数；按语义行核对为 0） |
| `POST /api/v1/keys/<KEY>/purchase/start`（access log） | **0** | 抢购入口（`keys.py:676`） |

对照：`/api/v1/keys/<KEY>/purchase/status` 只有 **1 次 GET 200**（`app.log:4423`，2026-11-27 23:20:16，运营手动查看），`/api/v1/admin/queue/batches` **1 次 GET**。

**根因（实测支持，两条独立路径都被堵死）**：
1. **自动调度**：`card_keys.session_time = NULL`（`app.db` id=1）。调度器按 `card.session_time` 计算 `target`，为空则该卡永不进入调度窗口（`scheduler.py:395-440`，`target - lead <= now <= target + grace` 无从成立）。
2. **手动发起**：`POST /{key}/purchase/start`（`keys.py:675-681`）要求 `card.key_status == "已使用" and card.login_state`（`keys.py:689`），而当前卡 `key_status="未使用"`、`login_state=NULL` → 该接口在现状下必然被拒。access log 里也确实 **0 次调用**。

**所以不是通道不稳，是根本没开抢。**

### 2.2 唯一有实测数据的"浏览器通道"行为：11-17 与 11-27 的 12 次登录/QR 会话

浏览器购买通道与登录共用同一套 Playwright / `browser_pool` 栈（`tencent.py:1474`、`browser_pool.py:143`），因此登录期实测是全库**唯一**能反映浏览器栈稳定性的样本：

| # | 启动时刻 | 卡密 | 打开活动页→出码 | 结局 | 来源行 |
|---|---|---|---|---|---|
| 1 | 18:53:18,541 | AE94-FCC3 | 18:53:18→18:53:42,564（未打印 ms） | 18:54:05 取消 | `2026-11-17:61,64,68,72` |
| 2 | 19:06:01,196 | AE94-FCC3 | 19:06:01→19:06:25,300 | **19:06:46,142 失败：`TargetClosedError: Page.goto: Target page, context or browser has been closed`** | `2026-11-17:135,141,163,183` |
| 3 | 19:06:47,075 | AE94-FCC3 | 19:06:47→19:07:11,331 | 19:07:17,225 取消 | `2026-11-17:194,208,215` |
| 4 | 19:07:18,856 | AE94-FCC3 | 19:07:18→19:07:43,313 | 未记录结局（19:12:02 进程重启中断） | `2026-11-17:221,252,565` |
| 5 | 19:12:32,293 | AE94-FCC3 | **出码 3,105ms**（页面 675/295ms，QR 1,625ms） | 19:13:22,523 取消 | `2026-11-17:586,589-592,621` |
| 6 | 19:13:39,889 | AE94-FCC3 | **出码 3,342ms**（页面 770/405ms，QR 1,673ms） | **19:14:04,771 `WARNING 扫码会话页面已断开`** + 进程重启 | `2026-11-17:641,644-647,660` |
| 7 | 19:15:08,045 | AE94-FCC3 | **出码 3,178ms**（页面 671ms，QR 1,616ms） | 19:20:05,376 取消 | `2026-11-17:715,718-720,835` |
| 8 | 19:20:06,731 | AE94-FCC3 | **出码 3,434ms**（页面 613/453ms，QR 2,714ms） | 19:21:48 进程重启 | `2026-11-17:838-841,902` |
| 9 | 19:22:01,684 | **CB14-3380** | **出码 3,360ms**（页面 1,379ms，QR 1,101ms） | 19:24:28 强制重下发→19:24:45 取消→19:24:48 删卡 | `2026-11-17:917,920-922,938-946` |
| 10 | 19:30:49,731 | AE94-FCC3 | **出码 3,010ms**（页面 794ms，QR 1,466ms） | **19:35:52,451 `扫码登录超时`**（300s 超时） | `2026-11-17:977-981,1004` |
| 11 | 11-27 23:20:28,399 | AE94-FCC3 | **出码 3,719ms**（页面 870ms，QR 1,341ms） | 23:20:37,907 取消 | `app.log:4425,4428-4430,4436` |
| 12 | 11-27 23:24:44,687 | — | QR 就绪 2,285ms（页面 888ms，attempt=1, tab_clicked=False） | 无出码行（23:25:08 释放上下文） | `app.log:4494,4499-4500,4503` |

### 2.3 11-18 ~ 11-26 的 9 天：**业务活动为零**

这 9 天共 **42,299 行**日志（2,898+5,164+5,266+5,026+5,194+5,591+3,901+4,570+4,689），其中 42,175 行是 `uvicorn.access` 的 `/api/v1/health` 与 `app.services.time_sync`。**剩余 124 行全部是公网扫描器/爬虫**对 `/`、`/officialsite`、`/Alvin9999/...`、各类 favicon 的探测（103×200 / 19×404 / 2×405，**0 条 `/api/` 请求**，逐日 0/40/0/21/3/1/58/0/1）。**这 9 天没有任何业务操作，设备空转。**

---

## 3. 通道对比表

| 指标 | HTTP 通道 | 浏览器通道 |
|---|---|---|
| **抢购实测样本量** | **0** | **0** |
| 成功次数 | **0（无样本，非"0 次成功"）** | **0（无样本）** |
| 失败次数 | **0（无样本）** | **0（无样本）** |
| 失败模式分布 | 无实测样本 | 无实测样本 |
| 通道级前置子系统实测 | 0 次触发（`purchase_http_first` 从未被调用到） | 12 次会话：**3 次异常**（1× `TargetClosedError`、1× `页面已断开`、1× `扫码登录超时`）、5 次运营主动取消、2 次被进程重启打断、2 次无结局 = **异常率 3/12 = 25%**（剔除 5 次主动取消后为 **3/7 ≈ 43%**） |
| 时序指标 | 无 `提前量 / 实际偏差 drift_ms` 样本 | 页面打开 288–1379ms（n=13，中位 671）；从启动到出码 3,010–3,719ms（n=7） |
| 代码路径是否可达 | 依赖 `runtime_config.purchase_http_first()==True` **且** `available is not None`（商品探测成功），否则直接落到浏览器分支（`purchase_manager.py:812`、`934-941`） | 兜底路径，HTTP 的三种失败都会回退到这里 |

**必须明确写清的结论**：**在本设备当前数据里，两个通道的抢购稳定性都无法用实测样本比较——两边都是 0。** 下文所有"谁更稳"的判断，只能来自①浏览器栈的登录期实测，②代码路径推断，且已分级标注。

### 3.1 通道失败模式清单（来自代码，标注为推断）

**HTTP 通道特有**（`tencent.py:703-740`、`777`；`purchase_manager.py:883-933`）：

| 模式 | 判定条件 | 代码行为 |
|---|---|---|
| 网关限频 408 / 432 | `response.status_code in (408, 432)` → `limited_now` | 按出口 IP 退避；`THROTTLED_CODES` 含 408/432/1100205（`tencent.py:63-67`） |
| 业务繁忙 1100205 | `code_num == 1100205` | 计入 `THROTTLED_CODES`，退避 |
| 尚未开始 1101001 | `code_num == 1101001` 或 msg 含"尚未开始" | 触发**逐出口迟到修正**（`tencent.py:1112-1114`，只信 1101001，不信 1100205） |
| 售罄 1100136 | `code_num == 1100136` | 终止该轮 |
| CSRF 失效 | body `code ∈ {CSRF-ERROR, CSRF_ERROR, CSRFERROR}`（HTTP 仍 200）或响应文本含 `CSRF` | `__csrf_rejected` → 重读 token → **回退浏览器**（`purchase_manager.py:926-933`） |
| transport 失败 | 请求完全没发出去（代理/网络） | `__transport_failed` → **回退浏览器**（`purchase_manager.py:911-920`），不当售罄收尾 |
| 服务端业务拒绝 | 1100106/1100107/1100110/1100111 | `__blocked` → 记录原因、不重试（`tencent.py:52-57`） |

**浏览器通道特有**（实测 + 代码）：

| 模式 | 实测证据 | 代码位置 |
|---|---|---|
| context / 页面崩溃 | **11-17 19:06:46 `playwright._impl._errors.TargetClosedError: Page.goto: Target page, context or browser has been closed`**（`2026-11-17:183-187`；`deploy/app.log:5018,5042`；DB `operation_logs` id=12） | `tencent.py:1474` 关闭上下文 |
| 页面超时 | **11-14 16:12:37 `Page.goto: Timeout 45000ms exceeded`**（`deploy/app.log:89,112`） | `login_manager.py:66` 捕获 `TimeoutError` |
| 页面断开 | **11-17 19:14:04,771 `扫码会话页面已断开`**（`2026-11-17:660`） | `login_manager.py:222-223` |
| 登录态/QR 超时 | **11-17 19:35:52,451 `扫码登录超时`**（超时值 `LOGIN_QR_TIMEOUT=300`） | — |
| 浏览器栈不可用 | access log `POST /keys/KM-.../login/start → 503`（11-17 19:06:46,158） | — |
| 代理重置 | **无实测样本**（`proxy_nodes`=0 行，未配置代理） | `browser_pool` / sing-box 切换 |

---

## 4. 时序证据（实测数字 + 来源行）

### 4.1 时钟偏差：T0 精度的物理下限（**最强的一组实测数据**）

`app.services.time_sync` 共 23,711 行，其中成功对齐腾讯 NTP **20,673 次**、失败 **3,037 次**：

| 日期 | 样本 | 最小 | 中位 | 最大 | 均值 | 标准差 |
|---|---|---|---|---|---|---|
| 11-17 | 603 | -113 | **-71** | +2,466 | -62 | 146 |
| 11-18 | 1,427 | -425 | **-330** | +11,141 | -281 | 503 |
| 11-19 | 2,545 | -693 | **-532** | +2,128 | -520 | 111 |
| 11-20 | 2,614 | -990 | **-764** | +6,210 | -774 | 205 |
| 11-21 | 2,482 | -1,186 | **-1,031** | +3,928 | -1,022 | 186 |
| 11-22 | 1,966 | -1,470 | **-1,338** | +1,249 | -1,323 | 196 |
| 11-23 | 2,778 | -1,695 | **-1,542** | +1,114 | -1,532 | 155 |
| 11-24 | 1,146 | -1,850 | **-1,666** | +3,025 | -949 | 1,018 |
| 11-25 | 2,262 | -2 | **+175** | +2,802 | +170 | 112 |
| 11-26 | 1,471 | -302 | **-183** | +6,352 | -165 | 258 |
| 11-27 | 1,379 | -573 | **-448** | +8,277 | -442 | 347 |
| **合计** | **20,673** | **-1,850** | **-668** | **+11,141** | **-713** | **624** |

- 符号：负（本机慢）= 17,921，正（本机快）= 2,752，零 = 0。
- `|偏差| ≥ 100ms`：19,261（**93.2%**）；`≥ 300ms`：15,881（**76.8%**）；`≥ 500ms`：12,427（**60.1%**）；`≥ 1000ms`：7,075（**34.2%**）。
- 逐日漂移呈单调恶化：11-17 中位 -71ms → 11-24 中位 -1,666ms，约 **-230ms/天（≈ -9.6ms/小时）**；11-25 因重启+重新对齐回到 +175ms。
- 校准失败 3,037 次，集中在 11-22（609）、11-24（759）、11-26（852）、11-27（801）——这些窗口内 `时间校准失败，使用本机时间`，偏移量只能沿用旧值并继续漂移。

**为什么这直接决定两通道的 T0**：`_wait_until_session_start` 用 `now_local() + offset_ms` 决定开打时刻（`purchase_manager.py:414`），漂移后的 `drift_ms` 也按同一补偿式计算（`purchase_manager.py:834-837`）；`T0 基准已锁定` 同样以 `offset` 反推（`purchase_manager.py:531-535`）。**offset 错 1s，两种通道都会整体晚/早 1s**——这是**通道无关**的系统性误差，手机端不做 NTP 校正时，单靠代码无法消除。

### 4.2 浏览器通道的首包到达成本（实测）

`登录页已打开 (Nms)` 全部 13 个样本（值 / 来源）：

```
288ms  [app.log.2026-11-17:597]  295ms  [:590]  396ms  [:650]  405ms  [:645]
453ms  [:839]  613ms  [:838]  671ms  [:718]  675ms  [:589]  770ms  [:644]
794ms  [:979]  870ms  [app.log:4428]  888ms  [app.log:4499]  1379ms [app.log.2026-11-17:920]
```

- n=13，min **288ms**，中位 **671ms**，p90 **870ms**，max **1,379ms**。
- **超过 `SECKILL_ADVANCE_MS=800`（设备 `.env`）的样本：3/13**；超过 1000ms：1/13。
- `登录二维码就绪 (... 耗时 Nms)`：1,113 / 1,416 / 1,625 / 1,673 / 2,285 / 2,714ms（n=6）。
- `从启动到出码 Nms`：3,010 / 3,105 / 3,178 / 3,342 / 3,360 / 3,434 / 3,719ms（n=7，中位 3,342）。

**可直接推出的结论**：浏览器通道的"页面可用时刻"本身就抖动 **288→1,379ms（跨度 1,091ms，约 3.8 倍）**，且尾部超过当前 800ms 提前量。若浏览器路径在 `T0-800ms` 才开始加载活动页，**至少 3/13 的样本会在开售正秒之后才具备点击条件**。

### 4.3 HTTP 通道的时序参数（配置值，非实测）

设备 `.env`：`PURCHASE_HTTP_FIRST=true`、`SECKILL_CONCURRENCY=6`、`SECKILL_DURATION=12`、`SECKILL_ADVANCE_MS=800`、`SECKILL_ROUND_INTERVAL_MS=20`、`SECKILL_HTTP_START_CONCURRENCY=1`、`SECKILL_ABORT_ON_SUCCESS=true`、`TIME_SYNC_INTERVAL_SECONDS=30`。
`_resolve_http_advance()`（`purchase_manager.py:557-572`）在自适应开启时按 `RTT/2 + margin` 计算，并夹在 `[min,max]` 内——**但本机从未执行过该函数（0 条日志）**，故无实测提前量/偏差。

### 4.4 环境可用性（影响"能不能抢"多于"通道稳不稳"）

- **应用自身**：`/api/v1/health` 24,097 次采样（11-17 18:51 → 11-27 23:30），**>180s 的空档 26 个，累计 18.6 小时**。最长的三次：11-18 04:06→06:11（124.9min）、11-18 06:11→08:11（119.8min）、11-18 01:58→03:45（107.7min）。若开售时刻落进这些窗口，任何通道都是 0%。
- **进程反复拉起**：`watchdog.log`（60 行）记录 11-17 18:05~18:50 期间 `app 未运行，启动` **24 次**、`连续 3 次健康检查失败，重启应用` **6 次**、`health=000` **22 次**；日志中 `address already in use`（`[Errno 98]`）`deploy/app.log` **6 次**（含 11-14 端口 8080 的 2 次），`rootfs/app.log.2026-11-17` 3 次（为其中重复）。
- **云隧道**：`cloudflared.log` 25,901 行，含 `ERR` 的行 **10,040**；ERR 行内的消息类型分布：`Failed to dial a quic connection` **7,647**、`Connection terminated` **1,784**、`Failed to refresh DNS local resolver` **320**、`retry` 7,754。（注：若按"任意行含该短语"统计，quic=7,649、terminated=1,841。）远程管理面长期抖动，切通道/改参数的操作窗口不可靠。

---

## 5. 结论与置信度

### 5.1 实测支持（可直接引用）

1. **13 天内本机没有发生过任何一次抢购尝试**。`purchase_jobs`=0 行；`app.services.purchase_manager` 日志 0 条；`抢购通道:HTTP/浏览器`、`到点开抢`、`T0 基准已锁定`、`齐射准备`、`调度抢购` 全部 0 条；`POST /purchase/start` 0 次；业务错误码 `1100205/1101001/1100136` 与关键词 `售罄/系统繁忙/尚未开始/CSRF/transport` 全部 0 次。多源交叉一致，置信度**高**。
2. **根因是 `card_keys.session_time=NULL`**（`app.db` id=1），调度器无从计算 `target`。不是通道问题。置信度**高**（DB 字段 + `scheduler.py:395-440` 逻辑）。
3. **手机时钟长期慢于腾讯 NTP**：20,673 个样本中 86.7% 为负偏移，中位 -668ms，60.1% 的样本 `|偏差|≥500ms`，单日漂移约 -230ms/天，另有 3,037 次对齐失败。这是**通道无关**的 T0 误差源。置信度**高**（原始行可逐条核对）。
4. **浏览器栈在登录期确实会崩**：12 次会话中 3 次异常（`TargetClosedError` / `页面已断开` / `扫码登录超时`），另有 1 次 `login/start → 503`；11-14 还有 1 次 `Page.goto: Timeout 45000ms exceeded`。异常率 **25%（3/12）**。置信度**中**（样本仅 12 次，且是登录不是抢购，但共用同一 Playwright/`browser_pool` 栈）。
5. **浏览器页面打开耗时 288–1,379ms，3/13 超出 800ms 提前量**。置信度**中**（n=13，单机型单网络）。

### 5.2 代码推断（未在本机实测）

1. **默认通道是 HTTP**：`PURCHASE_HTTP_FIRST=true`（设备 `.env`）+ `purchase_manager.py:812` 的 `runtime_config.purchase_http_first() and available is not None`。→ 只要商品探测成功，开抢会走纯 HTTP 突发，浏览器不加载活动页。
2. **HTTP 有三类可控回退**：`__csrf_rejected` → 重读 token 后回退浏览器；`__transport_failed` → 回退浏览器；`__blocked` → 直接判失败不重试。浏览器是**兜底通道**而非并列通道（`purchase_manager.py:883-941`）。
3. **HTTP 分支的失败可观测性更好**：每种失败都有独立日志与 `log_event` 分类（`purchase_blocked` / 回退提示），而浏览器分支的 context 崩溃只能靠 Playwright 异常文本（`TargetClosedError`），无法区分"代理挂了"还是"页面 OOM"。→ **若目标是"失败原因可归因"，HTTP 结构性占优**。
4. **浏览器通道的时序预算不足**：`SECKILL_ADVANCE_MS=800` 小于实测页面打开耗时的 p90（870ms），最大值 1,379ms。按代码 `wait_for_session` 在 `T0 - SECKILL_ADVANCE_MS` 才开始（`tencent.py:1424,1883,1950`），浏览器路径存在系统性的"迟到开打"风险。
5. **两条通道的"到点"实现精度不同（结构性差异，以 `git HEAD e83c0dc` 为准）**：
   - HTTP（HEAD）：`_wait_until_session_start` 只有一个粗等循环 `asyncio.sleep(min(remaining, 5.0))`，末段直接睡到目标，**没有单调时钟精对齐、没有预热的绝对发射点**（`purchase_manager.py:398-421`）。
   - 浏览器（HEAD）：`wait_for_session` 先粗等，再用 monotonic 反推绝对发射点、以 **20ms 粒度**持续校准，并在 `T0-10s` 预热 TCP/TLS（`tencent.py:1895-1919`）。
   → 在"提前量/实际偏差"这个维度上浏览器路径的实现更严谨；HTTP 路径的落点精度取决于 OS sleep 抖动。**该差异未在本机实测验证**（0 样本）。
   ⚠️ 注意：取证期间工作区正被并行修改，`purchase_manager.py` 已从 1,261 行变为 1,335 行，`_wait_until_session_start` 里新增了 `guard = 0.05` 与 `fire_at`，即**这一条改进可能已经在工作区落地**。本报告所有代码行号均以 `git show HEAD:<file>` 为准，可复现；引用时请按符号名检索。
6. `purchase_manager.py:475-476` 与 `tencent.py:1051-1053` 的注释记录了历史实测："快出口提前抵达被判「尚未开始」（1101001 × 3）、慢出口吃「系统繁忙」（1100205 × 25）"，以及"2026-11-03：10 并发齐射后整个开售正秒全部 408"、"2026-11-10 两场实测均在开售后立刻出现 432"。**这些是代码注释里的历史结论，本机日志无对应行，不可审计**，仅作背景。

### 5.3 无法验证

1. **HTTP 与浏览器通道的实际成功率、失败模式分布**——两边都是 0 样本，任何"某通道更稳 X%"的数字都是编造。
2. **`到点开抢...实际偏差 ±Yms` 的真实分布**——该行从未产生过。
3. **1100205 / 1101001 / 1100136 / 408 / CSRF / transport 在本机网络下的实际出现频次**——从未触发。
4. **代理相关失败**——`proxy_nodes`=0 行，代理池从未配置，无法评估"代理重置"类失败。
5. **11-14 之前的任何抢购历史**——日志保留 14 天，已被轮转。
6. **离线基准 vs 设备实测**：仓库内 `audit/bench_channel_timing.py` 是另一路对「HTTP 粗等 vs 浏览器 monotonic 精对齐」的**离线合成基准**（asyncio sleep，不联网、无手机参与）。它不属于本报告的设备证据，**不要把它的毫秒数当成本机实测**；本报告的通道时序结论只来自 §4 的日志行。

---

## 6. 建议（只给方向，不改代码）

**第 0 步（否则一切对比都是空谈）**
1. 给至少 1 个卡密写入 `session_time`（当前全为 NULL），并确认 `SCHEDULER_ENABLED=true`、`PURCHASE_START_LEAD_SECONDS=60` 的调度窗口能命中。验证方法：开售后立刻 grep `调度抢购 key=`、`抢购通道: HTTP|浏览器`、`到点开抢`——这三行是"真的开打了"的最小证据集。
2. 抢购前 5 分钟确认 `/api/v1/health` 连续 200（当前 11 天里有 18.6 小时空档），且 `watchdog.log` 无"连续 3 次健康检查失败"。

**默认通道**
3. **保持 `PURCHASE_HTTP_FIRST=true`（HTTP 优先、浏览器兜底）**。理由不是"实测更快"，而是：①HTTP 失败有 CSRF / transport / blocked 三分支可归因并自动兜底；②浏览器路径有 25% 的登录期异常率 + 页面打开 p90 870ms > 800ms 提前量，把它当主通道等于把 1/4 以上的场次交给一个会崩的进程；③HTTP 突发不占 Chromium 内存（每 context 约 860MB，`purchase_manager.py:956-957`）。
4. **什么情况下切浏览器为主**：a) CSRF/token 持续失效且刷新失败（HTTP 每条请求都会被判 `__csrf_rejected`）；b) 代理/网络层 transport 失败率高（走了兜底也等于白跑）；c) 商品探测 `available is None`（代码里本来就会落到浏览器分支）。这三种情况浏览器是唯一出路，不是更优选择。

**参数方向（仅建议，需真场次验证）**
5. 时钟：保持 `TIME_SYNC_INTERVAL_SECONDS=30` 不动；额外要求"开抢前 60s 内必须有一次成功对齐"，对 `时间校准失败` 做告警（本机 3,037 次失败说明这条链路会静默劣化）。**时钟误差 500ms 级别的场次，通道选择没有意义。**
6. 浏览器提前量：若必须用浏览器通道，`SECKILL_ADVANCE_MS` 应 ≥ 实测页面打开 p90+余量（≥1,500ms 量级），或改为在 `T0-3s` 就 `wait_for_session` 预热页面（实测从启动到出码中位 3,342ms，说明"启动→可用"就是秒级成本）。
7. HTTP 提前量：`_resolve_http_advance` 的自适应分支（RTT/2+margin）尚未在本机跑过一次，首次真场次建议先跑 1 个卡密、`SECKILL_HTTP_START_CONCURRENCY=1`，把 `实际偏差 ±Yms` 收下来再决定是否放开到 6 并发。
8. 采样设计：当前没有任何 A/B 数据。要做通道对比，最小可行方案是**同一天两场**（一场 HTTP、一场浏览器，各 1 卡密），把 `到点开抢`、`drift_ms`、错误码、`purchase/status` 结果对齐记录。没有这个，本报告的通道结论只能停在"结构性推断"。

---

## 附录 A：取证命令（可复现，全部只读）

```bash
# 日志（流式读取，不在设备落盘）
adb -s 3460731842002KJ exec-out su -c 'cat /data/local/tmp/serverhub/rootfs/opt/app/logs/app.log' > app.log

# DB（按任务许可先拷到 /sdcard 再拉，本地只读打开）
adb -s 3460731842002KJ shell 'su -c "cp .../app.db .../app.db-wal .../app.db-shm /sdcard/seckill_audit/ && chmod 666 /sdcard/seckill_audit/*"'
MSYS_NO_PATHCONV=1 adb -s 3460731842002KJ pull /sdcard/seckill_audit/ 'E:\project\tmp\seckill-raw\db\'

# 本地统计（python sqlite3 + 正则，见 tmp/seckill-raw/a*.py）
python a1_structure.py   # 行数/级别/logger 分布
python a3_markers.py     # 关键标记频次
python a5_timesync.py    # NTP 偏移统计
python a7_refine.py      # 带符号偏移 + API 分布
python a9_final.py       # 页面耗时 / 登录失败 / cloudflared
```

## 附录 B：本次取证在设备上产生的唯一副作用

`/sdcard/seckill_audit/{app.db, app.db-wal, app.db-shm}`（只读快照副本，共 2,265,024 B）。未触碰 `/data/local/tmp/serverhub` 下任何文件，未改 DB，未重启进程。如需清理：`adb shell su -c 'rm -rf /sdcard/seckill_audit'`。
