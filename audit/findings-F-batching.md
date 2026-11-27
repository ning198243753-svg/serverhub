# F 期：每场只抢排好队的 5 张卡密（分批 + 顺延）— 调度侧 / 管理端 / 混沌验收

第二轮功能：**每个场次只抢排好队的 `batch_size`（默认 5）张卡密，剩余的按入队顺序顺延到后续场次**；
排队批次对前端可见（`purchase_queue.queue_snapshot`）、对管理后台可查（本期新增视图）；抢购链路按混沌脚本做健壮性验收。

- 仓库：`E:\project\serverhub-audit`
- 本轮我的写入范围：`app/services/scheduler.py`、`app/api/v1/endpoints/admin.py`、`app/schemas/admin.py`、
  新增 `audit/repro_chaos.py`、新增本文件。
- **一处最小越界（已告知 lead）**：`app/api/v1/router.py:10` 增加一行
  `api_router.include_router(admin.queue_router)`。原因见 §3.1：需求路径是
  `/api/v1/admin/queue/batches`，而 `admin.py` 里既有 router 的前缀是 `/admin/keys`，
  前缀在 `include_router` 时拼接，无法在 `admin.py` 内部改出来。只加一行，未改动任何既有路由。

---

## 1. 结论摘要

| 需求 | 落地位置 | 状态 |
| --- | --- | --- |
| tick 内「入队前」分批，失败隔离 | `app/services/scheduler.py:339` → `scheduler.py:103` | 已实现 |
| tick 内「入队后」再分批一次（新任务立即可见批次） | `app/services/scheduler.py:479` | 已实现 |
| 同场次名额改为 `session_capacity()`，与执行侧取小 | `app/services/scheduler.py:371-380` | 已实现 |
| 租约续约 / 先入队后代理维护 / start·stop 幂等 | 未改动（`scheduler.py:88`、`scheduler.py:326-333`、`scheduler.py:40-70`） | 保留 |
| `operation_logs` 每天最多清理一次 | `app/services/scheduler.py:129-158`、调用点 `scheduler.py:333`、时间戳 `scheduler.py:38` | 已实现 |
| 卡密列表行新增 4 个批次字段（带默认值） | `app/schemas/admin.py:80-89`、`admin.py:167-176` | 已实现 |
| 只读端点 `GET /api/v1/admin/queue/batches` | `app/api/v1/endpoints/admin.py:672-735`、schema `app/schemas/admin.py:192-227` | 已实现 |
| 混沌/健壮性验收脚本 | `audit/repro_chaos.py`（58 项断言，A–K 段） | 58 PASS / 0 FAIL |

---

## 2. 调度器接入（`app/services/scheduler.py`）

### 2.1 `_assign_batches(stage)` — 分批调用点（`scheduler.py:103`）

```python
try:
    result = await purchase_queue.assign_batches()
except asyncio.CancelledError:
    raise                      # 取消必须透传，否则 stop() 卡住
except Exception:              # noqa: BLE001
    logger.exception("排队分批失败（%s），下个 tick 会重试", stage)
    return
if result.get("updated"):
    logger.info("排队分批（%s）：排队 %s 张，重排 %s 张，占用 %s 个场次（每场 %s 张）", ...)
```

- **单独 try/except 隔离**：分批是幂等且自愈的，失败可以在下个 tick 补偿；而入队是本轮关键路径，
  绝不能因为分批失败被跳过。
- **只在 `updated` 非 0 时打 info**：正常稳态每个 tick 都是 `updated == 0`，
  否则日志会以秒级频率刷屏。运维从这条日志就能确认「每场 5 张」是否真的生效。
- 两个调用点：
  - `scheduler.py:339` `"tick-before-schedule"` — 在 `_schedule_cards` 的最前面（**入队/名额判断之前**）。
    这样被排进已过期场次的任务在名额判断之前就被顺延到未来场次（停机 / 错过 T0 自愈）。
  - `scheduler.py:479` `"after-enqueue"` — 在 `_schedule_cards` 返回 `True` 之前（**入队之后**）。
    新入队任务立刻带上 `batch_session/batch_no/not_before`，前端不必等下一个 tick 才看到批次。

### 2.2 同场次名额（`scheduler.py:374-381`）

```python
max_capacity = max(
    1,
    min(
        purchase_queue.concurrent_capacity(),   # 执行侧硬上限
        purchase_queue.session_capacity(),      # 业务侧：每场 5 张
    ),
)
```

原来是 `max(1, purchase_queue.concurrent_capacity())`（默认 10），所以 6~12 张会全被塞进同一场。
现在两者取小：`purchase_max_concurrency=10` 且 `purchase_batch_size=5` 时，每场只排 5 张，
超出的仍走既有 `purchase_auto_rollover` 分支顺延到下一场（日志/操作日志文案未改，仍是
`本场次 %s 名额已达上限（%d），自动顺延至下一场 %s`，只是 `%d` 从 10 变成 5）。

