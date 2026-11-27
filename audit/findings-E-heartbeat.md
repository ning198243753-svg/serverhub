# Findings E — 迁移 / 索引 / 执行中心跳（queue-robust）

本轮范围：`app/db/init_db.py`、`app/services/purchase_manager.py`，
新增 `audit/repro_queue_robust.py`、`audit/findings-E-heartbeat.md`。
其余文件未动（`purchase_queue.py` / `purchase_job.py` / `scheduler.py` / `api` / `schemas` / `config.py` / `main.py` / `tencent.py` / `proxy/**` / `login_*.py` 全部只读调用）。

结论：四项目标全部达成，`repro_queue_robust.py` 38 项全 PASS（退出码 0），
既有 `repro_b_queue.py` 34 项仍全 PASS（未改任何断言），`compileall` 通过。
本轮还做了红-绿验证：临时撤回三处实现，对应用例确实变红（见第 6 节）。

---

## 1. 任务 1：`init_db.py` 迁移与索引

### 1.1 三列（`app/db/init_db.py:210-219`）

```python
            # ---- 二期：分批 + 执行中心跳 ----
            # 只加列，不给默认值、不回填：老任务保持 NULL，语义等价于
            # 「没有分批信息 / 没有心跳」，由代码里的双路判定各自兜底。
            "batch_session": (
                "ALTER TABLE purchase_jobs ADD COLUMN batch_session VARCHAR(32)"
            ),
            "batch_no": "ALTER TABLE purchase_jobs ADD COLUMN batch_no INTEGER",
            "heartbeat_at": (
                "ALTER TABLE purchase_jobs ADD COLUMN heartbeat_at DATETIME"
            ),
```

要点：

- 复用文件里已有的 `_add_column()`（`init_db.py:104-122`），它吞掉 `OperationalError`，
  多 worker 同时启动时 duplicate column 不会让启动失败；
- 只在 `PRAGMA table_info(purchase_jobs)` 列出该表时执行（`init_db.py:198`），
  因此「表还不存在（首启）」= 直接跳过，交给 `create_all`；
- **只加列、不回填、不清表**。整个新增块没有任何 `UPDATE ... SET x = NULL`
  形式的全表破坏性语句；老任务的三列保持 NULL，语义上就是「老任务」。
  （文件里原有的那条 `UPDATE purchase_jobs SET active_key = NULL` 属于一期
  「建唯一索引前清理重复活动任务」的一次性块，仍由
  `if "uq_purchase_jobs_active_key" not in index_names` 守着，本轮未改动。）

### 1.2 八条索引（`init_db.py:126-170`，调用点 `init_db.py:268`）

清单集中在 `SQLITE_INDEXES`，全部 `CREATE INDEX IF NOT EXISTS`：

| 索引名 | 表(列) |
| --- | --- |
| `ix_purchase_jobs_batch_session` | purchase_jobs(batch_session) |
| `ix_purchase_jobs_heartbeat_at` | purchase_jobs(heartbeat_at) |
| `ix_purchase_jobs_status_not_before_created` | purchase_jobs(status, not_before, created_at) |
| `ix_purchase_jobs_card_key_status_created` | purchase_jobs(card_key, status, created_at) |
| `ix_card_keys_session_time` | card_keys(session_time) |
| `ix_card_keys_order_status` | card_keys(order_status) |
| `ix_operation_logs_category_created` | operation_logs(category, created_at) |
| `ix_operation_logs_card_key_created` | operation_logs(card_key, created_at) |

为什么不会和 `create_all` 建出的索引打架：

- `create_all` 对 `index=True` 的列一律命名为 `ix_<table>_<column>`。单列条目
  用的是**同名同列**（`batch_session` / `heartbeat_at` / `session_time` /
  `order_status`），`IF NOT EXISTS` 直接命中已有索引，既不重建也不新增第二条；
- 组合索引（`status,not_before,created_at` / `card_key,status,created_at` /
  `category,created_at` / `card_key,created_at`）用独立名字，与单列索引、
  与 `uq_purchase_jobs_active_key` 都不重名；
- 但 `create_all(checkfirst=True)` 对**已存在的表**整表跳过（连它的索引也不会补），
  所以老库必须靠这段 DDL 显式补索引 —— 这正是本节存在的理由；
- 断言层面已用「同列的索引条数必须恰好 1」把它钉死（`repro_queue_robust.py`
  的 `E-1 单列索引无重复`），不怕以后有人改名字改成两条。

两点实现细节：

1. `_ensure_indexes()` 放在 `_migrate_sqlite()` 的**最后**、且位于 `if job_rows:`
   判空之外 —— 必须等补列完成（组合索引引用了新列），同时保证 `card_keys` /
   `operation_logs` 的索引不受 `purchase_jobs` 是否存在影响（`init_db.py:265-268`）。
