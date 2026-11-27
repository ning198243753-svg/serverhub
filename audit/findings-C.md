# findings-C — 代理出口池（pool / manager / parser / proxy API）

审计对象（**行号均为修改前的原始行号**；修改后的位置见每段「修复位置」）：
- `app/services/proxy/pool.py`（原 1169 行 → 现 1439 行）
- `app/services/proxy/manager.py`（原 514 行 → 现 704 行）
- `app/services/proxy/parser.py`（原 198 行 → 现 294 行）
- `app/api/v1/endpoints/proxy.py`（85 → 91 行）、`app/schemas/proxy.py`（未改）、`app/models/proxy_node.py`（未改）

审计者：proxy-ops（范围仅上述文件；`app/core/**`、`app/db/**`、其他服务与 `front_dist/` 未动）

环境事实（实测，用于排除误报）：
- `httpx 0.28.1` → `httpx.AsyncClient(proxy=...)` 关键字正确（0.26 时代的 `proxies=` 已不是问题）
- `SQLAlchemy 2.0.55` + `SessionLocal(expire_on_commit=False)`（`app/db/session.py`）→
  「commit 后再读 ORM 属性」不会触发隐式 IO 崩溃，**原怀疑的 MissingGreenlet 类问题不存在**
- `lease.acquire(name, ttl_seconds)` 语义：TTL 内只有同一 worker 能续租，过期即可被抢占

分级约定：**Critical/High = 真 bug（已修）**；**Medium = 真 bug 或低成本健壮性/性能问题（多数已修）**；
**Low/Info = 设计取舍或需跨文件决策**；末尾 `PL-*` 为需 Lead 处理项。

---

## Critical

### C-01 订阅 URL 的 token 泄露到日志与 `/admin/proxy/status` 响应
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:93-97`、`105-110`、`115-118`、`391-400`；`endpoints/proxy.py:22`、`31` |
| 问题 | 订阅地址通常是 `https://host/api/v1/client/subscribe?token=SECRET`。代码把 URL 截断 45 字符写日志（`url[:45]` 已覆盖 `?token=`），并把**异常对象整体**拼进 `RuntimeError` → `self.last_error` → `pool.status()["last_error"]` → `/admin/proxy/status`、`/admin/proxy/refresh` 响应体，token 明文回到前端与日志文件 |
| 触发条件/影响 | 任意一次订阅失败（弱网/节点方 502/证书错误）即触发；`httpx.HTTPStatusError.__str__` 与 `repr(exc)` 都含完整 URL。等于把代理线路凭据漏给前端、日志、以及任何能看管理面板的人 |
| 证据代码 | `logger.info("从订阅源 %s …", url[:45], …)`；`logger.warning("订阅 %s 获取失败…", url[:45], …)`；`raise RuntimeError(f"所有代理订阅获取均失败: {errors}")`；`return {"last_error": self.last_error, …}` |
| 修复方式 | 新增 `_safe_url()`（保留 `scheme://host[:port]/path[:40]`，丢弃 userinfo/query/fragment）与 `_safe_text()`；日志、异常文案、`errors` 列表统一走脱敏路径，`refresh` 的 `except` 里再兜一层 `_safe_text(str(exc), 300)` |
| 是否已改 | **是**（`pool.py:26-60 _safe_url/_safe_text`；`pool.py:106-198 _fetch_sync`；`pool.py:519` 异常文案） |

### C-02 `data/singbox/config.json` 含全部节点凭据，落盘无 0600
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `manager.py:263-268`（mkdir 324 之前/写文件 326-329 为修改后位置） |
| 问题 | `config_path.write_text(...)` 走进程默认 umask（典型 0644）；`data_dir.mkdir()` 也是 0777&umask。该文件含**所有**订阅节点的 `password`/`uuid`/`obfs-password` |
| 触发条件/影响 | 多用户主机、容器共享卷、备份打包：同机任意本地用户即可读走整条订阅凭据 |
| 证据代码 | `self.data_dir.mkdir(parents=True, exist_ok=True)` + `config_path.write_text(json.dumps(self._build_config(nodes), …), encoding="utf-8")` |
| 修复方式 | 新增 `_write_config()`：目录 `mkdir` 后 `chmod 0700`；配置用 `os.open(..., 0o600)` + `os.fdopen` 写（不受 umask 影响），`fsync` 后 `os.replace` 原子替换，最后再 `chmod 0600` 兜底 |
| 是否已改 | **是**（`manager.py:319-353`）。**注意**：Windows 上 `os.chmod` 只映射只读位，0600 只在 POSIX 生效（回归脚本已标注 SKIP） |
| 残余 | 部署侧仍需确认 shared volume 的 ACL → **PL-05** |

