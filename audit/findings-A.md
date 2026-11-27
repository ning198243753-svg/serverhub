# findings-A.md — API 层 / 核心设施审计（鉴权、限流、会话、密钥、运行时配置）

- 审计者：`api-core-audit`（子代理 A）
- 仓库：`E:\project\serverhub-audit`（HEAD `8471e54`）
- 负责范围（只改这些）：`app/api/deps.py`、`app/api/v1/router.py`、`app/api/v1/endpoints/{health,logs,items,admin}.py`、`app/core/{ratelimit,logging_conf,timeutil}.py`、`app/db/{session,init_db}.py`、`app/schemas/{common,health,item,admin}.py`、`app/services/{secretbox,audit,card_store,lease,runtime_config,activity,qr}.py`
- 实际改动文件：`app/api/deps.py`、`app/core/ratelimit.py`、`app/services/{audit,secretbox,runtime_config,activity}.py`、`app/db/{session,init_db}.py`（其余为只读审计，未改）
- 环境：`.venv` Python 3.12.10 / FastAPI 0.162.0 / SQLAlchemy 2.0.55 / aiosqlite 0.22.1 / SQLite 3.49.1（WAL + `busy_timeout=5000`）
- 方法：范围内文件全部整文件读完（非抽样）；每条结论都给行号 + 代码证据；关键结论用 `audit/repro_a_core.py` 在临时 SQLite 上做 **RED（旧实现失败）→ GREEN（新实现通过）** 双向验证，不联网、不写仓库 `data/`
- 行号约定：`原` = HEAD `8471e54` 行号；`改` = 本次修复后行号
- 状态图例：**已改** / **未改** / **建议(Lead)**

## 统计

| 严重度 | 数量 | 其中已改 | 未改 |
|---|---|---|---|
| Critical | 2 | 2 | 0 |
| High | 4 | 4 | 0 |
| Medium | 14 | 5 | 9 |
| Low | 7 | 1 | 6 |
| Info | 5 | 0 | 5 |

---

## Critical

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据代码片段 | 修复方式 | 已改 |
|---|---|---|---|---|---|---|
| A-01 | `app/api/deps.py:18-20`（原 `:18-20`）→ `:37-55`（改） | `ADMIN_TOKEN` 为空时 `require_admin` **直接 `return`**：在非 dev 环境等于把全部 `/admin/*` 接口（卡密增删改、导出、登录态检测、代理池、活动切换）完全裸奔。仓库自带 `.env.example` 把 `ADMIN_TOKEN` 写成占位值，漏配是现实风险。Lead 实测 `APP_ENV=production` + 空 `ADMIN_TOKEN` → `GET /api/v1/admin/keys` 返回 **200**。 | 任何能访问 8080/隧道的请求者：读全量卡密、导出未使用卡密、删卡密、切活动、触发登录态检测与代理刷新。 | `expected = (settings.admin_token or "").strip()`<br>`if not expected:`<br>`    return` | 按环境分流（fail-closed）：空口令 + `settings.is_dev` → 放行 + 一次性 `warning`；空口令 + 非 dev → `HTTPException(503, "服务未配置管理员口令，管理接口已禁用")` + 一次性 `logger.error`。**未改任何路径/字段**。 | **已改** |
| A-02 | `app/api/deps.py:31-44`（原）+ `app/core/ratelimit.py:18-19`（原） | 限流键完全由请求头决定：`client_ip()` 无条件信任 `CF-Connecting-IP` 与 `X-Forwarded-For`；同时 `allow()` 在表满时 `_buckets.clear()`。两者叠加 → **一次请求即可把自己/任何人的限流计数清零**，公开接口（`/keys/query`、`/keys/{key}/login/start`、`/purchase/start`）限速形同虚设。 | ①攻击者每次请求换一个伪造 `X-Forwarded-For` → 每次都是新桶，永不触发限速（同时把任意超长串塞进 `dict` 当键）；②正常用户的桶被灌满 10000 个假键后整表清空，计数归零、限速重新计时；③管理口令爆破同理，`admin_auth_fail` 也在同一张表里。 | 原：`cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()` / `if cf_ip: return cf_ip`；原 ratelimit：`if len(_buckets) > MAX_KEYS: _buckets.clear()` | ①`client_ip` 只在**对端是回环**时才信任 `CF-Connecting-IP`/`XFF`（README 的部署形态就是 `uvicorn --host 127.0.0.1` + 同机 cloudflared），其余一律用 socket 对端地址；②头值必须能被 `ipaddress.ip_address()` 解析，否则丢弃；③限流键截断到 96 字符；④容量改为 **按 scope 独立配额 + 失败关闭**：先回收过期桶，仍满就拒绝该 scope 的新键，**绝不 clear / 淘汰存活桶**。 | **已改** |

