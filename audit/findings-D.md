# findings-D.md — 上游业务层审计（tencent / time_sync / notify）

审计范围（**只改这三个文件**）：
`app/services/tencent.py`（原 1929 行 → 现 2086 行）、`app/services/time_sync.py`（135 → 284）、
`app/services/notify.py`（89 → 242）。

- 行号约定：**「原 Lxxx」= 审计时 HEAD 的行号（代码证据照抄原文）；「现 Lyyy」= 修复后的位置。**
- 未触碰：`purchase_manager.py` / `purchase_queue.py` / `scheduler.py` / `browser*.py` / `proxy/*` /
  `login_*.py` / `app/api/**` / `app/core/**` / `app/db/**` / `app/models/**` / `front_dist/`。
- 对外契约：所有公开函数签名、返回结构、错误码语义、状态字符串均未变。已用
  `inspect.signature` 逐个比对（见「验证」§V3），`(False, {"__csrf_rejected"/"__blocked"/"__transport_failed": ...})`
  三种失败载荷语义原样保留，`CsrfRejected` 仍按原条件抛出。
- 全程未对腾讯接口发起真实抢购/登录：所有 HTTP 走 `httpx.MockTransport`，NTP 只测纯函数
  （唯一一次意外外呼见「验证」§V5，已加硬断网护栏）。

调用方（契约来源，已 grep 确认）：
`purchase_manager.py:21-37`、`login_manager.py:10-14`、`login_checker.py:22-27`、`scheduler.py:23-24`、
`card_store.py:17`、`app/api/v1/endpoints/{admin,keys,checks}.py`、`scheduler.py:71`（`sync_time_offset`）。

---

## Critical

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据 | 修复 | 已改 |
|---|---|---|---|---|---|---|
| D-C1 | `tencent.py` 原 L1067/L1069/L1072/L1074/L1105（现 L1184-L1229；`_code_int` 定义在 L148） | `rapid_purchase_fanout` 用 **int 常量**直接比上游 `code`，而上游会用**字符串**回码。 | 上游返回 `"code": "1100205"`（系统繁忙）/`"1101001"`（尚未开始）/`"1100136"`（售罄）时：①「系统繁忙」退避**完全不生效**，继续按 130ms 节奏往同一个 IP 加压 → 触发 408/432 硬惩罚，整场作废；②「尚未开始」迟到修正失效，快出口继续早到白烧额度；③售罄不早停；④`"code":"0"` 不被认成成功 → **抢到了却记成未抢到**。 | `if code != 1100205:` / `if code == 0 and success_deal is None:` / `if code == 1100136:` / `not_started_now = code == 1101001 or ...` / `if code == 1100205:` | 新增 `_code_int()`（bool→None，str/float 归一化），上述 5 处全部改用 `code_num`；`codes` 字典的 key 仍是 `str(code)`，日志格式不变。自测 7.1：修复前 0 次退避（请求间隔 15/62ms），修复后 125/203ms。 | 是 |
| D-C2 | `time_sync.py` 原 L34-51（现 L49-L117 `_ntp_offset_from_packet`） | NTP 响应**不做任何合法性校验**，直接 `struct.unpack` 取发射时间戳当服务器时间；偏移也没有合理区间检查。 | 一个坏包/中间设备伪造包/未同步服务器（全 0 报文、stratum 0、client 模式回显）就能算出天文偏移并且**被直接采纳**，`find_nearest_session`/`wait_for_session` 全部错位 → 所有场次打空。自测 1.2：全 0 包旧实现算出 **-3,973,228,800,005ms（≈ -126 年）**；1.3 client 回显包算出 -5ms 假偏移。 | 原：`unpacked = struct.unpack("!12I", data); server_sec = unpacked[10] - 2208988800; ...; return offset_ms` | 拆出纯函数 `_ntp_offset_from_packet()`：校验长度=48、leap≠3、mode∈{4,5}、1≤stratum≤15、发射时间戳非 0、RTT≤2s；返回前再经 `_OFFSET_SANITY_LIMIT_MS`（±12h）过滤，越界只告警不采纳。 | 是 |

