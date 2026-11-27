# findings-B.md — 抢购队列 / 调度器 / 浏览器池审计

- 审计者：`purchase-concurrency`（子代理 B）
- 仓库：`E:\project\serverhub-audit`（HEAD `8471e54`）
- 负责范围（只改这些）：`app/services/purchase_queue.py`、`scheduler.py`、`purchase_manager.py`、`browser_pool.py`、`browser.py`；`app/models/purchase_job.py` 未改（无必要，建议见文末）
- 环境：`.venv` Python **3.12.10**，SQLAlchemy 2.0.55 / aiosqlite 0.22.1 / SQLite **3.49.1**（WAL + busy_timeout=5000）
- 读取方式：全部文件完整读（`purchase_manager.py` 分 4 段、`purchase_queue.py` 分 3 段、`scheduler.py` 分 2 段），每条结论均定位到行号并附代码证据；关键结论用 `audit/repro_b_queue.py` 在临时 SQLite 上做了**先失败后通过**的验证（不联网）。
- 行号约定：`原` = 审计时 HEAD 的行号；`改` = 本次修复后的行号。

状态：`已改` / `未改` / `建议(Lead)`

---

## Critical

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据代码片段 | 修复方式 | 已改 |
|---|---|---|---|---|---|---|
| B-01 | `purchase_queue.py:323-360`（原）→ `:362-455`（改，`stale_threshold_seconds`/`recover_stale`） | `running` 回收只按 `started_at` 时间戳，**没有心跳、也不区分「本进程正在执行」**。 | 一个仍在执行的任务只要跑过阈值（原硬编码 900s，与 `lease_ttl_seconds=45` 无关）就被无条件改回 `queued`，下一轮被**再领取再执行** → 同一卡密重复下单/重复烧额度。可达路径：任务在浏览器闸上排队（`purchase_manager.py:868` 无限等待——已另修）、或 `purchase_start_lead_seconds`/`purchase_prepare_seconds` 放大后的长等待。 | `update(...).where(status=="running", started_at < threshold).values(status="queued", worker_id=None, lease_token=None, started_at=None)` —— 无任何 liveness 判据；`_run` 每 120s 调一次。 | ①`recover_stale(protect_ids=…)` 跳过本进程 `_active_job_ids` 里的任务；②阈值 `max(900, lead+prepare+window+seckill_duration+120)`，不再与配置脱钩；③回收时把 `message` 复位为 `排队中`、并记录回收条数。跨进程 liveness 仍需 `heartbeat_at` 列（见需 Lead 处理 1）。 | **已改** |
| B-02 | `purchase_queue.py:403-431`（原）→ `:531-593`（改，`cancel_key`） | 取消是「先改库成 failed + 清 `active_key`，再 `task.cancel()`」。取消瞬间进程可能正在 `rapid_purchase_*` 的发射循环里，请求已发出；即使这一发**已经下单成功**，任务自己写回 `success` 也会被 `finish` 的 `status=='running'` 条件丢弃（`finish:277-321`）。 | 客户点「取消/重置登录态」时刚好抢到单 → 库里被写成 `failed`、订单号丢失（漏单）；同时 `active_key` 已释放，客户立刻重排 → 同一账号重复下单。 | `cancel_key` 先 `values(status="failed", …, active_key=None, lease_token=None)`；随后 `finish()` 因 `status != running` `rowcount=0` 直接丢弃（`finish` 里 `logger.info("忽略过期 worker 写回")`）。 | 改为**先取消并 `await` 任务真正结束（15s 超时兜底），再落终态**；落终态只针对该 `record.id` 且 `status in (failed, running)`，**绝不覆盖 `success`**；无在跑任务时退回「只取消 queued」。 | **已改** |