### C-03 `repair_slots()` 无互斥：刷新 / 管理接口 / 调度器三方并发改 selector 与槽位表
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:664-777`（入口）、调用点 `376`（refresh）、`endpoints/proxy.py:51`、`scheduler.py:146` |
| 问题 | 全程无锁。`refresh()` 在 `self._lock` 内调用它，同时管理员点「修复」、调度器开抢前修复也会进来。两条 repair 并发时都 `manager.switch_slot(index, node)` 并各自 `update(ProxyNode).where(slot_index == index)`，最后写入者覆盖前者的节点绑定 → **DB 记录与 sing-box 实际 selector 错位**，抢购走错出口；两次 repair 还各自消耗候选 cursor，可把同一 node 绑到两个槽 |
| 触发条件/影响 | 开抢前 15 分钟（`proxy_repair_window_seconds=900`）调度器修复 + 管理员手动修复/刷新 = 必现竞态 |
| 证据代码 | `async def repair_slots(...)` 无 `async with`；内部 `await manager.switch_slot(index, node)` + 两条 `update(ProxyNode)…` + `await db.commit()` |
| 修复方式 | 新增 `self._repair_lock`，`repair_slots` 全程持锁并转调 `_repair_slots_locked`；新增 `from_refresh: bool = False`，外部调用在 `self.refreshing` 时返回 `{...,"skipped":"refreshing"}`，refresh 自己传 `from_refresh=True`；换槽循环内每次尝试前续租约、并按预算提前收敛 |
| 是否已改 | **是**（`pool.py:820-1000`） |

### C-04 开抢前优选：预算在拿锁前起算 + 串行探测 → 排队账号直接判「无可用槽位」
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:814`（deadline）、`819`（锁）、`877-887`（串行探测）、`914-915`（失败返回） |
| 问题 | ① `deadline` 在 `async with self._optimize_lock` **之前**计算，第 N 个账号拿到锁时预算已耗尽，`if time.monotonic() >= deadline: break` 立刻跳出，`measured` 几乎为空；② 探测串行，单账号最坏 `proxy_optimize_max_candidates(4) × probe_timeout(3s)=12s`，多账号排队累积几十秒，必然跨过开抢时刻 → `best is None` → `no_slot_available` → 本单丢窗口 |
| 触发条件/影响 | 多账号同时开抢（系统主用例） |
| 证据代码 | `deadline = time.monotonic() + max(0.0, settings.proxy_optimize_budget_seconds)`（锁外）；`for candidate in others: … measured[candidate.index] = await self._measure_slot(...)` |
| 修复方式 | ① deadline 移到锁内起算；② 候选探测改 `asyncio.gather` 并发；③ `_measure_slot` 加 single-flight（同槽位并发只发一次真实探针，用 `asyncio.Future` 合并，含 CancelledError 唤醒） |
| 是否已改 | **是**（`pool.py:985-1027`、`pool.py:1050-1131`）。锁仍覆盖「读计数→决策→绑定」，彻底去锁内探测属重构 → **PL-01** |

### C-05 `proxy_manager` 租约 TTL 60s，刷新实际数分钟 → 第二个 worker 可中途夺权并发刷新
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:249`、`274-277`、`329-330` |
| 问题 | 一轮 refresh = 拉订阅（3 次重试×1.5s 退避×N 源）+ `manager.start`（`_wait_ready` 40×1.75s）+ 30 个候选体检（单节点最坏 15s×2）+ `repair_slots`，远超 60s。租约过期后另一 worker 的 watchdog/refresh 可拿到 `proxy_manager` → 两份 refresh 各自 `manager.start()` 抢同一批端口，一方「代理端口被占用」，另一方把 sing-box 重启，正在抢购的连接全断 |
| 触发条件/影响 | 多 worker 部署（`lease.py` 的 `worker_id = wk-id-pid` 说明支持多进程）+ 冷启动 |
| 证据代码 | `if not await lease.acquire("proxy_manager", ttl_seconds=60)`；`if index % 3 == 0 and not await lease.acquire(..., ttl_seconds=60)` |
| 修复方式 | `_MANAGER_LEASE_TTL = 900`；续约点改为**每个候选节点前**，修复循环每次尝试前也续约；`refresh` 阶段切换点同样用 900s |
| 是否已改 | **是**（`pool.py:23-31`、`pool.py:389-401`、`pool.py:437-441`、`pool.py:930-940`） |

---

## High

### H-01 解析器不校验 host/port/name → 畸形订阅可让 sing-box 起不来（池级雪崩）
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `parser.py:53-70`、`73-95`、`98-120`、`123-153`、`164-183` |
| 问题 | ① **端口无边界**：`anytls/hysteria2/tuic` 走 `urlparse(...).port`（越界会抛 `ValueError`，被上游 try 吞掉=节点丢弃），但 **vmess** 用 `int(obj.get("port") or 0)` 完全没有边界，`port=70000`、`port=-1` 都会原样写进 `server_port` → sing-box 启动解析失败。② **host 无字符校验**：`add=exa mple.com` 这类含空格/控制字符的 host 直接进配置。③ **name 无长度/控制字符限制**：`#abc%0d%0aX` 解出 CR/LF，且长度无上限（DB `String(128)`，SQLite 静默截断、Postgres 500），会污染管理面板。④ `parse_node` 本身可能抛 `ValueError`（`.port` 越界），直接调用方会炸（`parse_subscription` 有 try，但契约上不干净） |
| 触发条件/影响 | 订阅方（或中间人）返回一条畸形节点 → sing-box 启动即解析失败 → `manager.start()` 失败 → 整池 refresh 失败、回滚旧配置；冷启动时整池为空。这是「不可信输入直通进程配置」的主路径 |
| 证据代码 | `port = int(obj.get("port") or 0)`（vmess，无边界）；`host, port = u.hostname or "", u.port or 0`；`name = unquote(u.fragment or "")`；`if not host or not port: return None`（除此之外零校验） |
| 修复方式 | 新增 `_clean_host()`（白名单 `[A-Za-z0-9._\-:\[\]]`、≤255）、`_valid_port()`（1..65535）、`_clean_text()`（去 `\x00-\x1f\x7f` + 截断）；`parse_node` 统一二次校验（`outbound["server"]/["server_port"]` 覆写为清洗后的值）并在解析器外层 `try/except` → 无效即 `None`；vmess 要求 JSON 必须为 dict，`alter_id` 收敛 0..64 |
| 是否已改 | **是**（`parser.py:26-105`、`parser.py:236-294`） |