## High

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据 | 修复 | 已改 |
|---|---|---|---|---|---|---|
| D-H1 | `time_sync.py` 原 L33-41（现 L92-L117） | UDP socket 只在**成功**分支 `client.close()`，超时/`recvfrom` 异常路径直接 `return None` → fd 泄漏。 | NTP 端口被防火墙 drop（生产常见）时，`scheduler.py:71` 每 30s 校准一次 × 3 个授时源 = 每 30s 泄漏 3 个 fd，一天 ~8600 个 → 进程 `EMFILE`，之后所有 socket（含 httpx）失败。 | `client = socket.socket(...)` … `data, _ = client.recvfrom(1024)` … `client.close()`（异常时跳不到） | 改 `with socket.socket(...) as client:`，任何路径都关闭。 | 是 |
| D-H2 | `time_sync.py` 原 L73-77（现 L181-L205） | 3 个 NTP 源**串行**查询，每个 timeout 1.5s。 | 最坏 4.5s（DNS 卡住时更久）；`sync_time_offset` 被 `scheduler` 每 30s 调用，并且 `current_offset_ms()` 在**抢购热路径**（`purchase_manager.py:507`）里 await → 若恰好在 T0 前缓存过期，任务会被对时卡住数秒后错过正秒。 | `for srv in NTP_SERVERS: ntp_offset = await asyncio.to_thread(_query_ntp_offset_ms, srv)` | 改 `asyncio.gather` 并发查询，按配置顺序取第一个可用样本，并加 `asyncio.wait_for` 硬上限（`1.0~2.5s`，因为 socket 超时不覆盖 DNS 解析）；最坏 2.5s。 | 是 |
| D-H3 | `time_sync.py` 原 L98-100 + L120-135（现 L181-L284） | 校准失败时 `return 0`，缓存层拿不到「失败」信息 → **用 0 覆盖上次已知的良好偏移**。 | 代理抖动导致某次 NTP/Date 全部失败时，上一场实测到的 +300ms 偏移被清成 0，接下来 30s 内所有场次时间整体偏移 300ms（早到→1101001，晚到→队尾）。 | `if not offsets: logger.warning(...); return 0`；`offset = await sync_time_offset(); _cached_offset_ms = offset` | 拆出 `_sync_offset_ms() -> int | None`（None=未知），`sync_time_offset()` 仍返回 int（契约不变，失败仍为 0）；`current_offset_ms()` 在 None 时**沿用上次成功值**并告警，仅「从未成功过」才落 0。失败后仍按 `time_sync_interval_seconds` 再试（不会每次调用都打网络）。自测 9.4。 | 是 |
| D-H4 | `tencent.py` 原 L682（现 L785） | 指数退避 `0.3 * (2 ** (rate_limited - 1))` 的指数**没有截断**。 | `rate_limited` 累计到 ~1100（`max_backoff=0` 不退避时 20 req/s × 55s 可达）时，`0.3 * 2**1099` 触发 `OverflowError: int too large to convert to float` → 整个抢购任务异常退出，`purchase_manager` 只能按「未抢到」收尾。 | `backoff = min(max_backoff, 0.3 * (2 ** (rate_limited - 1)))` | 新增 `_backoff_seconds(streak, base, cap)`：指数 `min(12, streak-1)`、`cap` 上限、叠加 0~15% 抖动（原实现无抖动，多出口会同相位共振）；`base<=0` 时精确返回 0，保留「配置为不退避」语义。自测 3.1。 | 是 |
| D-H5 | `tencent.py` 原 L1167/L1217/L1221（现 L1294-L1299 `spawn` / L1372-L1387） | `asyncio.create_task(launch(...))` **不保存引用**，`finally` 也直接 `pass`。 | Python 文档明确：事件循环只对任务持弱引用，未被引用的任务可能在 await 点被 GC 掉（这一发请求凭空消失）；任务内异常退化成 `Task exception was never retrieved`，抢购失败时无从排查。函数返回时在途任务也无人收口。 | `asyncio.create_task(launch(_slot, 1))` / `asyncio.create_task(launch(slot, wave))` / `finally: pass` | 新增 `launch_tasks: set` + `spawn()`（`add_done_callback(discard)`）；`finally` 里 `asyncio.wait(..., timeout=0.5)` 收口后再 cancel 残余（保留 do-goods 非幂等的「先等再取消」语义）。 | 是 |
| D-H6 | `tencent.py` 原 L776-790（现 L881-908） | `_FANOUT_CLIENTS` 以 **proxy 字符串**为 key 缓存常驻客户端，不区分事件循环。 | 客户端/连接池绑定创建它的 loop。热重载、测试、`asyncio.run` 之后再复用 → 全部出口请求 `RuntimeError: Event loop is closed`，齐射直接 0 发。（同一文件 `_SlotInflight` 早就用 `id(loop)` 区分了，这里没有。） | `_FANOUT_CLIENTS: dict[str, httpx.AsyncClient] = {}`；`client = _FANOUT_CLIENTS.get(proxy)` | 改 `weakref.WeakKeyDictionary[loop, dict[proxy, client]]`（用 loop 对象而不是 `id(loop)`，避免 id 回收后脏命中）；新增 `aclose_fanout_clients()` 供退出钩子。 | 是 |
| D-H7 | `notify.py` 原 L55-71（现 L86-L100、L146-L190） | webhook 外发前**没有任何脱敏**，`detail` 原样进 body（Server酱 路径直接 `str(detail)`）。 | 任何把 `login_state`/`cookie`/`csrf` 放进 detail 的调用方（现在没有，但接口向未来开放）会把登录态发到第三方 webhook；Server酱 的 URL 里还带 SendKey。 | `return {"event":..., "detail": detail or {}, ...}`；`"desp": message + "\n\n" + str(detail)` | 新增 `_safe_detail()`/`_redact()`/`_scrub_text()`：敏感字段名（cookie/csrf/token/skey/secret/password/authorization/卡密/ticket）整体打码为 `abc***yz`，任意字符串里内联的 `skey=`/`uin=`/`x-csrf-token:` 也打码；`detail` 超过 4000 字符改为 `{"truncated":True,"preview":...}`。自测 4.2/4.3/4.4。 | 是 |
| D-H8 | `notify.py` 原 L53（现 L127-L144） | 每次通知都新建 `httpx.AsyncClient`（TLS 握手 + 连接池新建），`timeout=5.0` 单值、无 `limits`。 | 抢购成功/失败通知与登录失效通知都是**突发且同时**的（多卡密并发），每次握手 200~600ms；webhook 挂掉时每个通知独占一个新连接池。 | `async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:` | 常量 `_TIMEOUT=Timeout(5.0, connect=3.0, write=3.0, pool=2.0)` + `_LIMITS`，按 loop 缓存客户端（WeakKeyDictionary）。 | 是 |