## High

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据代码片段 | 修复方式 | 已改 |
|---|---|---|---|---|---|---|
| A-03 | `app/services/audit.py:31-34`（原）→ `:44-58`（改） | `log_event()` 里 `json.dumps(detail)` 写在 `try` **外面**。调用方（`login_checker._audit_check:158-163`）把 `login_state_expires_at` 这类 `datetime` 直接放进 `detail` → `TypeError` 冒泡出审计函数。 | 只要卡密的登录态 Cookie 带真实过期时间（`expires>0`），管理后台「立即检测登录态」`POST /admin/keys/{id}/login/check` 与批量检测会在**审计这一步**抛 500；业务结果已写库但接口报错。RED 已复现：`TypeError: Object of type datetime is not JSON serializable`。 | `if isinstance(detail, dict):`<br>`    detail_text: str \| None = json.dumps(detail, ensure_ascii=False)`<br>`try:`（序列化在 try 之前） | 序列化挪进 `try` 并加 `default=str`；失败时降级为 `str(detail)[:4000]`，任何情况下都不再让日志把业务请求带崩；`level` 归一化到 `{debug,info,warning,error}`。 | **已改** |
| A-04 | `app/db/init_db.py:143-164`（原）→ `:165-199`（改） | `_migrate_sqlite()` **每次启动**都执行三条破坏性语句：`UPDATE purchase_jobs SET active_key = NULL`（全表）、把重复的 `queued/running` 批量改 `failed` 并覆盖 `message/last_error`、再回填 `active_key`。没有任何版本号/幂等判断。 | ①滚动重启（多 worker 错峰启动）时启动的进程在「已置空 → 回填」窗口里与另一进程的 `enqueue` 抢写 → `UPDATE ... SET active_key = card_key` 撞 `UNIQUE constraint failed`，**启动直接失败**（RED 已复现）；②每次启动对 `purchase_jobs` 做两次全表写，WAL churn；③正在 `running` 的任务被置空 → 唯一约束在窗口期失效，可产生同卡密重复任务；④老库首次迁移后被改 `failed` 的历史任务是**不可逆**的。 | `await conn.exec_driver_sql("UPDATE purchase_jobs SET active_key = NULL")`<br>`await conn.exec_driver_sql("UPDATE purchase_jobs SET status = 'failed', ... WHERE status IN ('queued','running') AND id NOT IN (...)")`<br>`await conn.exec_driver_sql("CREATE UNIQUE INDEX IF NOT EXISTS uq_purchase_jobs_active_key ...")` | 用 `PRAGMA index_list(purchase_jobs)` 判断 `uq_purchase_jobs_active_key` 是否已存在：**存在就整段跳过**，只有首次迁移才跑破坏性语句；置空语句加 `WHERE active_key IS NOT NULL` 减少写放大；`ALTER TABLE` 统一走 `_add_column()`，容忍多 worker 并发 `duplicate column`（原 `:103-123` 的 TOCTOU）。 | **已改** |
| A-05 | `app/services/secretbox.py:24-37`/`49-60`（原）→ `:33-62`（改） | `LOGIN_STATE_KEY` 只支持**单** Fernet key，没有 MultiFernet；`_get_fernet()` 的全局状态无锁；key 非法时仅 `logger.error` 后**静默降级成明文**写入（`encrypt_text` 返回原值）。 | ①换 key（轮换/泄露应急）后所有历史 `login_state` 解不开 → `decrypt_text` 返回 `None`，卡密看着「登录态丢失」，客户需全部重新扫码（RED 已复现 `InvalidToken`）；②配错 key 时 Cookie 明文落库且接口无任何反馈，只有一条 error 日志；③明文若恰好以 `enc:v1:` 开头会被误判为密文。 | `_fernet = Fernet(key.encode())`<br>`return PREFIX + fernet.encrypt(...)`<br>`except InvalidToken: logger.error(...); return None` | key 支持逗号分隔：**第一个加密、其余解密**（`MultiFernet`），单 key 行为完全不变；初始化加 `threading.Lock` + 双检；非法 key 逐个跳过并累计报错；轮换步骤写进模块 docstring。仍未做（见 A-05 备注）：明文降级只在启动日志告警，建议 Lead 决定生产是否强制（`LOGIN_STATE_KEY` 为空 + 非 dev → 拒启动）。 | **已改**（轮换/加锁）；强制加密 = 建议(Lead) |
| A-06 | `app/services/runtime_config.py:43-60`（原）+ `app/services/activity.py:109-123`（原）→ `runtime_config.py:56-79` / `activity.py:123-153`（改） | 两个配置模块都用**进程内永久缓存**（`_cache` 只在 `reload()` 时失效），没有文件指纹。管理后台改 `data/runtime.json` / `data/activity.json` 只对**处理该请求的那个 worker** 生效。 | `uvicorn --workers 2+`（或 API worker + 登录 worker）时：后台切「抢购通道 http」后，另一进程仍按 `browser` 跑（RED 已复现：`改前=browser 改后=browser`，期望 `http`）；改活动 `act_id` 后部分 worker 仍打旧活动 → 一半任务打错活动、一直抢不到。`activity.reload()` 把活动 URL/act_id 全部换掉，错配代价很高。 | 原 runtime：`if _cache is not None: return _cache`；原 activity：`if _cache is None: _cache = load()` | 缓存加文件指纹 `(st_mtime_ns, st_size)`：每次读取 `stat()`（~µs 级），指纹变化即重新加载；`activity.current()` 加 `threading.Lock` 防重复加载；`reload()` 同时清指纹。对外契约（返回值、`source` 字段、`config_path`）不变。 | **已改** |