## High

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据代码片段 | 修复方式 | 已改 |
|---|---|---|---|---|---|---|
| B-03 | `purchase_queue.py:209-264`（原）→ `:208-274`（改） | 「先 SELECT 再逐行 UPDATE」，且每行再 SELECT 一次 `lease_token`。**实测未出现重复领取**（条件 UPDATE 有效），但：每领取 N 个任务要 **1+N×2 条 SQL**（实测 3 个任务 = **8 条**）；批量领取不是一次写事务；且正确性依赖 pysqlite「只读语句自动提交」的行为，换 Postgres/asyncpg 或改隔离级别会退化成读快照升级失败（`SQLITE_BUSY_SNAPSHOT`）。 | 多 worker 同秒轮询时放大锁竞争与 DB 往返；驱动/隔离级别变化后会出现 `database is locked` 与「领了一半」的窗口。 | `select(...)` → `for row in rows: update(...).where(id==row.id, status=="queued")` → `select(lease_token).where(id==row.id)` | 改成**一条** `UPDATE … WHERE id IN (SELECT id … ORDER BY created_at, id LIMIT n)`，token 本地生成后一次写入，再按 token 回读（同一写事务）。实测：3/4 个任务只需 2 条 SQL、1 条 UPDATE。 | **已改** |
| B-04 | `purchase_manager.py:866-869`（原）→ `:868-900`（改） | 浏览器并发闸 `await browser_gate.acquire()` **无超时**。 | 闸满时任务永久挂起：worker 并发槽位（`len(self._running)`）被占死，库里永远是 `running`，还会被 B-01 当卡死回收 → 重复执行。 | `browser_gate = _browser_gate(); gate_acquired=False; await browser_gate.acquire(); gate_acquired=True` | `asyncio.wait_for(acquire(), timeout=max(5, late_grace+60))`；超时按既有文案风格标记 `failed` + `_persist(失败)` + `log_event("purchase_late_skip")` + 通知，且不泄漏许可。 | **已改** |
| B-05 | `purchase_manager.py:69-79`（原）→ `:71-81`（改） | 闸按 `id(asyncio.get_running_loop())` 缓存 `Semaphore`。旧 loop 被 GC 后 `id` 会被新 loop 复用，取回绑定已死 loop 的 `Semaphore`（`_LoopBoundMixin`）→ 首次 await 抛 `RuntimeError: … bound to a different event loop`。 | 进程内多次 `asyncio.run()`、内部重启、hot-reload 后浏览器通道整体不可用。 | `loop_id = id(asyncio.get_running_loop()); gate = _browser_gates.get(loop_id)` | 缓存 `(loop, semaphore)` 并校验 `cached[0] is loop`，不匹配即重建。 | **已改** |
| B-06 | `browser_pool.py:117-125`（原）→ `:117-133`（改） | 创建 context 失败就 `await self.reset()` —— **销毁整个共享浏览器进程**。 | 单个账号 context 创建失败（坏代理/脏 storage_state/瞬时抖动）会连带关掉同进程其它正在 T0 发射的 context（最多 `purchase_browser_max_concurrency` 个）。 | `except Exception: logger.warning("创建浏览器上下文失败，重建浏览器进程"); await self.reset(); …` | 只在 `self.running` 为 False（进程真断开）时 `reset()` 重建；否则仅对本次创建重试一次。 | **已改** |
| B-07 | `scheduler.py:219-231`（原）→ `:250-270` + `:85-98`（改） | 一次 `_tick` 只 `lease.acquire` 一次，**中途不续约**；而 tick 里的 `_maybe_repair_proxy`（同步等 `repair_slots`，注释自称分钟级）、`_expire_unpaid_orders`、`_refresh_offset`（NTP 采样）都远超 `lease_ttl_seconds=45`。 | 租约在 tick 途中过期 → 另一进程立刻接管 → **双调度器**同时调度/写占位/入队（`active_key` 只挡重复任务，挡不住重复占位与超发）。 | `if not await lease.acquire("scheduler", ttl_seconds=…): return` 之后全是长 await，再无第二次 acquire。 | 新增 `_renew_lease()`（复用 `lease.acquire` 的 `worker_id==me` 分支做续约）：每个长步骤后、卡密循环每 25 条续约一次；续约失败立即 `return`。 | **已改** |
| B-08 | `purchase_queue.py:449-458`（原）→ `:595-605`（改，`_forget`） | `_running_by_key` 的 done 回调**无条件** `pop(card_key)`。 | 同一卡密前后两个任务并存（`cancel_key` 清 `active_key` 后立即重排）时，旧任务的回调删掉**新任务**的映射 → 之后 `cancel_key` 取不到 task，只改库不取消进程（取消失效 + 重复下单）。 | `lambda _task, key=…: self._running_by_key.pop(key, None)` | `_forget(key, job_id, task)`：只在该 key 当前映射的 task **就是**结束的这个 task 时才 pop；同时清理 `_running`/`_active_job_ids`。 | **已改** |