## Medium

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据 | 修复 | 已改 |
|---|---|---|---|---|---|---|
| D-M1 | `tencent.py` 原 L158/L216/L340/L843（现 L267/L320/L439/L968） | 登录复核、可用性探测、单发下单、无代理测速**每次调用都新建 AsyncClient**。 | 每次多 1 次 TCP+TLS 往返（跨境代理 200~600ms）；登录复核是开抢前的串行步骤，直接吃掉时间预算。 | `async with httpx.AsyncClient(timeout=8.0, follow_redirects=True, trust_env=False, proxy=proxy) as client:` | 新增 `_client_for(proxy, timeout, max_conn)`：按 (loop, proxy, 超时档位) 复用池，`keepalive_expiry=15s`（单发接口稀疏，避免拿回死连接，httpx 不自动重试）；`measure_slot_rtt_ms` 无代理分支改为复用（原实现在异常路径漏了 `aclose`）。Cookie/CSRF 是逐请求 header，不跨账号串号。 | 是 |
| D-M2 | `time_sync.py` 原 L56-63（现 L120-L152） | HTTP Date 头是**整秒截断**，原实现直接用它算偏移 → 系统性 **+500ms（0~1000ms 均匀）** 偏差。 | 在 ±1500ms 容差内被"吸收"成 0，但一旦 NTP 不可用、只剩 Date 对时，500ms 系统偏差足以让快出口早到（1101001）或慢出口掉队尾。 | `return int(parsed.timestamp() * 1000) - int(time.time() * 1000)` | 扣掉 `_DATE_TRUNCATION_BIAS_MS = 500`（截断期望值中点）；保留中位数聚合与 ±1500ms 容差判定。自测 2.1。 | 是 |
| D-M3 | `time_sync.py` 原 L60-61（现 L136-L143） | `parsedate_to_datetime` 对**不带时区**的 Date 头返回 naive datetime，`.timestamp()` 会按**本机时区**解释。 | 某些 CDN/网关回 `Date: Thu, 27 Nov 2025 14:00:00`（无 GMT）时，本机 +08 机器上整体错 8 小时（自测 2.2：-28,800,600ms）。 | `parsed = email.utils.parsedate_to_datetime(header_value); return int(parsed.timestamp()*1000) - ...` | naive 时显式 `replace(tzinfo=timezone.utc)`（RFC 7231 规定 Date 为 GMT）。 | 是 |
| D-M4 | `tencent.py` 原 L1201-L1214（现 L1335-L1347） | `if not pending and not dead_slots: alive = [...]` 这条「恢复」分支**不可达**（alive 为空 ⟹ 每个出口要么死要么在冷却；无冷却 ⟹ 全死），所以「全部出口被限频」只能等 deadline 到期后才打印。 | 所有出口都被 408/432 打进惩罚态后，函数继续空转最多 `duration_s`（12s），期间只 sleep，白占窗口，日志也看不到「全出口死」这个关键结论。 | `if not pending and not dead_slots:` / `else: wait = ...; await asyncio.sleep(...)` / `if not alive: await notify("全部出口都被网关限频...")` | 改为：`pending` 非空 → 等最短冷却；`pending` 为空 → 立即 `notify("全部出口都被网关限频，本场已无法继续")` 并 break。 | 是 |
| D-M5 | `tencent.py` 原 L1170-L1224（现 L1304-L1367） | 每出口 `max_per_slot` 额度用尽后，`fire()` 会直接 return，但外层 while 仍按 1ms 节奏不停 `create_task(launch())`。 | 波次阶段结束后到 deadline（默认 12s）之间会造出**上万个立刻返回的空任务**，抢占事件循环时间片（真正在途的请求回调被推迟），CPU 空转。 | `wave += 1` + `await asyncio.sleep(0.001)`（循环内无额度判据） | 在排波次前检查「是否还有出口剩余额度」，用尽即 `notify("各出口发射额度已用尽，本场结束")` + break。自测 7.2：修复后 1.75s 收尾，旧行为需空转到 3.2s。 | 是 |
| D-M6 | `tencent.py` 原 L499-L537（现 L576/L601/L1086/L1118） | 齐射循环里每一发都 `json=payload`，httpx 每次请求重新 `json.dumps` + `encode`。 | 3 并发 × 12s ÷ 120ms ≈ 300 发/账号，多账号叠加；热路径上的纯 CPU 浪费，且发生在最敏感的发射间隔里。 | `await client.post(act.do_goods_url, json=payload_base, headers=headers)` | 新增 `_json_body()` 一次性序列化（`ensure_ascii=False, separators=(",",":")`，字节级等价于 httpx 的编码口径），改用 `content=body`。 | 是 |
| D-M7 | `tencent.py` 原 L559-L566 与 L581-L588（现 L648-L664 `top_up()`） | 「补满在途」的两段 while 循环几乎逐字重复（只差调用时机）。 | 维护性：改一处漏一处会让「等待前补发」和「处理结果前补发」节奏不一致（历史上这两处正是丢发射窗口的高发点）。 | 两段完全相同的 `while len(inflight) < effective and ... >= next_launch:` | 提取成 `top_up()` 闭包，两处调用；`time.monotonic()` 由每轮多次改为每轮一次。行为等价（自测 5.1 覆盖）。 | 是 |
| D-M8 | `notify.py` 原 L68-L75（现 L146-L200） | 通知**无重试**：一次 `ConnectTimeout`/5xx 就永久丢失；失败只打一条 warning，事件名之外的上下文全丢。 | webhook 抖动时抢购成功通知丢失（用户以为没抢到，实际下单成功更难排查）。 | `response = await client.post(url, json=_payload(...))` + `if response.status_code >= 400: logger.warning(...)` | `_post()` 有限重试：仅 `httpx.TransportError` 与 5xx/429，间隔 `(0, 0.5, 1.5)s`，4xx 不重试；最坏 ~15s，全部发生在 fire-and-forget 任务里，不阻塞抢购。自测 4.1/4.6/4.7。 | 是 |
| D-M9 | `notify.py` 原 L78-89（现 L224-L242） | `notify_later` 无并发上限，`_tasks` 只增不减（靠 done 回调），事件过滤在 `notify()` 内部（已经建了任务）。 | webhook 卡住时最多挂 15s×N 个任务；被 `notify_events` 禁用的事件也在建任务。 | `task = asyncio.create_task(notify(...)); _tasks.add(task)` | 提前用 `_enabled_events()` 过滤；`len(_tasks) >= 64` 时丢弃并告警。 | 是 |
| D-M10 | `notify.py` 原 L53（现 L127-L145） | `follow_redirects` 未显式设置（httpx 默认 False，行为恰好安全），但没有任何注释或约束；`notify_webhook_url` 完全来自配置，指向内网即 SSRF。 | 若后续有人改成 `follow_redirects=True`，或运维把 webhook 配成内网地址（如 `http://127.0.0.1:23468`），就会从服务器侧访问内网服务。 | `httpx.AsyncClient(timeout=5.0, trust_env=False)` | 显式 `follow_redirects=False` + 注释（当前 `proxy`/内网地址不在本文件可校验范围，见「需 Lead 处理」L-3）。 | 部分（配置侧需 Lead） |
| D-M11 | `tencent.py` 原 L482-L485（现 L1070-L1073 等 5 处） | `rapid_purchase_http`/`rapid_purchase_fanout` 内部 `notify()` 会 `await on_progress(...)`，而 `on_progress` 是 `purchase_manager` 的 `job.log`（DB 写 + 推送）。 | 发射循环在处理结果后 await 一次 DB 写，期间**无法补发在途**；DB 抖动 50ms 就等于少打 1 发，直接体现在抢购成功率上。 | `async def notify(message): logger.info(message); if on_progress is not None: await on_progress(message)` | **未改**：改成 fire-and-forget 会打乱 `job.log` 的顺序（前端按顺序渲染），属于 `purchase_manager` 侧的展示契约 → 见「需 Lead 处理」L-1。 | 否 |
| D-M12 | `tencent.py` 原 L708-L733（现 L816-L836） | `duration` 到期收口固定 `asyncio.wait(..., timeout=2.0)`；这段时间与 `_session_fire_ready` 的下一场无协调。 | 场次间隔很近（人工连点「立即抢单」）时，上一场的收口等待会与新任务的预热/发射重叠，互相抢出口。 | `done_drain, pending = await asyncio.wait(inflight, timeout=2.0)` | **未改**（时序由 `purchase_manager` 的任务编排决定，属跨文件）→ 见 L-2。 | 否 |