## Medium

| 编号 | 文件:行号 | 问题 | 触发条件/影响 | 证据代码片段 | 修复方式 | 已改 |
|---|---|---|---|---|---|---|
| A-07 | `app/api/deps.py:14-28`（原）→ `:64-73`（改） | 管理口令校验**没有任何失败次数限制**，`compare_digest` 只是把单次比较做成常量时间，不妨碍 10 万次在线爆破（口令由人配置，弱口令很常见）。 | 公网可访问时对 `X-Admin-Token` 做字典爆破；`.env.example` 的占位值 `replace-with-a-long-random-token` 本身就是可猜模板。 | 原 `require_admin` 只有 `compare_digest` 一次判断，无计数、无限速 | 复用 `allow("admin_auth_fail", client_ip(request), 30, 60s)`：**只对失败计数**，正确口令直接放行（不影响前端轮询）；超限返回 429。 | **已改** |
| A-08 | `app/api/deps.py:21-23`（原）→ `:57-62`（改） | `secrets.compare_digest(x_admin_token.strip(), expected)` 传的是 **str**：一旦客户端把非 ASCII 字符（`口令`、`é`）塞进 `X-Admin-Token`，Python 直接抛 `TypeError: comparing strings with non-ASCII characters is not supported` → 500，而不是 401。 | 任何匿名请求可稳定触发 500（日志噪声 + 探测指纹）；虽然不影响鉴权结论，但属于未处理异常路径。 | `if not x_admin_token or not secrets.compare_digest(x_admin_token.strip(), expected)` | 两侧统一 `.encode("utf-8")` 后按 **bytes** 比较（`compare_digest` 对 bytes 无此限制）。GREEN 已验证非 ASCII 口令 → 401。 | **已改** |
| A-09 | `app/core/ratelimit.py:12-30`（原）→ `:24-27`/`:52-62`（改） | 限流键没有任何校验和长度上限：`X-Forwarded-For` 可以是 `<script>`、也可以是 10 万字符的串，直接作为 `dict` 键。 | 内存放大（每键最多 96B → 无上限时可达 MB 级）、`_buckets` 里塞满垃圾键、日志/调试难读。 | `bucket_key = (scope, key)`（key 直接用头值） | `_normalize_key()`：`strip()` + 截断 `MAX_KEY_LEN=96`；入口 `client_ip` 只接受合法 IP 字面量。 | **已改** |
| A-10 | `app/services/runtime_config.py:63-72`（原）→ `:81-102`（改） | `_save()` 用**固定**临时文件名 `path.with_suffix(".tmp")`，且不 `fsync`。 | 多 worker 同时切换通道（后台连点/两个管理员）时两个进程写同一个 `runtime.tmp` → 交叉写入产生半截 JSON，随后的 `replace()` 把坏文件转正 → 配置解析失败回落默认值（`browser`），抢购通道悄悄改变。RED/GREEN 均验证了临时文件不残留。 | `tmp = path.with_suffix(".tmp")`<br>`tmp.write_text(json.dumps(...))`<br>`tmp.replace(path)` | 临时名带 `pid + thread id`：`f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"`；写入后 `flush()+os.fsync()` 再 `replace()`；`finally` 清理残留临时文件；写成功后同步刷新指纹。 | **已改** |
| A-11 | `app/db/session.py:48-56`（原）→ `:51-70`（改） | `get_db()` 在 `yield` 之后隐式 `commit`。FastAPI 的 yield 依赖退出码跑在**响应已发送之后**：提交失败时客户端仍看到 200，异常只落在日志里；且 `except Exception: rollback; raise` 在响应已发出后会变成「响应后异常」。 | `database is locked`/磁盘满时，前端显示成功但数据没落库（卡密状态、订单号），排查成本极高。当前所有写接口都显式 `commit`，隐式提交实际是空操作，属结构性隐患。 | `try: yield session; await session.commit()`<br>`except Exception: await session.rollback(); raise` | 保留隐式提交（不改契约），但把提交失败单独 `try/except`：回滚 + `logger.exception("数据库隐式提交失败，已回滚")`，不再静默。彻底方案见「需 Lead 处理 7」。 | **已改**（可观测性） |
| A-12 | `app/api/v1/endpoints/admin.py:432-435` | `batch_create_keys()` 把**全表** `CardKey.key` 读进 set 再做去重（`select(CardKey.key)`），只为生成 ≤100 个新键。 | 卡密表到 10 万行时，每次批量生成要多读 10 万行（内存 + 全表扫描），且与其它写入共享 SQLite 写锁；同时「先查重再插入」在并发下仍可能撞 `UNIQUE` → 500。 | `existing = {row for row in (await db.execute(select(CardKey.key))).scalars().all()}` | 先生成 `count` 个候选键，只 `select ... where key.in_(candidates)` 查这 ≤100 个（O(count)）；`while key in existing` 兜底重生成；并发撞 `UNIQUE` 时捕获 `IntegrityError` 重试一次或返回 409。 | 未改 |
| A-13 | `app/api/v1/endpoints/admin.py:483-485` | `update_key()` 把 `payload.model_dump(exclude_unset=True)` 逐字段 `setattr`，而 `AdminKeyUpdate.key_status` 是 `KeyStatus \| None`：客户端显式发 `{"key_status": null}` 时会把 **NOT NULL 列**写成 `None`。 | `PATCH /admin/keys/{id}` body `{"key_status":null}` → `IntegrityError: NOT NULL constraint failed: card_keys.key_status` → 500（且事务已脏）。 | `data = payload.model_dump(exclude_unset=True)`<br>`for field, value in data.items(): setattr(card, field, value)` | 过滤掉不可空字段的显式 `None`：`if data.get("key_status") is None: data.pop("key_status", None)`（或在 schema 里把该字段改为非 Optional，属契约变更，见「需 Lead 处理 2」）。 | 未改 |
| A-14 | `app/api/v1/endpoints/admin.py:196-222` | `key_stats()` 用 1 次 `count(*)` + 8 次 `_count()` + 1 次 `group_by` = **10 条 SQL**，全表扫 9 遍。 | 后台概览每次刷新 10 次全表扫描；卡密表大时明显变慢，且每次都拿一致读快照（SQLite 下会跟写事务抢锁）。 | `total = (await db.execute(select(func.count()).select_from(CardKey))).scalar_one()` + `key_unused=await _count(...)` ×8 | 用一条聚合：`select(func.count(), func.coalesce(func.sum(case((cond,1), else_=0)),0) ×8).select_from(CardKey)`，`by_region` 保持单独一条；响应字段与语义不变。 | 未改 |
| A-15 | `app/api/v1/endpoints/admin.py:118-141` | `export_unused_keys()` 无上限，一次把所有「未使用」卡密拼成一个字符串返回。 | 10 万张未使用卡密 → 单次响应数十 MB，全量进内存（`"".join`），并发几次即可打爆；导出是敏感批量操作，却没有条数上限与审计。 | `content = "".join(f"{key}\n" for key in keys)` | 加 `LIMIT`（如 5000）并在 `X-Unused-Count` 之外加 `X-Unused-Truncated`；或改 `StreamingResponse` 逐条 `yield`（不改路径，字段级新增 header 安全）。另建议 `log_event("admin","card_export",...)`。 | 未改 |
| A-16 | `app/api/v1/endpoints/admin.py:275-282` | `reload_activity()` 只在**同时切换 mode** 时才写 `activity_reload` 审计；只重载活动（`payload=None`）时不写任何日志。 | 活动 URL/act_id 被改动是高风险操作（打错活动整场报废），却没有审计痕迹。 | `if mode_changed:`<br>`    await log_event("admin", "activity_reload", ...)` | 把 `activity_reload` 的 `log_event` 移出 `if mode_changed`（保留 mode 变更那条），响应内容不变。 | 未改 |
| A-17 | `app/core/logging_conf.py:46-55` | ①日志文件用默认 umask 创建（Linux 常见 0644），而 `app.log` 里有卡密编号、订单号、异常上下文；②`TimedRotatingFileHandler` 在**多进程**下各自轮转同一个文件。 | 同机低权限用户可读日志；Windows 上另一进程持有句柄时轮转 `os.rename` 失败（`PermissionError`，handler 打内部错误但继续写，日志可能丢失）；Linux 上多进程轮转会出现「一个进程 rename、另一个继续写旧 inode」→ 日志分裂/丢失。 | `file_handler = logging.handlers.TimedRotatingFileHandler(log_file, when="midnight", backupCount=settings.log_retention_days, ...)` | ①POSIX 下 `os.chmod(log_file, 0o600)`、目录 `0o700`（`try/except OSError` 兜底，Windows 跳过）；②多进程轮转需 `concurrent-log-handler`（新依赖，见「需 Lead 处理 5」）或交给外部 logrotate。①已可作为低风险补丁，②需决策。 | 未改 |
| A-18 | `app/api/v1/endpoints/admin.py:84-85`、`app/api/v1/endpoints/logs.py:36-44` | 关键字过滤直接拼 `%{keyword}%` 交给 `ilike`：①未转义 `%`/`_`（`keyword="%"` 命中全表）；②无长度上限；③`logs.py` 还对 `OperationLog.detail`（TEXT，无索引）做 `ilike`。 | 恶意/误操作的关键字把全表扫变成 3 倍全表扫（`message/action/detail` 三列）；`detail` 越大越慢。非 SQL 注入（ORM 参数化），但是放大面。 | `conditions.append(CardKey.key.ilike(f"%{keyword.strip()}%"))`<br>`OperationLog.detail.ilike(pattern)` | 关键字 `strip()[:64]`；转义 `%`/`_`（`keyword.replace("%","\\%").replace("_","\\_")` 或 `escape=` 参数）；`detail` 搜索建议改 `LIKE` 前置匹配或只搜 `message/action`（前端字段不变）。 | 未改 |
| A-19 | `app/api/v1/endpoints/admin.py:295-302`、`:335-338` | 管理接口回显内部细节：`optimize_card_proxy` 直接返回 `proxy_url`（形如 `socks5://user:pass@host:port`，含订阅凭据）；`check_activity` 把 `httpx` 异常原文拼进 503 详情。 | 后台页面/浏览器历史/截图会留下代理凭据；异常原文可能暴露内网地址、代理出口、上游响应片段。 | `"proxy_url": url,` / `status_code=503, detail=f"活动页不可达: {exc}"` | 用 `keys.py` 已有的 `public_error_text()` 同款脱敏；`proxy_url` 建议改返回 `proxy_slot/exit_ip` + 打码后的 URL（**属响应字段语义变化**，见「需 Lead 处理 2」）。 | 未改 |
| A-20 | `app/services/audit.py`（写入路径）+ `app/models/operation_log.py`（不在我范围） | `operation_logs` 只写不删：`log_event` 在登录态检测、抢购、代理刷新等高频路径上调用，**没有任何保留期/清理任务**（`log_retention_days` 只管文件日志）。 | 长期运行后表无限增长（SQLite 单库变大、`ORDER BY created_at` 分页变慢、备份变大）；`logs` 接口的 `detail ilike` 全表扫越来越慢。 | `async with SessionLocal() as db: db.add(OperationLog(...)); await db.commit()` | 需要在 scheduler 里加「按天删除 `created_at < now - N`」的任务并加 `OPERATION_LOG_RETENTION_DAYS` 配置（跨 `scheduler.py`/`config.py`，见「需 Lead 处理 6」）。索引建议见「需 Lead 处理 4」。 | 未改（需 Lead） |