### H-02 订阅内容无大小上限、无总时长预算
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:80-91`、`88-111` |
| 问题 | `client.get(url)` + `resp.content` 全量读入内存；恶意/异常订阅可返回数百 MB，或慢速滴流把 refresh 拖到几分钟（`timeout=30` 是单次读超时，不是总预算），期间一直占着管理租约与 `_lock` |
| 触发条件/影响 | 订阅方被攻陷/配置错误；表现为进程内存暴涨、刷新长期卡死、开抢前无法自愈 |
| 证据代码 | `resp = client.get(url)` / `nodes = parse_subscription(resp.content)` |
| 修复方式 | `_fetch_one()` 用 `client.stream("GET")` 分块累计，超 `_MAX_SUBSCRIPTION_BYTES = 8MiB` 抛 `ValueError`；`_FETCH_TOTAL_BUDGET = 90s` 总预算，超时即结束本轮拉取（已有节点照常返回）；`httpx.Timeout(connect=10, read=30, …)` |
| 是否已改 | **是**（`pool.py:106-198`）。上限做了内置常量，若要可调 → **PL-09** |

### H-03 `manager.start()`：spawn 失败漏 fd；selector 初始化失败留下「进程在跑但 start 抛异常」
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `manager.py:270`（打开日志）、`276-290`（spawn/OSError）、`309-311`（逐个 `_switch`）、`374-381`（`switch_slot` 静默） |
| 问题 | ① `self._log_file = open(...)` 后 spawn 抛 `OSError` 直接 `raise`，**未关闭 fd**，每次失败泄漏一个；② spawn 成功后逐个 `_switch`，任一失败即冒出 `start()`，但进程仍在跑且 `self._process` 已设置 → 产生「未知归属的 sing-box」，只能依赖调用方 `_restore_previous_slots(force=True)` 兜底；③ `switch_slot()` 在槽位不存在时**静默 return**，pool 侧仍把它当成功并写 DB `slot_port` |
| 证据代码 | `except OSError as exc: … raise RuntimeError(self.last_error) from exc`；`for slot in self._slots.values(): await self._switch(slot.selector, slot.node_tag)`；`if slot is None: return` |
| 修复方式 | ① OSError 分支先 `self._close_log()`；② spawn 后的初始化包 `try/except` → `await self._stop_unlocked()` 后抛；③ `switch_slot` 返回 `bool`（槽位不存在或切换失败 → `False`），pool 侧据此跳过 DB 绑定 |
| 是否已改 | **是**（`manager.py:355-437`、`manager.py:510-545`；`pool.py:462-476`） |

### H-04 体检循环：单节点 `test_node` 异常中断整轮 refresh；网络等待全程占着 DB 事务
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:263-290`；`manager.py:383-420` |
| 问题 | ① `test_node` 内 `await self._switch("proxy-test-out", node_tag)` 在 try 之外，Clash API 报错即抛；pool 侧 `result = await manager.test_node(node.tag)` 无 try → **一个坏节点打断整轮 refresh**，`healthy` 丢失，直接进 `except` → 回滚旧配置（冷启动时整池空）；② 同一个 `SessionLocal` 从 263 持到 290，期间串行做 30 次网络体检（每次最坏 15s×2），长事务/长连接，SQLite 下会让其他写入排队到 `database is locked` |
| 证据代码 | `result = await manager.test_node(node.tag)`（无异常保护）+ `await db.commit()`（30 次网络之后） |
| 修复方式 | ① `test_node` 内部捕获 `_switch` 失败并返回 `{"ok": False, "error": "switch_failed:…"}`；② pool 侧再包一层 try/except 记为该节点失败；③ 每 5 个节点 `await db.commit()`，把长事务切成小事务 |
| 是否已改 | **是**（`manager.py:546-560`；`pool.py:375-410`，`_HEALTH_COMMIT_EVERY=5`） |