## Low

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据 | 修复 | 已改 |
|---|---|---|---|---|---|---|
| D-L1 | `tencent.py` 原 L110-L121（现 L208-L222） | Cookie 过期判断用 `time.time()`（墙钟）。 | 本机时钟回拨/未同步时，过期 Cookie 会被当成有效（或反之），`_matching_cookies` 选中错误的一套同名 Cookie。 | `now = time.time(); if isinstance(expires,(int,float)) and 0 < expires < now: continue` | 保留墙钟（`expires` 本身就是 epoch 语义，必须配墙钟），已在 docstring 注明；改动会破坏语义，故仅记录。 | 否 |
| D-L2 | `tencent.py` 原 L1170/L1224（现 L1304/L1367） | 主循环 `poll` 粒度 1ms + `asyncio.wait(timeout≤0.05)`，忙等。 | 单场 12s 内约 12k 次循环唤醒；多账号并发时是纯 CPU 噪声。 | `await asyncio.sleep(0.001)`；`min(0.05, duration - elapsed)` | 未改：`0.001` 是刻意的低延迟让步，改大有丢发射窗口风险，收益小于风险。 | 否 |
| D-L3 | `tencent.py` 原 L1613-L1622（现 L1753-L1790） | `wait_for_session` 第一段按 20ms 唤醒轮询，最后 20ms 内精度受限。 | 发射点抖动可达 20ms（HTTP 通道用 monotonic 重新对齐，影响有限）。 | `await asyncio.sleep(min(1.0, max(0.02, remaining - advance_ms/1000.0)))` | 未改：`advance_ms` 本身给了 800ms 提前量，20ms 抖动在容差内；且改为 1ms 会显著提高唤醒频率。 | 否 |
| D-L4 | `tencent.py` 原 L242/L354/L610（现 L341/L448/L710） | 4xx 时 `response.text[:200]` 先**完整解码整个 body** 再截断；响应体没有大小上限。 | 网关返回大段 HTML 错误页（常见 50~500KB）时，每个并发都在热路径上解码整包。 | `return {"code": response.status_code, "msg": response.text[:200]}` | 未改：httpx 非流式读取下无法只取前 N 字节；改为流式会动到异常分类逻辑，收益低。 | 否 |
| D-L5 | `tencent.py` 原 L1903-L1910（现 L2055-L2062） | `parse_storage_state` 只捕 `json.JSONDecodeError`。 | 传入 `bytes`/非法类型时 `json.loads` 抛 `TypeError` 会冒泡（当前调用方都传 DB 里的 str，风险低）。 | `try: state = json.loads(raw) except json.JSONDecodeError: return None` | 未改：加 `TypeError` 属行为扩张，当前调用路径不可达；已在「需 Lead 处理」L-4 归到类型收敛。 | 否 |
| D-L6 | `time_sync.py` 原 L81-85（现 L153-L179） | Date 采样客户端原实现继承 `trust_env`（会走宿主机 `HTTP_PROXY`）。 | 部署机若残留 env 代理，对时会绕到该代理上（与抢购实际出口不一致，也可能把请求发给不可信代理）。 | `httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=...)`（无 `trust_env=False`） | 与 `tencent.py` 其余客户端口径统一为 `trust_env=False`；代理场景由 NTP 优先承担（NTP 走 UDP，不受 env 影响）。 | 是 |
| D-L7 | `time_sync.py` 原 L117（现 L245-L255） | 模块级单把 `asyncio.Lock()` 供所有 loop 共用。 | 3.12 下未持锁时跨 loop 可用，持锁时跨 loop 会 `RuntimeError`（重载/测试场景）。 | `_cache_lock = asyncio.Lock()` | 改按 loop 分发锁（`WeakKeyDictionary`），与 `tencent.py` 的口径一致。 | 是 |