## Low

| 编号 | 文件:行号 | 问题 | 影响 | 修复 | 已改 |
|---|---|---|---|---|---|
| A-21 | `app/services/lease.py:25-41` | `acquire()` 每次都是「INSERT（大概率撞主键）→ rollback → UPDATE → commit」两条写事务。 | 每个 worker 每秒 2 次写事务争 SQLite 写锁；WAL 增长快，`busy_timeout` 更容易被触发。功能正确性没问题（条件 `UPDATE ... WHERE expires_at < now OR worker_id = me` 的 `rowcount==1` 判断是对的）。 | 直接 `UPDATE` 后若 `rowcount==0` 再 `INSERT`（首启才付这次代价），或 `INSERT ... ON CONFLICT DO UPDATE`（SQLite 3.24+ 支持）。低风险，但改动落在别人的租约路径上，建议排期做。 | 未改 |
| A-22 | `app/services/card_store.py:77`/`:102`/`:133`/`:158` | 服务层函数内部直接 `await db.commit()` + `refresh()`，把事务边界从路由层偷走。 | 调用方无法把「改卡密 + 写审计」放进同一事务；嵌套提交后无法整体回滚（例如 `admin.update_key` 里先 `commit` 再 `refresh_queued`）。 | 服务函数只 `flush()`，由路由统一 `commit()`。改动面较大（`keys.py`/`admin.py` 调用方都要动），不在本次低风险范围。 | 未改 |
| A-23 | `app/services/card_store.py:47-55` vs `app/api/v1/endpoints/admin.py:52-55` | 二维码 payload 生成逻辑实现了两份（`default_payload()` 与 `_qr_payload()`），URL 模板靠人肉保持一致。 | 改文案/域名时只改一处 → 已使用卡密与新生成卡密二维码不同源，排障困难。 | 让 `admin._qr_payload` 复用 `card_store.default_payload` 的模板（`default_payload` 接 `CardKey`，可抽 `build_payload(key, key_status, region)`）。 | 未改 |
| A-24 | `app/api/v1/endpoints/items.py:5-38` | 遗留 demo 接口：进程内 `dict` 存储、**无鉴权**、`_next_id` 全局可变、`float` 金额。 | `/api/v1/items` 对公网开放且无任何限速（只有 `/keys/*` 挂了 `rate_limit_public` 依赖），可被刷内存（POST 无限写 `_items`，永不回收）。属最小攻击面/噪声面。 | 生产移除此路由（改 `router.py` 一行）；若前端仍在用，至少挂 `rate_limit_public` 并加 `max_length`/上限条数。 | 未改 |
| A-25 | `app/db/session.py:23-41` | SQLite PRAGMA 只设了 `journal_mode/synchronous/busy_timeout`，未开 `foreign_keys=ON`；连接池用默认 `AsyncAdaptedQueuePool`（无 `pool_size`/`pool_recycle` 约束）。 | 当前模型**没有任何 `ForeignKey`**，`foreign_keys` 现在无实际影响；但一旦将来加外键，默认不生效会静默放过脏数据。池参数对 SQLite 影响小，对 Postgres 需要显式配置。 | 加 `PRAGMA foreign_keys=ON`（低风险，但会让未来删卡密受到约束影响，建议与模型改动同批做）；Postgres 部署时补 `pool_size/max_overflow/pool_recycle`。 | 未改 |
| A-26 | `app/core/timeutil.py:21-33` | `local_tz()` 每次调用都 `ZoneInfo(settings.app_timezone)`（内部有缓存，但仍是一次字典查找 + try/except）；`now_local()` 在调度/抢购路径上高频调用。 | µs 级开销，对秒杀路径可以忽略；属优化项而非问题。 | `@lru_cache(maxsize=1)` 包一层（注意 `settings` 可被测试改写，需提供清缓存入口）。 | 未改 |
| A-27 | `app/db/init_db.py:104-116`（改） | 原补列逻辑 `PRAGMA table_info` 与 `ALTER TABLE` 之间是 TOCTOU：多 worker 同时启动会有一个进程撞 `duplicate column name` 而启动失败。 | 冷启动 `--workers N` 或容器副本同时拉起时会丢一个 worker。 | `_add_column()` 捕获 `OperationalError` 记 warning 后继续（已改）。注意：这**不能**替代 A-04 的幂等化，两者互补。 | **已改** |