### 2.3 操作日志保留清理（`scheduler.py:129-159`）

```python
days = int(settings.operation_log_retention_days)
if days <= 0:
    return 0                                   # 0 = 关闭
if self._last_log_purge and now - self._last_log_purge < 86400:
    return 0                                   # 每天最多一次
self._last_log_purge = now                     # 先置时间戳：失败也明天再来
delete(OperationLog).where(OperationLog.created_at < utcnow() - timedelta(days=days))
```

- 调用点在 `_tick` 末尾（`scheduler.py:333`），在入队 + 代理维护之后，秒级 tick 不受影响。
- 失败只 `logger.warning`（`exc_info=True`），不影响抢购。
- **踩到并修掉的真实 bug**：`_last_log_purge` 初值 0.0，而判断写的是
  `now - self._last_log_purge < 86400`；`time.monotonic()` 是**开机以来的秒数**，
  机器开机不足 1 天时该表达式恒为真 → 首次清理会被无故推迟到开机满一天之后。
  混沌脚本 J1 一开始就是红的（`purged=0 rows=['fresh','old']`），已改为
  `if self._last_log_purge and ...`，把 0.0 当作「从未清理过」（`scheduler.py:138-145`）。

### 2.4 未回退的既有修复

- `_renew_lease()` 仍在 `_tick` 中 `_expire_unpaid_orders` / `_refresh_offset` 之后各续约一次（`scheduler.py:316-320`），
  `_schedule_cards` 内每 25 条再续一次（`scheduler.py:383`）。
- 「先入队、后做代理维护」顺序未变：`_maybe_refresh_proxy` / `_maybe_repair_proxy` 仍在入队之后（`scheduler.py:328-330`）。
- `start()`/`stop()` 幂等（`scheduler.py:37-70`）一字未动。

---

## 3. 管理端批次视图

### 3.1 路由落地方式

`admin.py` 里既有 `router` 前缀是 `/admin/keys`，且被 `app/api/v1/router.py` 以
`api_router.include_router(admin.router)` 无参挂载；FastAPI 的前缀在 include 时拼接，
所以 `/admin/queue/batches` 无法在 `admin.py` 内部通过改 path 得到。
`admin.py:53` 新增了**第二个只读 router**：

```python
queue_router = APIRouter(prefix="/admin/queue", tags=["admin"], dependencies=[Depends(require_admin)])
```

并在 `app/api/v1/router.py:10` 加一行 `api_router.include_router(admin.queue_router)`。
既有的 `router` / 全部路由与字段均未改动。

### 3.2 端点 `GET /api/v1/admin/queue/batches`（`admin.py:672`）

数据来源只有一个：`purchase_jobs.status = 'queued'`
（`admin.py:684-693`，按 `batch_session, batch_no, created_at, id` 排序）。
`running`/终态任务不计入批次，否则「本场还剩几个名额」会失真。
没有 `batch_session` 的排队任务单列进 `unassigned`（升级前老任务、名额不足等后续场次的）。

真实响应（本地 TestClient，演示库 12 张排队任务，为便于阅读只保留每批前 2 张、前 2 个场次）：

```json
{
  "batch_size": 5,
  "capacity_per_session": 5,
  "sessions": [
    {
      "session": "2026-11-28 10:00",
      "batches": [
        {
          "batch_no": 1,
          "count": 5,
          "cards": [
            {"key": "KM-9F00-0001", "job_id": 1, "region": "上海", "status": "queued"},
            {"key": "KM-9F01-0001", "job_id": 2, "region": "北京", "status": "queued"}
          ],
          "ready_at": "2026-11-28 09:59:00"
        }
      ]
    },
    {
      "session": "2026-11-28 15:00",
      "batches": [
        {
          "batch_no": 1,
          "count": 5,
          "cards": [
            {"key": "KM-9F05-0001", "job_id": 6, "region": "北京", "status": "queued"},
            {"key": "KM-9F06-0001", "job_id": 7, "region": "上海", "status": "queued"}
          ],
          "ready_at": "2026-11-28 14:59:00"
        }
      ]
    }
  ],
  "unassigned": [
    {"key": "KM-9F10-0001", "job_id": 11, "region": "上海", "status": "queued"},
    {"key": "KM-9F11-0001", "job_id": 12, "region": "北京", "status": "queued"}
  ]
}
```

`ready_at` 复用 `purchase_queue.scheduled_at_text(batch_ready_at(...))`，即「场次时间 − lead」的本地时间
（`09:59:00` = 10:00 场次提前 60s 允许开抢），与队列 `not_before` 同源，不会两套算法。

### 3.3 卡密列表行新增字段（契约只加不改）