## Medium

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据代码片段 | 修复方式 | 已改 |
|---|---|---|---|---|---|---|
| B-09 | `purchase_queue.py:381-387` + `scheduler.py:37-46`（原） | `start()` 不幂等：重复调用起第二个轮询；且 `_run` 若非取消退出，**没有任何留痕或重启**。 | 重复 lifespan/reload → 两个轮询各自按 `len(self._running)` 算容量 → 实际并发翻倍（浏览器 OOM）；`_run` 静默死亡后队列再无人消费，日志里只有一条普通 exception。 | `self._task = asyncio.create_task(self._run())`（无守卫、无 done 回调） | 加 `if self._task and not self._task.done(): return`；`add_done_callback` 里 `task.cancelled()` 之外打 `logger.error`；`stop()` 幂等（重复调用不抛）。实测 `start()`×2 → 轮询数 **2→1**，`stop()` 后残留 **1→0**。 | **已改** |
| B-10 | `purchase_queue.py:459-463`（原）→ `:607-648`（改） | 轮询异常后固定 `max(0.5, poll)`（默认 1s）重试，无退避。 | DB 被锁/磁盘满时 1Hz 刷 `logger.exception` 并持续冲击 DB。 | `except Exception: logger.exception("…轮询异常")` 后固定 `sleep` | 连续失败指数退避 1→2→4→…→30s 封顶，成功一次即复位；日志带下次重试间隔。 | **已改** |
| B-11 | `purchase_queue.py:389-400`（原）→ `:501-529`（改） | `stop()` 只取消/等待，**不处理「已被领取但协程还没跑起来」的任务**。协程未进入 → 其 `finally`/`CancelledError` 分支都不会执行 → 库里停在 `running`，被 `enqueue` 的 `active_key` 去重挡住，直到回收阈值（默认 900s）。 | 部署重启/热更新时正好有任务刚被领取 → 客户点「立即抢单」一直显示「执行中」。 | `for task in list(self._running): task.cancel(); gather(...)` | 取消后对每个已领取记录调用新增的 `release(job_id, lease_token)`：`status running → queued`，清 `lease_token/worker_id/started_at`，`message="排队中"`；只匹配仍 running 且 lease 一致的行，不会覆盖终态。 | **已改** |
| B-12 | `scheduler.py:279-282`（原）→ `:298-303`（改） | 同场次并发上限用 `settings.purchase_max_concurrency`，worker 实际用 `purchase_queue.concurrent_capacity()`（浏览器模式下还会被 `purchase_browser_max_concurrency` 夹一次）。 | `PURCHASE_MAX_CONCURRENCY=10`、`PURCHASE_BROWSER_MAX_CONCURRENCY=1`、`PURCHASE_HTTP_FIRST=0` 时同场排 10 个，worker 只放 1 个，其余 9 个等到超过 `late_grace` 后全部「并发已满…已放弃」。 | `max_capacity = max(1, settings.purchase_max_concurrency)` | 改用 `purchase_queue.concurrent_capacity()`，与执行侧同源（实测 capacity=1 时同场只入队 1 个，其余顺延）。 | **已改** |
| B-13 | `scheduler.py:229-231`（原）→ `:250-270`（改） | tick 内**先**做代理维护、**后**调度卡密；`_maybe_repair_proxy` 在开抢前 900s 窗口内同步 `await proxy_pool.repair_slots()`。 | 修复跨过开抢时刻 → 本轮 `enqueue` 被推迟，任务到场即「迟到」（`_execute` 直接放弃）。 | `await self._maybe_refresh_proxy(db, now); await self._maybe_repair_proxy(db, now)` 在 `select(CardKey)`/`enqueue` 之前 | 抽出 `_schedule_cards()`，**先入队**再做代理维护（入队后 `has_pending(120)` 也会天然抑制「重启 sing-box」类刷新）。 | **已改** |
| B-14 | `purchase_queue.py:339-359`（原）→ `:425-455`（改） | 「场次已结束」用 `purchase_window_seconds` 算，而执行侧迟到容忍是 `purchase_late_start_grace_seconds`，两者无一致性校验。 | 若 `WINDOW < LATE_GRACE`（如 10 / 120），仍在补抢窗口内的排队任务被判「场次已结束，任务未执行」（实测复现：`status=failed msg=场次已结束，任务未执行`）。 | `ended = now_local() - timedelta(seconds=settings.purchase_window_seconds)` | 截止时间取 `max(window, late_grace)`；另建议启动时校验配置（需 Lead 处理 3）。 | **已改** |
| B-15 | `purchase_manager.py:874-879`（原）→ `:904-931`（改） | 闸后迟到判定：①时间基准漏了业务时钟偏移 `offset_ms`（同文件其它判定都带）；②判定后**只改内存 job，不落卡密**，卡密停在「待完成 + `purchase_started_at` 占位」，15 分钟内不会再调度，而前端看到任务 `failed`。 | 与前面 `558-576`「并发已满→失败」路径行为不一致；客户看到失败但卡密仍待完成、点「立即抢单」也没用。 | `late_by = (now_local() - target_dt).total_seconds()`；`job.status="failed"; job.message=…; return`（无 `_persist`） | 时间基准改为 `now_local() + offset`；补齐 `order_status="失败"` + `_persist(key_status="已使用")` + `log_event("purchase_late_skip")`，文案仍在原风格上扩展。 | **已改** |
| B-16 | `browser.py:135-148`（原）→ `:135-156`（改） | `create_context` 里两次 `add_init_script` 无保护：注入失败时已创建的 context 留在 driver 里。 | Playwright context 泄漏，长时间运行后创建变慢/失败。 | `context = await browser.new_context(...); await context.add_init_script(...)` | try/except 内关闭 context 后重新抛出。 | **已改** |
| B-17 | `browser_pool.py:163-176`（原） | `_reset_locked` 把 `_context_count` 归零但不维护 `_context_reservations`；`close_context` 用 `max(0, n-1)` 掩盖。 | 计数漂移只在「进程被销毁时仍有在飞 context」的瞬间出现；B-06 修好后 `reset()` 极少被触发。 | `self._context_count = 0` | **未改**：reset 的语义就是「进程没了，存活 context 全部失效」，归零是对的；`_context_reservations` 表示在飞创建，清掉反而会破坏预留语义。已在 B-06 从根上减少 reset 触发。 | 未改（说明） |
| B-18 | `purchase_queue.py:465-487` + `purchase_manager.py:1073-1085`（原） | 取消路径里的 `await finish(...)` / `await _persist(...)` 若再吃一次 `CancelledError`（`stop()` 与 `cancel_key` 同时取消），终态写不进去。 | 进程退出瞬间取消 → 库里长期 `running`（靠回收兜底）。 | `except asyncio.CancelledError: await finish(...); raise` | **未改**：`asyncio.shield()` 会让写库在 `engine.dispose()` 之后继续执行，风险大于收益；已由 B-01（回收）+ B-11（stop 释放）兜底。 | 未改（说明） |
| B-19 | `purchase_job.py:29-31` + `purchase_queue.py:215-228`（原） | `claim` 的 WHERE/ORDER BY 是 `(status, not_before, created_at)`，但只有三个**单列**索引。 | 任务表变大后领取变慢、写锁持有变长，放大 B-03 的竞争。 | 三个字段各自 `index=True`，无复合索引 | **建议(Lead)**：`CREATE INDEX ix_purchase_jobs_claim ON purchase_jobs(status, not_before, created_at)`（DDL 在 `app/db/init_db.py`，不在我的范围）。 | 建议 |