## Info

| 编号 | 文件:行号 | 问题 | 说明 |
|---|---|---|---|
| A-28 | `app/services/qr.py:25-26` | `png_bytes_to_data_url()` 全仓库无调用（死代码）。 | 建议删除，或加注释说明留给后续扫码链路。 |
| A-29 | `app/api/v1/endpoints/health.py:11` | `/health` 返回 `app`、`env`（如 `production`）。 | 低敏感度指纹；若隧道对外，建议只返回 `{"status":"ok"}`（**属响应字段变更**，需 Lead 决策）。 |
| A-30 | 我的 8 个改动文件 | `ruff check` 仍有 5 条告警，**全部是我没动的基线代码**：`admin.py:335`、`session.py:29`、`activity.py:103/105` 的 `RUF100`（多余 `noqa`）与 `TRY004`（`raise ValueError` 建议 `TypeError`）。 | 仓库整体 78 条（其它成员的 WIP 文件占多数）。我在改动的代码块里顺手清掉了自己引入的 `noqa`/import 顺序问题，未批量动别人的告警。 |
| A-31 | `.env.example` / `app/core/config.py:212` | `seed_demo_keys` 代码默认 `True`（示例文件写 `false`），配合默认 `app_env="dev"`：漏配环境时生产库会被塞 5 张演示卡密（含可直接查询的二维码 payload）。 | 属配置默认值，改 `config.py` 不在我范围 → 「需 Lead 处理 3」。 |
| A-32 | `app/main.py:88-91` | `docs_url="/docs"`、`redoc_url`、`openapi_url` 在生产也开放，配合 A-01 的空口令可直接在浏览器里调全部管理接口。 | main.py 不在我范围 → 「需 Lead 处理 3」。 |