`app/schemas/admin.py:80-89`：

```python
batch_no: int | None = Field(default=None, ...)
batch_session: str | None = Field(default=None, ...)
heartbeat_at: str | None = Field(default=None, ...)      # 本地时间 ISO（to_local_iso）
queue_position: int | None = Field(default=None, ...)    # 1 起
```

- 全部带默认值，`AdminKeyItem` 也被 `create`/`update`/`mark_paid` 复用 → 那些响应自动多 4 个 `null` 字段，旧前端忽略即可。
- 列表接口 `list_keys` 先 `model_validate(card)`，再用 `_queue_meta()` 的结果 `model_copy(update=...)`
  覆盖这 4 个字段（`admin.py:167-176`）；`_queue_meta`（`admin.py:81`）只用 **2 条查询**，
  没有逐行 N+1。
- `queue_position` 与 `purchase_queue.queue_snapshot()` 的 `queue_position` 同源：
  「整个 queued 队列按 `created_at, id` 排序后的 1 起位次」。

---

## 4. 混沌/健壮性验收脚本 `audit/repro_chaos.py`

临时库 `data/_audit_chaos.db`（含 `-wal/-shm`，脚本结束即删），不联网、不占端口、不真抢购；
`purchase_manager` 一律不触达，只做「领取-回收」层面的断言。

| 段 | 行号 | 覆盖 | 断言要点 |
| --- | --- | --- | --- |
| A 分批正确性 | `repro_chaos.py:159` | 12 条排队任务 | 5/5/2 落在连续 3 个场次；`updated==12`；`not_before` 逐场递增；无 `not_before IS NULL`；`session_time==batch_session`；`batch_no` 从 1 起 |
| B 幂等 | `repro_chaos.py:210` | 连跑 3 次 | 第 2、3 次 `updated==0`；每行 `(batch_session,batch_no,not_before)` 完全不变；换一个 `now` 再跑仍为 0 |
| C 并发安全 | `repro_chaos.py:244` | `asyncio.gather` 两个 `assign_batches` | 不抛异常；任何场次不超 `batch_size`；每卡密只有一条任务；落点仍是「顺序填批次」单调 |
| D 错过场次自愈 | `repro_chaos.py:286` | 改成过去场次 + `queued` | `recover_stale()` **不判 failed**；`assign_batches()` 顺延到未来场次；顺延后 `not_before` 在未来；全库无 failed |
| E 容量溢出 | `repro_chaos.py:332` | 500 条 + 名额压缩到 2 场 | 500 张无 NULL 且都在未来；有批次者 `not_before == batch_ready_at()`；名额不足者保持 queued、`not_before > now+1h`、message 含「等待后续场次」；恰好分配 10 张 |
| F 双调度器 | `repro_chaos.py:438` | 两个协程同时 `_tick()` | 不抛异常；同卡密不出现两条 `active_key`；3 张卡各入队一次；**入队后立刻带批次**（验证 tick 内第二次 assign）；场次落在真实可抢列表内 |
| G 同场次名额 | `repro_chaos.py:482` | 7 张同场卡密跑一次 `_tick()` | 只入队 `session_capacity()`=5 张；剩余 2 张仍在「待完成」且未入队；分批后每场不超 5 张 |
| H 领取-回收 | `repro_chaos.py:523` | 两 worker 并发 `claim` + `release` | 不重复领取；领取即写 `heartbeat_at`；`release` 清租约回 queued；回收后可再领 |
| I 跨进程保护 | `repro_chaos.py:577` | `recover_stale(protect_ids=...)` | 带 protect 时不回收本进程任务；不带 protect 时同一行被回收 |
| J 日志保留 | `repro_chaos.py:615` | `_purge_operation_logs()` | 超期日志被删、保留期内不动；同一天第二次直接跳过（`purged==0`） |
| K 管理端 | `repro_chaos.py:654` | 真实 ASGI TestClient | 无 token 401；`batch_size=5`；`capacity_per_session=5`；第一场第一批 5 张且按 `created_at`；`ready_at`/`region`/`status`/`job_id` 齐；第二场单独成组；`unassigned` 命中；列表新增 4 字段；`heartbeat_at` 是 `+08:00` ISO；无批次卡密字段为 None；既有列表接口未回归 |

红→绿证据（TDD）：
- 实现前跑一次：`总计 46 项，PASS 39，FAIL 7`，失败项正是未实现的部分——
  `F4/F5`（tick 内没有第二次分批）、`G1/G2`（每场仍按 10 张排）、
  `J`（`AttributeError: 'PurchaseScheduler' object has no attribute '_purge_operation_logs'`）、
  `K1/K`（`/admin/queue/batches` 还没注册，被 SPA 兜底成 200 + HTML）。
- 实现后：`总计 58 项，PASS 58，FAIL 0`（断言数量从 46 → 58，因为 K 段整段不再中途抛异常）。