## Info

| 编号 | 文件:行号 | 问题 | 说明 | 已改 |
|---|---|---|---|---|
| D-I1 | `tencent.py` 原 L734-L735（现 L837-L838） | `except CsrfRejected:` 死分支——函数体内从不 `raise CsrfRejected`（CSRF 失效走 `csrf_rejected` 标志）。 | 保留（删掉属于无收益改动，且它是「将来有人改回抛异常」的保险）。 | 否 |
| D-I2 | `tencent.py` 原 L1590-L1599（现 L1742-L1751） | `_first_launch_delay_ms()` **全仓无引用**（浏览器通道改用 `settings.seckill_advance_ms`）。 | 死代码；删除无风险，但属公开方法，保留以便回滚。 | 否 |
| D-I3 | `tencent.py` 原 L410-L433（现 L504-L527） | `_SlotInflight` 以 `id(loop)` 为 key 建信号量，且 `proxy=None` 时**完全不限流**。 | `id(loop)` 有回收复用风险，但 `asyncio.Semaphore` 在 3.12 不绑定 loop，实际无害；`proxy=None`（直连）不限频是有意为之（单出口不在池里）。 | 否 |
| D-I4 | `tencent.py` 原 L29（现 L32） | `SECKILL_TIMES = ("10:00","15:00")` 硬编码，`config.py` 里没有对应项。 | 活动改时段必须改代码；`find_nearest_session` 的选场逻辑与 `scheduler` 的窗口计算都依赖它 → 见 L-5。 | 否 |
| D-I5 | `tencent.py` 原 L1105-L1118（现 L1229-L1242） | 出口连续「系统繁忙」的退避上限 `seckill_fanout_congestion_max_backoff_ms=500`，与实网 408 惩罚（数十分钟）量级差 3 个数量级。 | 设计如此（408/432 才判死，1100205 视为软限流），但 500ms 抖动无法真正避开惩罚期，值得实测调参。 | 否 |
| D-I6 | `notify.py` 原 L10（现 L12） | `detail` 里的**卡密明文**（如 `title=f"抢单成功 {job.key}"`）会发到外部 webhook。 | 由 `purchase_manager` 的文案决定（运营需要看卡密），非本文件可控 → 见 L-6。 | 否 |