## Low

| 编号 | 文件:行号 | 问题 | 影响 | 修复 | 已改 |
|---|---|---|---|---|---|
| B-20 | `purchase_queue.py:178`（原） | `now = utcnow()` 之后只用了 `deadline`，变量未使用。 | 静态检查噪声 | 删掉未使用变量 | **已改** |
| B-21 | `scheduler.py:48-57`（原）→ `:60-70`（改） | `_task is None` 时提前 `return`，跳过 `lease.release`。 | 「未启动但持有租约」时只能等 TTL | `release` 移到 guard 之前，且 `stop()` 幂等 | **已改** |
| B-22 | `scheduler.py:60-67`（原）→ `:72-83`（改） | 固定 `sleep(interval)`，忽略 tick 耗时。 | 实际周期 = interval + 耗时，开抢前分辨率变差 | 用 `time.monotonic()` 扣掉本轮耗时，最小 1s | **已改** |
| B-23 | `purchase_manager.py:1115-1116`（原）→ `:1168-1171`（改） | `shutdown()` 只 `_jobs.clear()`，`_browser_gates` 里的 loop 强引用滞留。 | 长驻进程/测试轻微泄漏 | 同时清 `_browser_gates` | **已改** |
| B-24 | `purchase_queue.py:441-442`（原）→ `:383-455`（改） | `recover_stale` 无返回值、无计数日志。 | 看不到回收了多少条 | 返回 `recovered` 并在 >0 时 `logger.warning` | **已改** |
| B-25 | `browser_pool.py:74-86` | `delay<=0` 分支仍 `create_task(_shutdown_when_idle(0.0))`。 | 与直接销毁等价，多一次调度 | 保持现状（语义正确，注释已说明） | 未改 |
| B-26 | `purchase_manager.py:120-121` | 同 `card_key` 重复执行时 `_jobs[key]` 被覆盖，日志接口只取最新对象。 | 仅影响可观测性 | 保持现状（API 契约取最新；B-01/B-02 修好后基本不会再并发） | 未改 |
| B-27 | `scheduler.py:283-307`（原） | 名额超限顺延时的 `scheduled_counts` 只在**内存**里累加。 | 多进程双调度时同场次仍可能超发（B-07 修好后风险大幅下降） | 记录为剩余风险，不在本文件引入分布式计数 | 未改 |