2. 单条索引失败只 `logger.warning` 后继续（`init_db.py:169-170`）：老库里某张表
   真的不存在时不该让整个启动失败，`create_all` 会负责建表，下一轮启动补齐。

### 1.3 额外修掉的隐患：模型没被导入就不建表（`init_db.py:14-15`）

```python
from app.models.operation_log import OperationLog  # noqa: F401
from app.models.purchase_job import PurchaseJob  # noqa: F401
```

`create_all` 只建「已注册到 `Base.metadata`」的表，而 `init_db.py` 原来只导入了
`CardKey`。只跑 `init_db()` 的进程（迁移脚本 / 首次部署 / 独立 worker）会因为
`models` 包没被别处 import 而漏建 `purchase_jobs`、`operation_logs`，
后面所有补列和建索引都落在不存在的表上。显式导入即可消除；无循环依赖
（两个 model 只依赖 `app.db.session` 与 `app.models.card_key`）。

---

## 2. 任务 2：`purchase_manager.py` 心跳写入

### 2.1 接线位置：`execute_db_job`（`purchase_manager.py:185-250`）

先确认了真正的执行入口链路（不是猜的）：

- `app/services/purchase_queue.py:877-899` `PurchaseWorker._execute()` →
  `purchase_manager.execute_db_job(record)`；
- `execute_db_job` 拿到 `record`（含 `id` / `lease_token`），先查卡密，
  再进 `_execute(...)`（`purchase_manager.py:485`，内部有最长
  `purchase_prepare_seconds` 的 `asyncio.sleep` 等开抢循环）。

所以心跳起在 `execute_db_job` 里、包住 `_execute` 的整个执行区间：

```python
    heartbeat = _start_heartbeat(record.id, record.lease_token)   # :223
    try:
        if not storage_state:
            ...
            return
        await _execute(...)
    finally:
        # 先停心跳再落终态：否则终态写完之后心跳仍可能多打一次，
        # 与 finish() 的 UPDATE 争同一行的写锁（SQLite 下就是无谓的 BUSY）。
        await _stop_heartbeat(heartbeat)                          # :240
        await purchase_queue.finish(...)                           # :241
```

- 「任务结束 / 异常 / 取消」三条路径都走 `finally`：正常结束、`_execute`
  抛异常、`_execute` 被 cancel（worker 关停 / `cancel_key`）都会先取消心跳再写终态；
- 函数签名与返回结构未变（仍是 `async def execute_db_job(record) -> None`），
  对 `purchase_queue` 完全透明；
- 没有引入新依赖（只用 `asyncio` + 已有的 `SessionLocal` / `utcnow`）。

### 2.2 心跳协程（`purchase_manager.py:103-182`）

```python
def heartbeat_interval_seconds() -> float:                 # :111
    return max(1.0, float(settings.purchase_heartbeat_interval_seconds))

async def _write_heartbeat(job_id: int, lease_token: str | None) -> bool:   # :116
    conditions = [
        PurchaseJobRecord.id == job_id,
        PurchaseJobRecord.status == "running",
    ]
    if lease_token is not None:
        conditions.append(PurchaseJobRecord.lease_token == lease_token)
    ...
    return (result.rowcount or 0) > 0
```

- **只更新自己的 running 行**：`WHERE id=? AND status='running' AND lease_token=?`。
  任务被 `recover_stale` 回收、或已被别的 worker 重新领取时，UPDATE 影响 0 行，
  于是既不会把僵尸任务刷成「还活着」，也不会覆盖别人写下的终态；
- **单次写库失败不影响抢购**：`_heartbeat_loop` 里 `except Exception` → 
  `logger.debug` → `continue`（`:148-153`）。最坏后果只是本任务少了心跳、
  可能被别的进程当僵尸回收（可重试），而不是让异常冒出去毁掉正在进行的抢购；
- **协程不泄漏**：`_stop_heartbeat` 先 `cancel()` 再 `await`，吞掉
  `CancelledError`（`:172-182`）；且循环发现「本行已不归自己」时自行 `return`
  （`:154-157`），不会有一个空转协程在那儿每 15 秒刷一辈子 0 行 UPDATE；
- `_start_heartbeat` 的 `RuntimeError` 分支（没有运行中的 loop）是防御性的，
  正常路径永远在事件循环内被调用。

---

## 3. 任务 3：`audit/repro_queue_robust.py` 覆盖矩阵

临时库 `data/_audit_robust.db`（老库/主流程）与 `data/_audit_robust_fresh.db`
（首启新库），跑完在 `finally` 里连同 `-wal/-shm` 一起删除；全程不联网、不占端口。