---

## 需 Lead 处理（跨文件 / 契约 / 配置）

| 编号 | 事项 | 涉及文件 | 建议 |
|---|---|---|---|
| L-1 | `rapid_purchase_*` 的 `notify()` 在发射循环内 `await on_progress(...)`（D-M11），一次 DB 写就少打一发。 | `tencent.py` + `purchase_manager.py`（`job.log` 是 DB 写 + WS 推送） | 二选一：①`job.log` 在抢购窗口内改为「内存缓冲 + 循环外落库」；②允许 `tencent.py` 对 `on_progress` 做 `asyncio.create_task` 异步化（会牺牲日志严格顺序）。两者都动契约，需 Lead 定调。 |
| L-2 | 浏览器通道 `wait_for_session`（现 L1753）/ HTTP 通道收口 2s（现 L815-L836）与下一场预热的重叠编排。 | `tencent.py` + `purchase_manager.py` | 建议在 `purchase_manager` 侧对同一卡密串行化「收口 → 下一场预热」。 |
| L-3 | `notify_webhook_url` 完全来自配置，无协议/私网校验（SSRF 面）。 | `notify.py` + `app/core/config.py` / `runtime_config.py` | 建议在配置校验层限制 `http(s)` 且拒绝私网/回环地址（10/8、172.16/12、192.168/16、127/8、169.254/16、::1），并保留 `follow_redirects=False`（本文件已是 False）。 |
| L-4 | `parse_storage_state` 只处理 str 输入（D-L5）；`storage_state` 结构在各调用方未做 schema 校验。 | `tencent.py` + `purchase_manager.py` / `login_manager.py` / `card_store.py` | 建议统一在读取处做一次结构校验（`cookies` 为 list、`name/domain/value` 为 str），避免上游脏数据把 `_matching_cookies` 抛异常。 |
| L-5 | `SECKILL_TIMES` 硬编码 10:00/15:00（D-I4），`config.py` 无对应配置。 | `tencent.py` + `app/core/config.py`（在别人范围） | 建议加 `seckill_times: list[str]`，`SECKILL_TIMES` 改为读配置（保持元组默认值，契约不变）。 |
| L-6 | 通知正文含卡密明文（D-I6）。 | `purchase_manager.py`（文案）+ `notify.py`（发送） | 若外部 webhook 由第三方托管，建议文案改为掩码（`KM-2025-AB**-****`），由 Lead 决定是否动用户可见文案。 |
| L-7 | 时间校准的**调用时机**：`purchase_manager.py:507` 在任务开始处直接 `await current_offset_ms()`；缓存周期 30s，恰好在 T0 附近过期就会卡住（本节 D-H2 已把最坏耗时从 4.5s 压到 2.5s 以内，但仍非 0）。 | `purchase_manager.py` + `scheduler.py` | 建议开抢前 `purchase_prepare_seconds` 窗口内**预热**一次 `current_offset_ms()`（或让 `scheduler` 的 30s 校准在 T0 前 10s 内主动刷新缓存），保证热路径永远命中缓存。 |
| L-8 | `seckill_http_max_inflight_per_slot` 的限流信号量是**进程内**的（`_SlotInflight`），多进程部署时同一出口 IP 仍会叠加。 | `tencent.py` + 部署形态 | 若为多 worker 部署，需要把每出口在途上限下沉到代理层/Redis 信号量；单进程部署可忽略。 |