---

## 需 Lead 处理（跨文件 / 契约 / 配置）

1. **`keys.py` 状态轮询端点无独立限速**（Lead 已认领）：`GET /keys/{key}/login/status`、`/purchase/status` 没有 `rate_limit_public` 依赖，配合 `_get_card` 的 404 差异可无限速枚举有效卡密；建议复用 `client_ip` + `allow("status_poll", ip, base*N, 60)`。本次 A-02 已让 `client_ip`/限流表可用，接口只需挂依赖。
2. **契约类（需前端/字段一起改，未动）**：
   - `POST /admin/keys/{id}/proxy/optimize` 返回的 `proxy_url` 含代理账号口令（A-19），建议只返回脱敏串或去掉该字段；
   - `POST /admin/keys/activity/check` 的 503 `detail` 拼了异常原文（A-19）；
   - `AdminKeyUpdate.key_status` 是 `Optional`，导致显式 `null` 打到 NOT NULL 列（A-13）：要么在代码里过滤（我建议的最小改法），要么 schema 收紧（响应/请求语义变化）；
   - `/health` 的 `app`/`env` 字段（A-29）。
3. **`app/core/config.py` / `app/main.py` 建议**：
   - `ADMIN_TOKEN` 在非 dev 为空时除 503 外，最好在 `lifespan` 里直接 `raise`（fail-fast，而不是每次请求 503）；
   - 新增 `trusted_proxies`（默认 `127.0.0.1`）：当前我按「只信任回环对端」实现，若以后把 cloudflared 放进**容器网桥**（对端是 `172.x`），需要显式配置信任网段，否则全站用户共用反代 IP 的一个限流桶；
   - `LOGIN_STATE_KEY` 为空 + 非 dev → 是否拒启动（A-05）；
   - `seed_demo_keys` 代码默认改 `False`、`db_echo` 默认 `False`、生产关 `docs/openapi`（A-31/A-32）。