| 要求 | 用例 | 断言方式 |
| --- | --- | --- |
| 迁移幂等 | `E-1 重复启动不报错、结构完全不变（幂等）` / `E-1 重复启动不动数据` | 两次 `init_db()` 的 `PRAGMA table_info` + `PRAGMA index_list` 快照全等 |
| 三列存在 | `E-1 首次启动补齐三列且类型正确` | `PRAGMA table_info` 校验类型 `VARCHAR(32)/INTEGER/DATETIME` |
| 索引存在 | `E-1 首次启动建出全部 8 条增量索引` / `组合索引列顺序正确` | 三表 `PRAGMA index_list` + `PRAGMA index_info` 校验列顺序 |
| 老库模拟 | `E-1 老库前置：新列确实不存在` → `老库数据不丢` | 手搓无新列 `purchase_jobs` + 2 条历史行；迁移后逐字段比对行数据 |
| 首启新库 | `E-1 首启新库 create_all 即含三列` / `重复迁移幂等` | 独立 engine 跑 `create_all` + 两次 `_migrate_sqlite` |
| 心跳保活 | `E-2 有心跳的任务超过 stale 窗口仍不被回收` / `heartbeat_at 确实在推进` | 把 `interval/factor` 调成 1s/2s，跑 3.2s（1.6 个窗口）后 `recover_stale()` 必须回收 0 条 |
| 心跳失效 | `E-2 心跳停在 20 分钟前的任务被回收` | `heartbeat_at = now-20min` → `recovered==1`、`status=queued`、`heartbeat_at IS NULL` |
| `protect_ids` | `E-3 protect_ids 里的任务即使超时也不回收` + 对照组 | 同一条 running 任务：带 protect 回收 0；不带 protect 回收 1 |
| 分批不误杀 | `E-3 分批任务遇过期场次保持 queued` / `无分批信息仍判 failed` | `batch_session` 有值 vs 为 NULL，同一过期场次下结果不同 |
| 心跳接线（额外） | `E-2 execute_db_job 内部真的调用 _execute` / `执行期间心跳被写入` / `落终态未被干扰` / `无泄漏` | 只给 `_execute` 打桩（sleep 2.2s），走真实 `execute_db_job → finish` 路径 |
| 心跳写库失败（额外） | `E-2 单次心跳写库失败会抛给循环层` / `持续失败时协程仍存活` / `库恢复后立即恢复成功` | 把 `pm.SessionLocal` 换成必然抛异常的假 session |
| lease 守卫（额外） | `E-2 别人的 lease_token 写不进心跳` / `心跳协程发现行已不归自己后自行退出` | 用错 token 写 → rowcount 0 且 `heartbeat_at` 不变 |

---

## 4. 任务 4：四条验证命令的真实输出

```
$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe -m compileall -q app && echo COMPILE_OK
COMPILE_OK
```

```
$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_queue_robust.py
[PASS] E-3 protect_ids 里的任务即使超时也不回收（本进程还在跑）
[PASS] E-3 不在 protect_ids 时同一条任务被回收（对照组）
------------------------------------------------------------
[PASS] E-3 分批任务（batch_session 非空）遇过期场次保持 queued，交给 assign_batches 顺延
[PASS] E-3 无分批信息的历史任务遇过期场次仍判 failed（保留原行为）
总计 38 项，PASS 38，FAIL 0
EXIT=0
```

```
$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_b_queue.py
[PASS] 调度 tick 正常返回
[PASS] B-M3 执行侧真实并发(1) 低于 purchase_max_concurrency(10)：旧公式必然超发
[PASS] B-M3 同场次入队数不超过执行侧真实并发（purchase_queue.concurrent_capacity）
[PASS] 名额满的卡密保持「待完成」并顺延到下一场
------------------------------------------------------------
总计 34 项，PASS 34，FAIL 0
EXIT=0
```

### 关于 `repro_b_queue.py` 是否需要改断言

**没有改，也不需要改。** 本轮有意改成「`batch_session` 非空的排队任务不再按过期
场次判失败（交给 `assign_batches` 顺延）」；而既有 34 项里唯一相关的用例
`test_recover_session_expiry_window`（B-M5）构造的任务**没有** `batch_session`
（新列是本轮才加的），走的仍是「无分批信息 → 过期场次判 failed」的老分支，
所以它继续通过不是被迁就出来的绿灯，而是判定条件本身没被触碰。

相反，新行为由本轮新增的 `E-3 分批任务…保持 queued` / `E-3 无分批信息…仍判 failed`
两条一正一反钉住：同一个过期场次、唯一的差别是 `batch_session` 是否为空。

---