---

## 验证（真实命令与输出）

### V1 语法编译（全仓）

```
$ cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe -m compileall -q app app/services/tencent.py
$ echo "exit=$?"
exit=0
```
（`-q` 无输出即全部通过。）

### V2 离线自测（36 项，全 mock，不联网）

```
$ cd /e/project/serverhub-audit && PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_d_selftest.py
```
关键输出（完整输出见 `audit/repro_d_selftest.out`）：

```
[PASS] 1.2 全 0（未同步）报文：旧实现算出天文数字，新实现丢弃 — old=-3973228800005ms new=None
[PASS] 1.5 短包：旧实现抛 struct.error，新实现返回 None — old=struct.error(unpack requires a buffer of 48 bytes) new=None
[PASS] 2.2 无时区 Date 按 UTC 解释（不受本机时区影响） — old=-28800600ms new=-1100ms（本机时区偏移 28800000ms）
[PASS] 3.1 限频 1500 次后退避不再抛 OverflowError — old=OverflowError(int too large to convert to float) new=2.150s
[PASS] 3.4 旧实现直接 int 比较：字符串码永远不命中 — 旧: '1100205' != 1100205 → 限频/迟到/售罄分支静默失效
[PASS] 4.1 5xx 触发有限重试（2×500 后成功） — requests=3
[PASS] 4.2 cookie 字段被整体打码 — {"event":"purchase_success",...,"detail":{"order_no":"202611270001","cookie":"ske***89","csrf_token":"012***ef"
[PASS] 4.5 日志不出现 webhook URL / SendKey — logs=[]
[PASS] 5.1 畸形/非 dict/非 JSON/繁忙 全部不崩，最终拿到成功单 — success=True deal={'deal_names': ['4核4G'], 'big_deal_no': 'D-9001'}
[PASS] 6.1 连续传输失败 → (False, {'__transport_failed': N}) 契约不变 — deal={'__transport_failed': 1}
[PASS] 7.1 字符串 code '1100205' 被识别为系统繁忙（旧实现不休息） — requests=3 gaps=[0.125, 0.203]
[PASS] 7.2 齐射在额度用尽后提前收尾（不再空转到 deadline） — elapsed=1.75s requests=3（空转到 deadline 需≈3.2s）
[PASS] 9.3 缓存命中不重复对时 — first=120 second=120 sync_calls_after_2nd=1 total=3
[PASS] 9.4 刷新失败沿用上次成功值（不再静默清 0） — third=120

====================================================================
总计 36 项，通过 36 项，失败 0 项
```