4. **索引（`app/models/*`，不在我范围）**：
   - `card_keys(session_time)`、`card_keys(order_status)`：调度器每 tick 按场次/状态筛；
   - `operation_logs(category, created_at)`、`operation_logs(card_key, created_at)`：`logs` 接口的过滤+排序组合；
   - `purchase_jobs(card_key, status, created_at)`：B 组 B-19 提过同一诉求。
5. **日志多进程轮转**（A-17②）：需要 `concurrent-log-handler` 新依赖或外部 logrotate。我只做了「文件权限」这一半（待做）。
6. **`operation_logs` 保留策略**（A-20）：建议在 `scheduler` 加每日清理 + `config.py` 加 `OPERATION_LOG_RETENTION_DAYS`（默认 30）。
7. **`get_db` 结构性调整**（A-11）：彻底做法是「所有写接口显式 commit + 去掉隐式提交」，但必须逐个确认 `keys.py/proxy.py/checks.py` 里没有依赖隐式提交的写入路径（我看到的多为显式 commit），确认后可以删掉 `yield` 后的 `commit()`。
8. **`init_db` 长期方案**（A-04）：本次只做「唯一索引存在即跳过」的幂等兜底；长期建议引入 `schema_version` 表或 alembic，把迁移从启动路径里拆出来。

## 未修但需知晓的高风险点

- **限流仍是单进程内存表**：`--workers N` 时每个进程各一份额度，实际允许速率是 N 倍；多进程/多机部署必须换 Redis（`ratelimit.py` 顶部注释已注明）。
- **限流表满即「失败关闭」**：`public` scope 被灌满 10000 个活跃键后，新 IP 在窗口内会拿到 429（窗口 ≤60s 自愈）。这是「绝不重置他人计数」的代价，比可被清零的方案安全；如果 Lead 更在意可用性，可以改成「按 IP 的桶过期后再接受新键 + 全局告警」。
- **`X-Forwarded-For` 首跳仍被信任（当对端是回环时）**：这是 cloudflared/nginx 同机部署的必需行为；若以后在隧道前再加一层 CDN，需要改成「从右向左取第一个非信任代理地址」。
- **管理接口 429 是新状态码**（A-07）：只在一分钟内输错 30 次口令后出现，正常前端轮询不受影响；若前端对 4xx 有统一文案，会显示「请求过于频繁」。
- **`activity.reload()` 与 `runtime_config.set_purchase_mode()` 仍是「写文件 + 各进程 stat 自愈」**：切换存在毫秒级不一致窗口（另一个进程最多一次调用的延迟），不是强一致。

## 验证记录（本机、临时 SQLite、不联网）

### 1) 语法编译

```bash
cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe -m compileall -q app && echo COMPILE_OK
# COMPILE_OK
```

### 2) fail-closed 探针（Lead 给的命令，原样执行）

```bash
cd /e/project/serverhub-audit && APP_ENV=production ADMIN_TOKEN= \
  DATABASE_URL="sqlite+aiosqlite:///./data/_probe.db" LOG_DIR="data/_probe_logs" \
  ./.venv/Scripts/python.exe audit/probe_failclosed.py 2>&1 | grep -E "^RESULT"
# RESULT 503
```

修复前同一探针：`GET /api/v1/admin/keys` → **200**（裸奔）。探针产生的 `data/_probe.db*`、`data/_probe_logs/` 已删除。

### 3) 接口回归（Lead 的 smoke）

```bash
cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe audit/smoke_api.py 2>&1 | tail -3
# ============================================================
# 总计 14 项，PASS 14，FAIL 0
```

`[PASS] 7.1 非 dev 环境空 ADMIN_TOKEN → 管理接口 503（fail-closed）`；
`[PASS] 1.1/2.1-2.4/3.1-3.3/4.1/5.1-5.2/6.1-6.2` 全绿（契约字段、状态轮询限速、SPA 路径穿越、错误脱敏均未回归）。

> 提示：若在 shell 里预设 `PYTHONIOENCODING=utf-8` 再跑 smoke，`7.1` 会因 smoke 子进程 `subprocess.run(text=True)` 用 GBK 解码子进程的 UTF-8 输出而拿到 `None` 而误报 FAIL（`out` 只剩 stderr 的 DeprecationWarning）。属脚本编码问题，不是应用行为；建议 smoke 里改成 `encoding="utf-8", errors="replace"`。

### 4) 先失败后通过（`audit/repro_a_core.py`）