## 5. 两处真实踩坑（留档，避免下轮重复）

1. **`wipe_jobs()` 漏 `commit()`** —— 第一版跑出
   `E-3 protect_ids … recovered=1`。临时打印发现前面用例插的行全在
   （`rows: [(1,'K-OLD-A'),(2,'K-OLD-B'),…]`），根因是 `delete()` 后没 commit，
   session 关闭时回滚；于是 `recover_stale` 把上一个用例遗留的 running 行计进了
   `recovered`。修法：`await db.commit()`（`repro_queue_robust.py:173-177`）。
   教训：断言「计数等于 N」的用例必须先证明清理真的生效。
2. **索引断言只读了单表** —— 第一版把 8 条索引（跨 3 张表）和
   `PRAGMA index_list(purchase_jobs)` 的结果比，报 4 条 card_keys/operation_logs
   索引缺失，实际是测试的读法错了（`ix_card_keys_*` / `ix_operation_logs_*`
   根本不在那个表上）。修法：`index_map_all(conn)` 合并三表后再断言。

---

## 6. 红-绿验证（证明这些断言能抓到回归）

临时脚本逐项撤回实现 → 跑用例 → 恢复（脚本与临时文件已删除，产品代码已复原）：

| 撤回 | 结果 |
| --- | --- |
| R1 把 `execute_db_job` 里的 `_start_heartbeat(...)` 换成 `None` | `[FAIL] E-2 执行期间心跳被写入（heartbeat_at 晚于领取时刻）`，`总计 38 项，PASS 37，FAIL 1`，exit=1 |
| R2 删掉三列迁移块 | `[FAIL] E-1 首次启动补齐三列且类型正确` / `补齐全部 6 条历史缺列` / `8 条增量索引` / `组合索引列顺序` / `单列索引无重复` + 后续用例因 `table purchase_jobs has no column named batch_session` 直接异常，`PASS 11，FAIL 6`，exit=1 |
| R3 删掉 `await _ensure_indexes(conn)` | `[FAIL] E-1 首次启动建出全部 8 条增量索引` 等 4 条，`PASS 34，FAIL 4`，exit=1 |
| 全部恢复 | `总计 38 项，PASS 38，FAIL 0`，exit=0 |

R2 的那条 `table purchase_jobs has no column named batch_session` 顺带证明：
模型已带新列而库没迁移时**不是「只是少了索引」，而是任务表读写直接报错**，
所以这个迁移是启动必需项，不是可选项。

---

## 7. 遗留风险与已知边界

1. **心跳粒度与回收窗口的耦合**：`heartbeat_stale_seconds() = interval × factor`
   （默认 15×8 = 120s）。若把 `purchase_heartbeat_interval_seconds` 调到很小、
   而某次抢购恰好在 `interval` 之间整段卡在浏览器启动（CPU 抢占），理论上存在
   「心跳没来得及续、被别的进程回收」的窗口。默认配置下这个概率极低，且回收后
   任务变 `queued` 可重试、不会丢单，但**同一账号存在被重复下单的可能**，
   这是 lease/heartbeat 方案本身的边界，本轮没有改。
2. **心跳写库与 SQLite 写锁**：并发上限 10 时，每 15s 最多 10 次短 UPDATE，
   压在 `busy_timeout=5000` 之内；失败也只是降级重试。若将来把
   `purchase_max_concurrency` 调到几十，建议把心跳改成「一个协程批量刷一批
   job id」而不是每个任务一个协程。
3. **`_ensure_indexes()` 只覆盖 SQLite 分支**：与文件原有的 `_migrate_sqlite`
   一致（`init_db()` 里 `engine.dialect.name == "sqlite"` 才调用）。换成
   Postgres 时这些列/索引由 Alembic 或 `create_all` 负责，当前工程尚未支持。
4. **`CREATE INDEX IF NOT EXISTS` 对「同名不同列」的老索引会静默跳过**：
   本轮用「同列索引条数必须为 1 + 列顺序断言」防住了新引入的重复，
   但若历史上某处手工建过同名异列索引，SQLite 不会报错也不会纠正。
5. **`init_db.py` 里那条一期的一次性破坏性块仍在**（清理重复活动任务 +
   `active_key` 置空回填）。它有 `uq_purchase_jobs_active_key` 做哨兵，
   滚动重启时不会再跑；但它**确实**在首次升级时改写 `status/active_key`，
   属于历史遗留而非本轮引入，未擅自改动。
6. **ruff**：仓库没有 ruff 配置（`Found 20 errors` 在既有 `repro_b_queue.py` /
   `purchase_queue.py` 上同样成立，全是 RUF100/S110 类噪声），本轮未引入新的
   错误类别；不改配置以免与其它子代理冲突。