### H-05 `pool.shutdown()` 不 stop 看门狗 → 退出流程里 watchdog 会把 sing-box 再拉起来
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:1163-1166`；`main.py:68`（启动 watchdog） |
| 问题 | `shutdown()` 只 cancel `_refresh_task`（且不 await）后 `manager.stop()`；`_watchdog_task` 仍在跑，一个 tick 发现 `not manager.running` 就 `_restore_previous_slots()` → **重新 spawn sing-box**，并可能留下「Task was destroyed but it is pending」与子进程孤儿；被 cancel 的 refresh 也未被 await，`finally: self.refreshing = False` 不保证执行 |
| 证据代码 | `if self._refresh_task …: self._refresh_task.cancel()` / `await manager.stop()` |
| 修复方式 | `shutdown()`：先 `await self.stop_watchdog()` → cancel+await refresh（吞 CancelledError）→ `manager.stop()` → `lease.release("proxy_manager")`（失败只记 warning） |
| 是否已改 | **是**（`pool.py:1412-1434`） |

### H-06 `_kill_orphan_singbox()` 同步扫 `/proc` 阻塞事件循环；共享配置路径下可能杀掉别的 worker 的进程
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `manager.py:200-246`（`os.listdir("/proc")`、`time.sleep(0.1)`、`os.kill`）、调用点 `257`、`498` |
| 问题 | ① 全同步：遍历 `/proc` + 每个命中最多 `10×0.1s` 轮询，阻塞整个事件循环（`_lock` 持有期间所有槽位探测/HTTP 停摆）；② 归属判据是「cmdline `-c` 指向同一配置文件」——多 worker 共用同一 `data/singbox/config.json` 时，每个 worker 的 stop 都会 SIGTERM/SIGKILL 同机其他 worker 的 sing-box |
| 证据代码 | `for pid_dir in os.listdir("/proc"): … if self._uses_config(cmdline, expected_config): os.kill(pid, signal.SIGTERM) … time.sleep(0.1)` |
| 修复方式 | 新增 `_kill_orphan_async()`（`asyncio.to_thread`），`start()`/`_stop_unlocked()` 均改走它；保留精确匹配（不引入 `pkill` 模糊匹配），日志带 PID |
| 是否已改 | **是**（`manager.py:261-268`、`manager.py:400-404`、`manager.py:664-700`）。跨 worker 归属需配置路径带 worker_id → **PL-06** |

### H-07 `ensure_card_proxy()` 无互斥、探针用 15s 超时、只尝试 2 个槽位
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:963-1048`（996、1014、1020） |
| 问题 | ① 与 `prepare_card_proxy` 不同，这里不持 `_optimize_lock`：并发客户各自 `_db_slots` 读到同样计数再各自 `_pick_slot` → 都选同一最空槽位，`proxy_max_tasks_per_slot` 上限被击穿；② `manager.slot_alive(slot.index)` 不传 timeout → 用全局 `proxy_check_timeout=15s`，而它在客户请求路径上（`keys.py:291`），最坏 15s×2 阻塞；③ 只试 2 个新槽，第 3 个健康的也会被判定「没有可用的代理出口」 |
| 证据代码 | `if not await manager.slot_alive(slot.index):` / `for _ in range(2):` |
| 修复方式 | 整段包进 `async with self._optimize_lock:`；所有使用前复检改 `manager.slot_alive(index, self._probe_timeout())`（默认 6s）；尝试次数 2→3 |
| 是否已改 | **是**（`pool.py:1032-1035 _probe_timeout`、`pool.py:1202-1300`） |

### H-08 刷新守卫比调度器守卫短 → 看门狗能在「开抢前 420~180s」重启 sing-box 断流
| 项 | 内容 |
| --- | --- |
| 文件:行号 | `pool.py:476-514`（`proxy_refresh_guard_seconds=180`）；`config.py:136`（`proxy_refresh_start_guard_seconds=420`，仅 `scheduler.py:109` 用） |
| 问题 | 调度器只在距开售 >420s 时**发起**刷新，但看门狗 `_watchdog_tick`（570-575）走 `pool.refresh()`，内部只用 180s 守卫 → T-300s 时 watchdog 判定「到刷新周期」并重启 sing-box，正好落在调度器刻意避开的窗口里，保护形同虚设 |
| 证据代码 | `guard = max(0, settings.proxy_refresh_guard_seconds)`；`if self.needs_refresh(...): if await self._session_imminent(): return; await self.refresh()` |
| 修复方式 | `_session_imminent` 取两者最大值：`guard = max(max(0, proxy_refresh_guard_seconds), max(0, proxy_refresh_start_guard_seconds))`（配置项已存在，无需改 config.py） |
| 是否已改 | **是**（`pool.py:640-660`） |

---

## Medium

### M-01 `_candidates()` 可能超出 `proxy_health_candidates` 预算
- 文件:行号：`pool.py:194-236`（`budget` 194、`keep_service` 207）
- 问题：`keep_service = in_service[: max(proxy_max_slots + 2, 5)]` 直接进 `chosen`，未与 `budget` 比较；`proxy_health_candidates < 5` 时返回条数超预算（预算本就是控制刷新时长用的）。
- 证据：`keep_service = in_service[: max(settings.proxy_max_slots + 2, 5)]` / `chosen = list(keep_service)`
- 修复：`in_service[: min(budget, max(...))]`。
- 是否已改：**是**（`pool.py:305-307`）

### M-02 `_upsert_nodes` 无长度收敛、不清退订阅里已消失的节点
- 文件:行号：`pool.py:129-162`
- 问题：`name/host/tag` 直接写库（`String(128)/String(255)/String(32)`）；超长在 Postgres 报错（整轮 refresh 500）、SQLite 静默截断造成 tag 冲突。订阅里删掉的节点永远留在库中并持续参与「最久没测」轮转（`_candidates` 第 3 段），长期白烧体检预算。
- 证据：`node.name = item.name` / `node.config_json = json.dumps(item.outbound, ...)`
- 修复：写入前 `[:128]/[:255]/[:32]`；对「本轮未出现且仍占槽/标健康」的节点置 `healthy=False, slot_index/slot_port=None, last_error="订阅中已不存在"`（**不删行**，保持 DB 语义与历史）。
- 是否已改：**是**（`pool.py:204-260`）。是否要 GC 旧行 → **PL-02**