RED（回放旧实现，5/5 复现）：

```bash
./.venv/Scripts/python.exe audit/repro_a_core.py --red
[RED 已复现] R-01 旧 log_event 遇 datetime detail 抛异常 — TypeError: Object of type datetime is not JSON serializable
[RED 已复现] R-02 旧限流表满清空后受害者计数归零 — 清空前被限=True 灌键后放行=True
[RED 已复现] R-03 旧 client_ip 接受公网请求伪造的 CF 头 — 旧=1.1.1.1 新=8.8.8.8
[RED 已复现] R-04 旧迁移重建唯一索引撞 IntegrityError — IntegrityError
[RED 已复现] R-05 旧 secretbox 换 key 后历史登录态不可读 — InvalidToken
RED 全部复现
```

GREEN（修复后，25/25 通过）：

```bash
./.venv/Scripts/python.exe audit/repro_a_core.py
[PASS] A-01 log_event 接受 datetime 并落库 — '{"expires": "2026-01-01 12:00:00", "csrf_token": "***"}'
[PASS] A-01b detail 中敏感字段被打码
[PASS] A-02 灌满假键后受害者仍被限流（不再整表清空） — 灌键前被限=True 灌键后仍被限=True 表大小≈10000
[PASS] A-02c 表满后新键被拒绝（失败关闭而非重置） — 被拒 2 次
[PASS] A-02d 超长限流键被截断 — 实际长度=[96]
[PASS] A-03 公网对端伪造 CF 头被忽略
[PASS] A-03c 内网对端（容器网桥等）不默认可信
[PASS] A-03d 回环对端（隧道）信任 CF-Connecting-IP
[PASS] A-03f IPv4-mapped 回环地址同样可信
[PASS] A-04 重启不再重置运行中任务的 active_key/status — [('running', 'KM-2025-TEST-0001')]
[PASS] A-05 别的进程改 runtime.json 后本进程自动生效 — 改前=browser 改后=http
[PASS] A-05c 写盘不残留临时文件 — []
[PASS] A-06 activity.json 改动后热加载生效 — 改前=上云精选·限时秒杀-轻量... 改后=新活动
[PASS] A-07b 轮换（新 key,旧 key）仍能解密历史数据 — '{"cookies": []}'
[PASS] A-08 非 ASCII 口令不再抛 TypeError（401） — 401: 管理员口令无效
全部通过
```

（为节选，25 项全 PASS；脚本退出码 0。）

### 5) 静态检查（只看我负责的文件）

```bash
./.venv/Scripts/python.exe -m ruff check <22 个范围内的文件> --output-format concise
# admin.py:335 RUF100 / db/session.py:29 RUF100 / services/activity.py:103 TRY004 / :105 RUF100  —— 均为基线代码，未改
# Found 5 errors.
# 仓库全量：Found 78 errors（含其它成员 WIP 文件）
```

### 6) 改动文件清单

| 文件 | 改动要点 |
|---|---|
| `app/api/deps.py` | 空 `ADMIN_TOKEN` fail-closed（非 dev → 503）；口令按 bytes 常量时间比较；口令失败限速 30/60s；`client_ip` 仅在回环对端时信任 CF/XFF，头值必须是合法 IP；`_clean_ip`/`_is_trusted_peer`（含 IPv4-mapped）。 |
| `app/core/ratelimit.py` | 按 scope 独立配额 `MAX_KEYS_PER_SCOPE=10000`；表满改「失败关闭 + 只回收过期桶」，不再 `clear()`；限流键 `strip()` + 96 字符截断。 |
| `app/services/audit.py` | `detail` 序列化进 `try` + `default=str` + 降级 `str()` + 4000 字符上限；敏感字段名（token/cookie/csrf/login_state/secret/...）递归打码；`level` 归一化；写库失败只记日志不影响业务。 |
| `app/services/secretbox.py` | `MultiFernet` 支持逗号分隔多 key（首个加密、其余解密）；初始化加锁双检；非法 key 逐个跳过并累计报错；轮换流程写进 docstring。 |
| `app/services/runtime_config.py` | 缓存加 `(mtime_ns, size)` 指纹（多 worker 自愈）；写盘临时名带 pid+tid、`fsync` 后 `replace`、`finally` 清理。 |
| `app/services/activity.py` | 同上指纹热加载 + `threading.Lock`；`reload()` 同时清指纹。 |
| `app/db/session.py` | 隐式提交失败单独回滚 + `logger.exception`（不再静默）；import 排序。 |
| `app/db/init_db.py` | 破坏性迁移只在 `uq_purchase_jobs_active_key` 不存在时执行一次；置空语句加 `WHERE active_key IS NOT NULL`；`ALTER TABLE` 统一 `_add_column()` 容忍并发重复列。 |
| `audit/repro_a_core.py` | 新增：RED（旧实现 5 项复现）+ GREEN（25 项断言），临时目录、不写仓库。 |