## Info

| 编号 | 文件:行号 | 内容 |
|---|---|---|
| B-28 | `browser.py:94-110` | `detect_browser()` 全仓库无引用（`BROWSER_PATHS` 只服务于它），属死代码。 |
| B-29 | `purchase_manager.py:170-195, 269-303` | `_persist`/`_save_csrf_token` 每次单条 SELECT + commit；单任务 5~8 次独立事务。正确性无问题。 |
| B-30 | `purchase_queue.py:29-56` | `scheduled_at` 的 UTC 语义**正确**：本地场次 → 减 `purchase_start_lead_seconds` → naive UTC；`scheduled_at_text` 反向转本地展示。已补回归测试固定该语义。 |
| B-31 | 全文件 | 未发现 `time.sleep` / `requests` / 同步文件 IO / CPU 密集解析混进事件循环；`time` 只用于 `monotonic()`。 |
| B-32 | 全文件 | 日志未泄露 cookie / `storage_state` / csrf 明文（`csrf=%s` 打的是 `bool()`），`log_event` detail 只写 `proxy: bool`。 |
| B-33 | `purchase_queue.py:59-124` | `enqueue` 已用 `active_key` 唯一索引 + `IntegrityError` 回滚重查收敛并发入队（实测重复入队收敛到同一条并刷新场次/地域），无问题。 |

---

## 需 Lead 处理（跨文件 / 需决策）

1. **`purchase_jobs` 增加 `heartbeat_at` 列**（`app/models/purchase_job.py` + `app/db/init_db.py` 增量迁移）。
   目前 `recover_stale` 只能靠 `started_at`，**跨进程**无法区分「慢」与「死」。有列后：worker 每 30s 刷 `heartbeat_at=utcnow()`，回收条件改成 `heartbeat_at < utcnow() - purchase_job_lease_seconds`，可彻底消除 B-01 的跨进程误回收。我只做了进程内保护 + 阈值兜底。
2. **复合索引** `CREATE INDEX ix_purchase_jobs_claim ON purchase_jobs(status, not_before, created_at)`（`init_db.py`，配合 B-19/B-03）。
3. **配置一致性校验**（`app/core/config.py` 的 `model_validator`）：
   `purchase_window_seconds >= purchase_late_start_grace_seconds`、
   `purchase_start_lead_seconds >= purchase_prepare_seconds`、
   `purchase_queue_batch_size <= purchase_max_concurrency`。目前只有默认值恰好成立，无保护（B-14 就是这类错配的实例）。