### M-03 `_session_imminent()` 只要有 running 作业就永久 True → 卡住的作业让池永不刷新
- 文件:行号：`pool.py:487-514`
- 问题：任一 `PurchaseJob.status="running"` 残留（进程崩溃/异常未收尾）会让 refresh 永久被跳过；节点老化后全池失效且**没有任何自愈路径**（watchdog 也走 refresh）。
- 证据：`select(...).where(PurchaseJobRecord.status == "running").limit(1)` → `return True`
- 修复建议：作业层加心跳超时（`updated_at` 超过 N 分钟视为 stale），或「`manager.running` 且 `_slot_count()==0` 时允许强制刷新」。**属策略变更**，不在本范围单方面改。
- 是否已改：**否** → **PL-03**

### M-04 `repair_slots()` 单槽 8 次尝试 × 最长 6s，无总预算
- 文件:行号：`pool.py:717-759`（`max_try_per_slot=8`、`slot_alive(index, timeout)` 727、timeout 上界 6s 于 680）
- 问题：5 个坏槽 × 8 次 × 6s ≈ 240s，且 refresh 在 `self._lock` 内调用它（376）→ 刷新总时长与「开抢前不可刷新」窗口互相挤压。
- 修复：新增 `budget_seconds`（默认 `max(30, proxy_optimize_budget_seconds*4)`），超预算收敛；每次尝试前续租约；`switch_slot` 返回 False 时换下一个候选。
- 是否已改：**是**（`pool.py:836-1000`）

### M-05 `exit_info()` 逐槽串行 6s，refresh 内线性累加
- 文件:行号：`pool.py:364-367`（调用）、`manager.py:460-481`
- 问题：5 槽最坏 30s 纯等待，只为展示用 `exit_ip/country`；非 2xx 也进 `json()`，语义含糊。
- 修复：`exit_info` 加 `raise_for_status()` 与 `isinstance(data, dict)`，超时 6→5s；pool 侧 `asyncio.gather` 并发获取。
- 是否已改：**是**（`manager.py:640-660`；`pool.py:473-476`）

### M-06 `_switch()` 每次新建客户端、无重试
- 文件:行号：`manager.py:365-372`
- 问题：`switch_slot` 在恢复/修复路径高频调用；Clash API 短暂 5xx 直接抛错（repair 里等于白烧一个候选名额）。
- 修复：`_switch(selector, node_tag, attempts=2)`，失败 0.15s 后重试一次，最终抛 `RuntimeError`（带 selector/tag，不含凭据）；selector 进 URL 前 `quote(..., safe="")`。
- 是否已改：**是**（`manager.py:510-535`）

### M-07 Clash API `secret` 为空（`127.0.0.1:19090` 可被本机任意进程驱动）
- 文件:行号：`manager.py:167-172`
- 问题：本机任意用户/进程可 `PUT /proxies/slot-0-out` 改出口、`GET /proxies` 读节点表；与 C-02 叠加放大。
- 修复：单文件内只能保证「仅监听 127.0.0.1」（已满足）。设 secret 需 `manager` 与 `_switch`/`slot_*` 共享，且要新增配置项 → **PL-04**。
- 是否已改：**否**

### M-08 端口就绪检测 TOCTOU 且不校验端口范围
- 文件:行号：`manager.py:314-338`、`340-346`
- 问题：`bind` 成功后立即 `close()`，检测与 spawn 之间端口可被抢占（固有取舍）；`proxy_slot_base_port + index` / `test_port` 未校验 ≤65535，配置错时报错发生在 sing-box 侧，难排查。
- 修复：新增 `_validate_ports()`（1..65535 + 去重），`start()` 开头调用；TOCTOU 保留现有「失败→杀孤儿→重试」逻辑并注释说明。
- 是否已改：**是**（`manager.py:392-410`）

### M-09 `_stop_unlocked()` 先置 `_process=None`；`ProcessLookupError` 未处理
- 文件行号：`manager.py:487-501`
- 问题：`running` 在子进程真正退出前就变 False，看门狗/`needs_refresh` 可能在这几百毫秒内误判「sing-box 没了」并发起恢复；`terminate()` 撞上刚退出的进程会抛 `ProcessLookupError`，从 `stop()`/`start()` 冒出。
- 修复：terminate/kill 包 `ProcessLookupError`；`_process` 置空移到 `wait()` 之后的 `finally`。
- 是否已改：**是**（`manager.py:664-700`）

### M-10 `start_refresh()` 丢弃 force 请求、任务异常无人接收
- 文件行号：`pool.py:452-455`
- 问题：`/admin/proxy/refresh` 显式 `force=True`，但已有非 force 任务在跑时直接 `return`（管理员点了毫无反馈，且该轮受守卫限制可能什么都不做）；`create_task` 的异常若无内部兜底会变成 "Task exception was never retrieved"。
- 修复：`start_refresh` 返回 `bool`；已有任务在跑时记 `_pending_force`，当前任务结束自动补跑；`add_done_callback` 记录异常。
- 是否已改：**是**（`pool.py:583-620`；`endpoints/proxy.py:35-42`）