覆盖的路径：NTP 报文校验/坏包、Date 头（含无时区）、限频退避与 code 归一化、notify 脱敏/重试/4xx/超时、上游返回畸形 JSON（list / 非 JSON / 空 body）、上游超时、`1100205` 系统繁忙、`1101001` 尚未开始、`1100136` 售罄、传输层全失败、`CsrfRejected` 契约、CSRF 失效、偏移缓存命中与失败保持。

### V3 契约比对（签名未变）

```
$ ./.venv/Scripts/python.exe -c "... inspect.signature ..."
契约导入全部通过
rapid_purchase_http (storage_state: dict | None, csrf_token: str | None, goods_param: dict, proxy: str | None = None, on_progress: ... = None) -> tuple[bool, dict | None]
rapid_purchase_fanout (storage_state, csrf_token, goods_param, slots: list[FanoutSlot], on_progress=None, per_slot: int = 3, wave_gap_ms: int = 130, duration_s: int = 12, max_per_slot: int = 8, slow_gap_ms: int = 500, slot_advance_ms=None, session_monotonic=None) -> tuple[bool, dict | None]
sync_time_offset (samples: int = 7, timeout: float = 3.0) -> int
```
同时验证了所有调用方模块可正常导入：`purchase_manager` / `login_manager` / `login_checker` / `scheduler` / `card_store`。

### V4 未改动清单

`git status --porcelain` 中属于本组的只有：
```
 M app/services/notify.py
 M app/services/tencent.py
 M app/services/time_sync.py
```
`audit/` 下新增：`findings-D.md`、`repro_d_selftest.py`、`repro_d_selftest.out`。

### V5 测试过程中一次意外外呼（已修，如实记录）

首版自测里 `rapid_purchase_http` 自建 `AsyncClient` 时**没有**经过 `_TEST_TRANSPORT` 注入点，
导致该用例的 2 次 POST 真的发到了 `https://act-api.cloud.tencent.com/dianshi/do-goods`
（携带的是自测里伪造的 `skey`/`x-csrf-token`，服务端以 `HTTP 400` 拒绝，**未产生订单、未消耗额度**）。
处置：①给该客户端补上 `transport=_TEST_TRANSPORT`；②给 `time_sync` 的 Date 采样客户端也补上；
③在自测脚本里加**硬断网护栏**（覆写 `httpx.AsyncHTTPTransport.handle_async_request`，任何走到真实
socket 的请求直接 `AssertionError`），修好后 36 项全部在纯 mock 下通过。