4. **调度器单独的长 TTL**：`lease_ttl_seconds=45` 对 `_tick` 偏小，建议新增 `scheduler_lease_ttl_seconds`（我已在 scheduler 侧做续约，但 TTL 仍由 45s 决定）。
5. **`purchase_manager._execute` 缺外层超时**：`rapid_purchase_*` / `client.check_login()` 没有 `asyncio.timeout` 包裹，一个卡住的调用会占住 worker 槽位直到回收。建议在 `tencent.py` 内保证每个网络调用有 timeout（`purchase_manager` 侧无法在不改变节流语义的前提下包住内部发射循环）。
6. **`notify.py` 的 `notify_later`（`app/services/notify.py:78-89`）** 已用 `_tasks` 保引用并 `discard`，无 task 泄漏，仅确认。

## 未修但需知晓的高风险点

- **跨进程重复执行**（B-01 的残余）：单进程部署（当前默认）已完全覆盖；一旦按多进程/多容器跑同一 SQLite，必须落地第 1 条心跳列，否则回收即可能重复下单。
- **`cancel_key` 超时分支**（15s 内没停下来）：仍会强制落 `failed`，此时进程可能继续发出请求。属「两害取轻」，已在日志里 WARNING。
- **`_schedule_cards` 每 25 条续约一次**：租约仍可能在某次续约与下次之间过期（45s 窗口），但不会再出现「整个 tick 都不续约」的结构性问题。

---

## 验证记录（本机、临时 SQLite、不联网）

### 1) 语法/导入（要求项）

```
$ cd /e/project/serverhub-audit && .venv/Scripts/python.exe -m compileall -q app
$ echo $?
0
```

### 2) 复现 + 回归脚本：`audit/repro_b_queue.py`（临时库 `data/_audit_test.db`，已被 `.gitignore` 的 `data/*.db` 覆盖）

```
$ PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe audit/repro_b_queue.py
...
总计 34 项，PASS 34，FAIL 0
$ echo $?
0
```

覆盖点：并发 claim 原子性/不重复/token 一致、limit 与顺序、SQL 语句数、单条 UPDATE、`recover_stale` 回收与**保护本进程在跑任务**、`window<grace` 不误判、`start()` 幂等与无孤儿 task、`stop()` 释放未执行任务、过期 token 写回被忽略、`cancel_key` 不覆盖 success / 取消排队任务、`cancel_queued`、`not_before` UTC 语义、入队去重、调度器续约判定、同场并发与执行侧同源。

### 3) 修复前的失败证据（RED，同一脚本/旧代码）

```
[FAIL] B-M9 领取 3 个任务 <= 2 条 SQL（旧实现为 7 条：1 SELECT + 每行 2 条）  -> statements=8 claimed=3
[FAIL] B-C1 recover_stale 支持保护本进程在跑的任务  -> TypeError: unexpected keyword argument 'protect_ids'
[FAIL] B-M5 仍在迟到容忍窗口内的排队任务不被误判「场次已结束」  -> status=failed msg=场次已结束，任务未执行
[FAIL] B-M1 重复 start() 只起一个轮询协程  -> pollers=2
[FAIL] B-M1 stop() 后没有残留轮询协程（无 task 泄漏）  -> orphan=1
```

修复后同为 PASS。另外 `test_cancel_key_keeps_success` 在修复前会把「已成功」的任务写成 `failed`（`status=failed order_no=None msg=客户取消`），修复后保持 `status=success order_no=ORDER-CAN`。

### 4) 改动文件

```
$ git diff --stat -- app/services/purchase_queue.py app/services/scheduler.py \
      app/services/purchase_manager.py app/services/browser_pool.py app/services/browser.py
 app/services/browser.py          |  11 +-
 app/services/browser_pool.py     |  13 +-
 app/services/purchase_manager.py |  77 +++++++--
 app/services/purchase_queue.py   | 358 +++++++++++++++++++++++++++----------
 app/services/scheduler.py        | 296 +++++++++++++++++++--------------
 5 files changed, 526 insertions(+), 229 deletions(-)
```

未改动：`app/models/purchase_job.py`（无必要，索引建议见需 Lead 处理 2）；未触碰 `tencent.py`/`proxy/*`/`api/**`/`core/**`/`db/**`/`time_sync.py`/`notify.py`/`login_*.py`。未 `git commit`。