### M-11 槽位延迟缓存把「失败」也缓存 20s；时间戳在探测前取
- 文件行号：`pool.py:779-796`
- 问题：失败值缓存 20s → 已恢复的槽位在开抢瞬间仍被当成死的；`now` 在 await 前取，TTL 少算一次往返。
- 修复：只缓存成功值；失败即 `pop`；时间戳改为探测结束后取；新增 single-flight 抵消「失败不缓存」带来的重复探针成本。
- 是否已改：**是**（`pool.py:985-1027`）

### M-12 `_db_slots()` 只信 DB 的 `slot_port`，与 manager 实际槽位表可能漂移
- 文件行号：`pool.py:641-662`
- 问题：sing-box 重启后 `manager._slots` 按传入 nodes 顺序重建；DB 若因刷新中断/修复半途/人工改库与之不一致，`ensure_card_proxy` 会返回**指向错误槽位**的 URL → 浏览器 ERR_CONNECTION_RESET，且把健康节点误标死。
- 修复：`manager.running` 时以 `manager.slots()` 的 `index→port` 为准覆盖；DB 中 `slot_index` 不在当前槽位表的条目直接跳过。
- 是否已改：**是**（`pool.py:797-830`）

### M-13 配置写入非原子 + 日志文件无上限
- 文件行号：`manager.py:265-268`、`270`
- 问题：`write_text` 非原子（写一半崩溃毁掉旧配置）；`sing-box.log` 以 `ab` 永久追加，长期运行撑满磁盘。
- 修复：临时文件 + `os.replace`（并入 C-02）；`_open_log()` 在打开前 >20MiB 则 `os.replace` 成 `.log.1`。
- 是否已改：**是**（`manager.py:319-380`）

### M-14 `/admin/proxy/status` 回显未净化的订阅内容
- 文件行号：`pool.py:1136-1161`、`1159`；`endpoints/proxy.py:20-22`、`67-84`
- 问题：`config_json`（凭据）**未**出现在响应中（`ProxyNodeItem` 无该字段，符合模型注释）；但 `node_name` 来自订阅 fragment（未净化前可含控制字符/超长）与 `last_error`（可能含上游异常文本）。前端是构建产物，若原样 `innerHTML` 渲染即存储型 XSS 面。
- 修复：解析层控制字符清洗 + 长度截断（H-01）；`last_error` 出口统一 `_safe_text()`。前端渲染需确认 → **PL-10**。
- 是否已改：**是**（后端侧）

---

## Low

### LO-01 `test_port` 在 `__init__` 时由 settings 计算一次
- `manager.py:46`：运行期改 settings（测试/热更）不生效。建议改 property。未改（测试可注入，收益低）。

### LO-02 解析失败完全静默
- `parser.py:186-197`：`except Exception: continue` 无计数/日志。已加 `logger.debug("订阅中有 %d 条节点无法解析，已跳过")`，并在超上限时 `logger.warning`。**已改**

### LO-03 `decode_subscription` 对明文订阅靠巧合
- `parser.py:24-34`：`base64.b64decode` 会**静默忽略**非字母表字符，明文订阅可能被解成乱码，只有乱码里恰好含 `://` 才误判成功。已改为「先判 `b"://" in raw` → 直接明文」。**已改**

### LO-04 `_pick_slot` 在全槽位满载时回退到「最快槽位」
- `pool.py:1120-1122`：`available = [...] or slots` —— 超过 `proxy_max_tasks_per_slot` 也在所不惜。属设计取舍（宁可超载也不让客户拿不到出口，代价是 IP 限频风险）。**保留**，回归脚本已覆盖「有空位时优先空闲槽位」。

### LO-05 `/admin/proxy/refresh` 恒回 `started=True`
- `endpoints/proxy.py:35-40`：已用 `start_refresh()` 返回值区分「已开始 / 已排队」，`started` 字段语义不变（表示刷新已在进行）。**已改**

### LO-06 `ProxySlot.proxy_url` 硬编码 `127.0.0.1`
- `manager.py:34-35`：若把 `proxy_gateway_listen` 改成 `0.0.0.0`，会暴露未鉴权混合代理端口（探针仍走 127.0.0.1 可用）。建议在 config 里加 validator → **PL-07**。未改

---

## Info

- **I-01 `config_json` 未被接口明文返回**（已核实 `endpoints/proxy.py` 全文件）：`/nodes` 用 `ProxyNodeItem`（无该字段）；`/status` 只出槽位元信息。建议 Lead 顺手确认 `admin.py` 的卡密/节点导出接口（不在本范围）。
- **I-02 订阅源被视为可信配置**：`parser` 不限制 `server` 为公网地址，恶意订阅可把出口指向 `127.0.0.1`/内网（配置型 SSRF）。属「订阅方即管理员」的信任假设，保留并记录。
- **I-03 `insecure=1` 会关闭 TLS 校验**（`parser.py:67/87/117` 原行号）：客户端兼容现实，非本服务缺陷；记录为「恶意订阅可借此 MITM」。
- **I-04 外部依赖硬编码**：`manager.py:469` `http://ip-api.com/json/`（明文 HTTP、第三方，泄露本机出口 IP）；`settings.proxy_test_target_url` 指向腾讯接口。建议换成自有回显服务（需 config 项）。
- **I-05 `proxy_min_healthy` 是死配置**：`config.py:234` 定义但全仓无引用（选择逻辑只用 `proxy_max_slots`/`proxy_slot_max_latency_ms`）→ **PL-08**。