---

## 5. 验证命令与真实输出

```bash
cd /e/project/serverhub-audit
PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe -m compileall -q app && echo COMPILE_OK
PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_chaos.py
PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/smoke_api.py
```

1) 编译

```
COMPILE_OK
```

2) 混沌/健壮性（结尾）

```
--- K. 管理端批次视图 ---
[PASS] K1 无 token 访问批次总览 401
[PASS] K2 GET /api/v1/admin/queue/batches 200 且 batch_size=5
[PASS] K3 capacity_per_session == batch_size × batches_per_session
[PASS] K4 第一场第一批判与卡密数量正确（5 张，按 created_at）
[PASS] K5 批次带 ready_at（本地时间）与 region/status
[PASS] K6 第二场（session_b）单独成组
[PASS] K7 无批次信息的排队任务单列在 unassigned
[PASS] K8 卡密列表新增字段存在（batch_no/batch_session/heartbeat_at/queue_position）
[PASS] K9 排队中的卡密带批次号与本批位次
[PASS] K10 heartbeat_at 是本地时间 ISO 字符串
[PASS] K11 无批次卡密的批次字段为 None（旧前端忽略即可）
[PASS] K12 既有卡密列表接口未回归（200 且分页字段齐）

==================================================================
总计 58 项，PASS 58，FAIL 0
```

3) 既有接口回归 `audit/smoke_api.py`（14 项，未回归）

```
[PASS] 1.1 /health 200 且 status=ok — {'status': 'ok', 'app': 'server-purchase', 'env': 'dev'}
[PASS] 2.1 非法格式 400 — 400
[PASS] 2.2 不存在 404 — 404
[PASS] 2.3 演示卡密查询 200 且二维码是 data URL — 200
[PASS] 2.4 响应字段契约未变 — 缺失=[]
[PASS] 3.1 无 token 访问管理接口 401 — 401
[PASS] 3.2 错误 token 401 — 401
[PASS] 3.3 正确 token 200 — 200
[PASS] 4.1 状态轮询被限速（前 2 次放行，之后 429） — codes=[404, 404, 429, 429, 429, 429]
[PASS] 5.1 根路径返回 SPA HTML — 200
[PASS] 5.2 路径穿越不返回系统文件 — 200
[PASS] 6.1 错误文案里的代理凭据被脱敏 — '连接被重置 <代理出口> 里'
[PASS] 6.2 超长文案被截断 — 200
[PASS] 7.1 非 dev 环境空 ADMIN_TOKEN → 管理接口 503（fail-closed）
总计 14 项，PASS 14，FAIL 0
```

---

## 6. 遗留风险（诚实清单）

1. **日志清理只在调度 tick 里跑**：`scheduler_enabled=false` 的部署（纯 worker / 纯登录检测进程）
   不会清理 `operation_logs`，该表仍会增长。要彻底覆盖需要挂到独立定时任务或用 cron。
2. **`assign_batches` 是 O(queued) 的两次全表扫描 / tick**：幂等路径不写库（只比较），
   500 行实测在毫秒级；但排队到上万条时每个 tick 都会全扫一次，届时应改成按 `batch_session IS NULL` 或增量游标。
3. **`_queue_meta` 每次卡密列表请求全量扫 queued 行**算位次（队列大时 O(queued)）。
   目前队列规模是几十，可接受；若前端高频轮询需要加缓存或用窗口函数。
4. **批次总览只统计 `queued`**（按需求）：`running` 的任务不出现在 `/admin/queue/batches` 里，
   运维要看「正在跑的是哪几张」仍需看卡密列表的 `heartbeat_at`。
5. **时间格式两种并存**：`heartbeat_at` 是带偏移的 ISO（`+08:00`），`batch_session`/`ready_at`
   是本地 naive 字符串（`YYYY-MM-DD HH:MM[:SS]`）。前端拼接时不要混用。
6. **前端未重建**：`front_dist` 是既有产物，管理后台 UI 还没有消费
   `/admin/queue/batches` 与新增 4 字段（后端已就绪，接口契约见 §3.2/§3.3）。
7. **多进程只做了静态保证 + 单进程双协程实测**：跨进程双调度器依赖既有 `worker_leases` 租约 +
   `uq_purchase_jobs_active_key` 唯一索引（上一轮修复），本轮脚本按纪律不起端口、不跑第二个进程，
   没有做真实双进程压测；`F` 段验证的是同一进程内两个并发 `_tick()`。
8. **`init_db` 的一次性迁移会按 `card_key` 去重活动任务**（`app/db/init_db.py:239-267`）：
   造数据时一张卡密只能有一条 `queued/running`，否则旧的会被判 failed。K 段第一版夹具踩了这个坑，
   已改成「running 任务用独立卡密」。