---

## 需 Lead 处理（跨文件 / 契约 / 配置）

| 编号 | 事项 | 涉及文件 | 建议 |
| --- | --- | --- | --- |
| PL-01 | 出口优选锁粒度：`_optimize_lock` 仍覆盖「读计数→决策→绑定」，其中探测已并发化，但**首个**账号仍需在锁内等一次探针（≤3s）。彻底方案：锁外快照探测 + 锁内重算计数 | `pool.py`（重构，本次未做） | 若压测显示开抢前排队仍 >1s，再按「锁外探测 + 锁内重算」重写 `prepare_card_proxy` |
| PL-02 | 订阅中消失节点的 GC：本次只标 `healthy=False` 不删行 | `pool.py` + 可能的迁移 | 现状足够；若要 GC 需加 `last_seen_at` 列（DB 迁移，`app/db/init_db.py`） |
| PL-03 | `_session_imminent()` 在存在 `status="running"` 残留作业时永久阻止刷新（M-03） | `pool.py` + `purchase_job` 状态机 | 推荐在作业层加心跳超时（`updated_at` 超 N 分钟视为 stale），由 Lead 在 job 层修 |
| PL-04 | Clash API 未设 `secret`（M-07） | `manager.py` + `config.py` | 新增 `proxy_clash_secret: str = ""`，写入配置并在所有 `/proxies` 请求带 `Authorization: Bearer`。需改 `config.py`（不属我） |
| PL-05 | 生成配置的**目录**权限：代码已设 0700/0600（POSIX），容器/宿主 shared volume 的实际 ACL 需运维确认；Windows 上 POSIX 位无效 | 部署 | 部署清单加 `chmod 700 data/singbox && chmod 600 data/singbox/config.json`；Windows 部署需确认 ACL |
| PL-06 | 跨 worker 共享 `data/singbox/config.json` 使 `_kill_orphan_singbox` 可能杀掉同机其他 worker 的 sing-box（H-06 残余） | `manager.py` + 部署 | 建议配置路径带 `worker_id`（`data/singbox/{worker_id}/config.json`）。会改变现有文件路径，需您批准 |
| PL-07 | `proxy_gateway_listen` 若为 `0.0.0.0` 会暴露未鉴权混合代理端口（LO-06） | `config.py` | 加 validator 强制回环地址（跨文件，未动） |
| PL-08 | `proxy_min_healthy` 死配置（I-05） | `config.py` | 删除，或在选槽时按它保底（`selected` 不足则拒绝启动抢购） |
| PL-09 | 订阅拉取上限目前是内置常量（8MiB / 90s，H-02） | `config.py` | 如需可调：`proxy_subscription_max_bytes: int = 8388608`、`proxy_fetch_budget_seconds: float = 90.0` |
| PL-10 | 前端是否原样渲染 `node_name`（M-14 存储型 XSS 面） | `front_dist/`（构建产物） | 需前端确认；后端已做控制字符清洗 + 128 字符截断 |

**契约影响说明**（均已核对，HTTP/DB 契约未变）：
- 路由与请求/响应字段、`ProxyStatusResponse.manager` 结构、`ProxyNodeItem` 字段、DB 列语义均未变。
- 内部签名变化（仅本范围内调用）：`SingBoxManager.switch_slot -> bool`、`ProxyPool.start_refresh -> bool`、
  `repair_slots(..., from_refresh=False, budget_seconds=None)`；外部调用方（`scheduler.py`、`main.py`、`admin.py`）
  只使用 `repair_slots()` 默认参数与忽略 `start_refresh` 返回值，**无需改动**。
- `repair_slots` 在「正在刷新」时可能返回额外键 `skipped`（外部均用 `.get`，`/repair` 已据此给出提示）。

---

## 验证输出

### 1) 编译
```bash
cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe -m compileall -q app
```
```
compileall exit=0
```

### 2) 导入与签名冒烟（确认模块级代码与路由未破）
```bash
./.venv/Scripts/python.exe -c "import app.services.proxy.pool, app.services.proxy.manager, app.services.proxy.parser, app.api.v1.endpoints.proxy; ..."
```
```
imports OK
pool.repair_slots signature: (self, max_try_per_slot: int = 8, from_refresh: bool = False, budget_seconds: float | None = None) -> dict[str, int]
manager.switch_slot signature: (self, slot_index: int, node) -> bool
pool.start_refresh signature: (self, force: bool = False) -> bool
routes: ['/admin/proxy/status', '/admin/proxy/refresh', '/admin/proxy/repair', '/admin/proxy/nodes']
```

### 3) 离线回归脚本（全部不联网、不起 sing-box、不占端口）

`audit/repro_c_parser.py` — 订阅解析健壮性（H-01 / LO-03）
```
PASS  明文订阅按行解析
PASS  标准 base64 订阅
PASS  urlsafe base64 订阅（无 padding）
PASS  明文优先于 base64（不被误解码）
PASS  畸形节点被丢弃: 端口越界(70000) / 端口为 0 / host 含空格 / host 含换行注入 / host 为空 / 缺少端口
PASS  合法 hysteria2 通过
PASS  name 截断到 128
PASS  name 无控制字符
PASS  vmess 畸形载荷不炸且被丢弃: not-base64 / JSON 非对象 / 端口越界 / 缺 host
PASS  合法 vmess 通过
PASS  vmess ps 名称被截断
PASS  节点数受上限约束（=500）
PASS  同节点去重
PASS  tag 稳定可复现 / 只含安全字符
PASS  outbound 可 JSON 序列化
RESULT: ALL PASS
```

`audit/repro_c_config.py` — 配置生成注入面 + 落盘权限 + 端口校验（C-02 / M-08 / M-13）
```
PASS  _valid_nodes 过滤非法 tag（含引号/大括号/换行/路径穿越/超长/空串）
PASS  _valid_nodes 过滤被污染的 config_json（type=direct / 空 server / 端口越界 / 非 JSON / 非 dict）
PASS  注入串保持为字符串值
PASS  配置里 log.level 未被改写
PASS  配置里 route.rules 结构完好
PASS  注入串没有新增顶层键
PASS  重新解析后配置仍合法 JSON
PASS  无合法节点时抛错
PASS  配置文件已写出 / 内容是合法 JSON / 无残留临时文件 / 重复写入覆盖成功
      config.json mode = 0o666 (platform=win32)   ← Windows 只映射只读位
      SKIP  POSIX 权限位断言（Windows 下 chmod 只映射只读位）
PASS  端口越界被拦截
PASS  端口重复被拦截
RESULT: ALL PASS
```

`audit/repro_c_slots.py` — 脱敏 / 订阅上限 / 探测合并 / 槽位分配（C-01 / C-03 / H-02 / H-07 / M-11 / M-12）
```
PASS  订阅 URL 脱敏去 token
PASS  userinfo 也被脱敏
PASS  只保留合法 http(s) 订阅（file:// / http:/// / ftp:// 被丢弃）
PASS  异常文本清洗：去控制字符 + 截断
PASS  订阅体超限被拒绝
PASS  正常订阅体可读取
PASS  并发探测合并为一次探针（6 并发 → probes=1）
PASS  结果一致 / 缓存命中不再探针
PASS  失败结果不写入缓存（会重测，probes=2）
PASS  _pick_slot 优先选未占满的槽位
PASS  _db_slots 端口以 manager 为准且跳过不存在的槽位
PASS  _probe_timeout 不超过全局体检超时
PASS  ensure_card_proxy 与 prepare_card_proxy 共用同一把分配锁
PASS  repair_slots 全程持修复锁
RESULT: ALL PASS
```

`audit/repro_c_guard.py` — 刷新守卫 + 体检异常隔离（H-04 / H-08）
```
      guard_seconds=180 start_guard=420
PASS  距开抢 300s 判为临近（取两个守卫的最大值）      ← 旧逻辑 180s 会放行刷新
PASS  距开抢 5000s 不判临近
PASS  单节点 test_node 异常不中断 refresh（tested=3）
PASS  refresh 未记录失败
PASS  异常节点被标为不健康、其余健康
PASS  槽位只绑定到健康节点
PASS  槽位端口来自 manager 槽位表
RESULT: ALL PASS
```

### 4) 红/绿证据（用 `git show HEAD:` 加载修复前版本，不动工作区）

`audit/repro_c_redgreen.py` — 先证明旧代码确实有缺陷（红），再证明新代码已修复（绿）：
```
PASS  红：修复前接受 vmess 非法端口 70000（会写进 sing-box 配置）
PASS  绿：修复后丢弃 vmess 非法端口 70000
PASS  红：修复前接受 vmess 非法端口 -1
PASS  绿：修复后丢弃 vmess 非法端口 -1
PASS  红：修复前接受含空格的 host（exa mple.com）
PASS  绿：修复后丢弃含空格的 host
PASS  红：修复前 name 含 CR/LF
PASS  绿：修复后 name 无控制字符
PASS  红：修复前把含引号/大括号的 tag 写进配置
PASS  绿：修复后 _valid_nodes 过滤该 tag
PASS  绿：修复后无合法节点时抛错
PASS  红：修复前 manager 无 _write_config（无 0600/原子写）
PASS  绿：修复后 manager 有 _write_config
PASS  红：修复前无 _kill_orphan_async（同步阻塞事件循环）
PASS  绿：修复后存在 _kill_orphan_async
RESULT: ALL PASS（红/绿均符合预期）
```
> 顺带修正一处判断：`anytls/hysteria2/tuic` 的 `port` 其实由 `urlparse.port` 兜住了范围（越界抛 `ValueError` → 节点被丢弃），
> 真正无边界的是 **vmess** 的 `int(obj.get("port") or 0)`。H-01 的描述已按此校准。

### 5) 改动范围
```
 app/api/v1/endpoints/proxy.py |  12 +-
 app/services/proxy/manager.py | 266 +++++++++++++++---
 app/services/proxy/parser.py  | 176 ++++++++++---
 app/services/proxy/pool.py    | 586 ++++++++++++++++++++++++++++++------------
 4 files changed, 802 insertions(+), 238 deletions(-)
```
未改动：`app/schemas/proxy.py`、`app/models/proxy_node.py`、`app/core/**`、`app/db/**`、其他服务与 `front_dist/`。
未执行 `git commit` / `git push`（`git log -1` 仍是 `8471e54 feat: publish serverhub application`）。

