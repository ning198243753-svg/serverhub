# G 期：抢购参数在线可调（白名单 + 校验 + 热应用）— 说明与验证

> 目标：抢购参数在管理后台**在线调整、立即生效**，不用改 `.env`、不用重启。
> 仓库：`E:\project\serverhub-audit`（FastAPI + Pydantic Settings + SQLite）。
> 本次只改 3 个既有文件 + 新建 2 个文件，**没有** commit / push，**没有**碰手机、端口、requirements.txt。

---

## 1. 改了什么（可追溯到行号）

| 文件 | 改动 | 关键位置 |
| --- | --- | --- |
| `app/services/runtime_config.py` | 重写为「白名单 + 校验 + 原子持久化 + 热应用」；保留原有 `purchase_mode` 全部对外函数 | 白名单 `_WHITELIST:111`、`TUNABLES:306`、`ConfigValidationError:309`、基线 `_BASELINE:339`、类型校验 `_coerce:362`、整批校验 `_validate_batch:394`、文件解析 `_parse_dict:415`、读 `_read_raw:436` / `_read_text:460`、应用 `_apply_overrides:477`、原子写 `_write_file:487`、提交 `_commit:520`、缓存读 `_load:539`、`values:579`、`describe:588`、`purchase_mode:600`、`snapshot:609`、`reload:623`、`update_values:636`、`set_purchase_mode:668`、`reset:681` |
| `app/api/v1/endpoints/admin.py` | **仅增量**：新增 `seckill_router:66`、`GET /config:756`、`PATCH /config:766`、`POST /reset:796`、并表 `router.routes.extend:819`。原有路由/字段/顺序一律未动 | 见左 |
| `app/schemas/admin.py` | 新增 3 个响应/入参模型 + `TunableKind:242`（`AdminSeckillTunableSchema:245`、`AdminSeckillConfigUpdate:260`、`AdminSeckillConfigResponse:269`）。全部带默认值，不改既有模型 | 见左 |
| `audit/repro_seckill_config.py` | 新建：52 项离线回归（临时目录 + 临时 SQLite，不联网、不占端口） | 全文 520 行 |
| `audit/findings-G-tunables.md` | 本文件 | — |

`git status` 证据（**没有**出现禁止文件）：

```
 M app/api/v1/endpoints/admin.py
 M app/schemas/admin.py
 M app/services/runtime_config.py
?? audit/repro_seckill_config.py
?? audit/findings-G-tunables.md
```

---

## 2. 设计：为什么不用 `.env`

沿用已有 `purchase_mode` 开关的三条机制，只是把「一个开关」扩成「一张白名单」：

1. **白名单**（`_WHITELIST:111` → `TUNABLES:306`）：`admin_token`、`database_url`、`login_state_key`、各种 URL 都**不在**表里，
   所以从这个端点**不可能**改到口令 / DB / 外部地址。控制器只查表，查不到就整批 400。
2. **存储**（`data/runtime.json`，路径 `settings.runtime_config_path`）：

   ```json
   {
     "purchase_mode": "http",
     "seckill": {
       "seckill_http_concurrency": 4,
       "seckill_abort_on_success": false
     }
   }
   ```

   `purchase_mode` 仍在**顶层老位置** —— 旧文件、旧前端、仓库里其它进程照旧读得到；
   新参数收在独立 `"seckill"` 子对象里，与老键互不影响（老文件只有 `purchase_mode` 也能正常读）。
3. **生效**：`setattr(settings, key, value)`（`_apply_overrides:477`）。`tencent.py` / `purchase_manager.py` /
   `purchase_queue.py` 都是**调用时**读 `settings.*`，所以写完下一次调用立刻用新值。

多 worker：缓存带文件指纹 `(st_mtime_ns, st_size)`（`_stamp:354`），任何进程改文件后下一次读取自动失效，
重新 `_parse_dict` + `_apply_overrides`。写用 `临时文件 + fsync + os.replace`（`_write_file:487`），
读者永远看不到半截 JSON；空覆盖时删文件（`_commit:520`），`runtime.json` 不存在 == 没有任何覆盖。

### 「立即生效」的准确边界（重要，别误读）

- **改了就对下一次读取生效**：`purchase_mode`、`purchase_max_concurrency`、`purchase_batch_size`
  这类在任务/队列入口读的参数，下一个排队任务即按新值跑。
- **正在跑的那一轮不变**：`tencent.py:544-546` 在进入一轮齐射时读 `seckill_http_concurrency / seckill_duration /
  seckill_http_interval_ms` 到局部变量，本轮已开始的请求组不会中途改变并发；**下一轮**才生效。
- **本场已开打不会重排**：`purchase_manager.py:420/565/603/999/1084/1098/1157` 同理，都是「进入该步骤时读」。
  所以「在线调参」的正确用法是：**在开抢前几分钟调好**；窗口内微调只会影响下一轮，不会破坏已发出的请求。

---

## 3. 白名单：41 个键 / 6 个分组

| 分组 | 数量 | 键 |
| --- | --- | --- |
| 通道与批量 | 4 | `purchase_mode`(str, browser/http)、`purchase_batch_size`、`purchase_batches_per_session`、`purchase_batch_wave_gap_seconds` |
| 并发 | 7 | `purchase_max_concurrency`、`purchase_browser_max_concurrency`、`seckill_concurrency`、`seckill_http_concurrency`、`seckill_http_burst_concurrency`、`seckill_http_start_concurrency`、`seckill_http_max_inflight_per_slot` |
| 时序 | 8 | `seckill_advance_ms`、`seckill_http_advance_ms`、`seckill_http_advance_margin_ms`、`seckill_landing_margin_ms`、`seckill_duration`、`seckill_round_interval_ms`、`seckill_http_interval_ms`、`seckill_http_adaptive_advance` |
| 齐射 | 13 | `seckill_fanout_enabled`、`seckill_fanout_per_slot`、`seckill_fanout_max_per_slot`、`seckill_fanout_wave_gap_ms`、`seckill_fanout_slow_gap_ms`、`seckill_fanout_per_slot_advance`、`seckill_fanout_one_way_ratio`、`seckill_fanout_advance_min_ms`、`seckill_fanout_advance_max_ms`、`seckill_fanout_rtt_samples`、`seckill_fanout_late_step_ms`、`seckill_fanout_late_max_ms`、`seckill_fanout_fail_streak_limit` |
| 退避 | 6 | `seckill_throttle_backoff_ms`、`seckill_throttle_max_backoff_ms`、`seckill_http_max_backoff_ms`、`seckill_http_ramp_step`、`seckill_fanout_congestion_backoff_ms`、`seckill_fanout_congestion_max_backoff_ms` |
| 行为 | 3 | `seckill_abort_on_success`、`seckill_qualification_gate`、`seckill_fanout_late_recover` |

- 比例类 `seckill_fanout_one_way_ratio` 限 **0.2 ~ 0.8**；布尔类不给 min/max。
- `seckill_fanout_enabled` 在需求里出现两次，表里只有一条（`齐射`）。
- 白名单建表时校验键名确实存在于 `Settings`（`_build_whitelist:286`），写错字段名会在启动时打 error 日志并跳过，
  而不是运行到 `setattr` 才崩。

### 类型规则（实现与断言一致）

| kind | 接受 | 拒绝 |
| --- | --- | --- |
| `int` | JSON 整数 `4` | `"4"`、`3.5`、`true/false`（**不静默取整/转型**：填 3.5 不会变成 3，直接报错） |
| `float` | 整数或小数 `0.42`、`1`（存 float） | `true/false`、`"0.42"` |
| `bool` | JSON `true` / `false` | `1` / `0` / `"true"`（防止把数量误填进开关） |
| `str` | 字符串且在 `choices` 内 | 其它（`purchase_mode` 只收 `browser` / `http`） |

范围一律**闭区间**，越界报错文案带单位，例如 `seckill_http_concurrency: 不能大于 64并发`。
**整批原子**：一次提交 3 个键，其中 1 个非法 → 3 个都不生效，`settings` 与文件都不变（`_validate_batch:394` 先全量校验再落盘）。

---

## 4. 端点契约（`app/api/v1/endpoints/admin.py:756-819`）

前缀按 `admin.py` 既有写法（`APIRouter(prefix="/admin/seckill", dependencies=[Depends(require_admin)])`），
和文件里的 `queue_router`（`/admin/queue`）互不影响。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/v1/admin/seckill/config` | 生效值 / 默认值 / 白名单 / 来源 / 文件路径 |
| `PATCH` | `/api/v1/admin/seckill/config` | body `{"values": {...}}`；非法值整批 400 |
| `POST` | `/api/v1/admin/seckill/reset` | 清空覆盖，回到 env/默认值（`?include_purchase_mode=false` 可保留通道） |

### 真实响应（截断示例，`values`/`defaults`/`source` 只留前 4 键）

```json
{
  "values": {
    "purchase_mode": "browser",
    "purchase_batch_size": 5,
    "purchase_batches_per_session": 1,
    "purchase_batch_wave_gap_seconds": 60
  },
  "defaults": { "purchase_mode": "browser", "purchase_batch_size": 5, "...": "..." },
  "source": { "purchase_mode": "env", "purchase_batch_size": "env", "...": "..." },
  "path": "…/data/runtime.json",
  "schema": [
    {"key": "purchase_mode", "kind": "str", "group": "通道与批量",
     "doc": "抢购通道：browser=浏览器通道，http=纯接口通道", "unit": "",
     "min": null, "max": null, "choices": ["browser", "http"]},
    {"key": "purchase_batch_size", "kind": "int", "group": "通道与批量",
     "doc": "每个场次最多执行多少张卡密（同批次）", "unit": "张",
     "min": 1, "max": 50, "choices": null},
    {"key": "seckill_fanout_one_way_ratio", "kind": "float", "group": "齐射",
     "doc": "往返延迟里单程占比（公网对称取 0.5，跨境/窄上行按实测下调）", "unit": "",
     "min": 0.2, "max": 0.8, "choices": null}
  ]
}
```

### 真实请求示例

```bash
# 一次调两个参数（立即生效）
curl -X PATCH http://127.0.0.1:8000/api/v1/admin/seckill/config \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"values": {"seckill_http_concurrency": 4, "seckill_abort_on_success": false}}'
# → 200；落盘内容：
# {
#   "seckill": {
#     "seckill_abort_on_success": false,
#     "seckill_http_concurrency": 4
#   }
# }

# 越界 → 整批 400（半批不生效）
curl -X PATCH ... -d '{"values": {"seckill_http_concurrency": 99}}'
# → 400 {"detail": {"message": "参数校验失败（1 项）：seckill_http_concurrency: 不能大于 64并发",
#                   "problems": {"seckill_http_concurrency": "不能大于 64并发"}}}

# 恢复默认（所有键回 env/默认值；文件删除）
curl -X POST "http://127.0.0.1:8000/api/v1/admin/seckill/reset" -H "X-Admin-Token: $ADMIN_TOKEN"
# → 200，values.seckill_http_concurrency == 3（= .env 默认），runtime.json 已删除
```

路由实际挂载（`app.openapi()` 实测，无重复、既有 27 条 admin 路由一条不少）：

```
/api/v1/admin/seckill/config ['get', 'patch']
/api/v1/admin/seckill/reset  ['post']
DUPES: []
```

---

## 5. 回归脚本 `audit/repro_seckill_config.py`（52 项）

离线：`tempfile.mkdtemp()` 里放 `runtime.json` 与 SQLite，`RUNTIME_CONFIG_PATH` 指向临时文件，**绝不碰仓库 `data/`**；
不联网、不占端口、不启动 scheduler / purchase worker。

| 需求条目 | 覆盖的断言 |
| --- | --- |
| 1 白名单外键 | 1.1–1.8：`seckill_advance_ms_x` / `admin_token` / `database_url` / `tencent_do_goods_url` / `login_state_key` / `purchase_mode_x` 全部拒绝；HTTP 层 `admin_token` → 400 且口令未变 |
| 2 越界无部分生效 | 2.1–2.4：3 键提交其中 1 个越界 → 错误指向具体键、另 2 个 settings 不变、文件字节不变；HTTP 同样 400 |
| 3 类型错误 | 3.1–3.9：`"5"`/`3.5`/`true`→int、`1`/`"true"`→bool、比例 0.9/0.1 越界、`purchase_mode=ftp`；`0.5` 合法且落盘为 float |
| 4 合法写入 | 4.1–4.7：返回值、`runtime.json` 的 `seckill` 子对象、`settings.*` 立即等于新值、`GET values` 一致、`source`=runtime/env、`defaults` 未被污染、`path` 指向实际文件 |
| 5 重启语义 | 5.1–5.2 清模缓存 + `reload()`；5.3–5.4 **真·多进程**：子进程写入 → 本进程下一次读取自动应用 |
| 6 外部改文件 | 6.1 直接改 `runtime.json` → 指纹失效自动应用；6.2 塞非法值 → 回退默认、不崩 |
| 7 并发写 | 7.1 读者线程全程未读到半截 JSON；7.2 8 个键并发写无丢失更新 |
| 8 purchase_mode 旧行为 | 8.1–8.4：`set_purchase_mode` / `purchase_mode` / `purchase_http_first` 一致、顶层老位置仍在、未知通道仍拒绝、只有 `purchase_mode` 的老文件仍能读且覆盖清空 |
| 9 reset | 9.1–9.5：写入后偏离默认 → `reset()` 后 `values` 逐键 == `defaults`、`settings` 逐键 == `defaults`、文件不再有覆盖、HTTP reset 一致 |
| 10 端点契约 | 10.1–10.7：401 鉴权、白名单键齐全、`values/defaults/schema/source/path` 齐全、schema 7 字段齐、比例 0.2~0.8 且布尔无 min/max、6 个分组齐、PATCH 200 |

### 真实输出（末尾）

```
总计 52 项，PASS 52，FAIL 0
```

---

## 6. 验证（5 条命令的真实输出）

```text
$ cd /e/project/serverhub-audit
$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe -m compileall -q app && echo COMPILE_OK
COMPILE_OK

$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_seckill_config.py
…
--- 10. 端点契约 ---
[PASS] 10.4 schema 每项含 key/kind/group/doc/min/max/unit 且覆盖全部键 — schema=41 values=41
[PASS] 10.5 比例类限 0.2~0.8，布尔类无 min/max — ratio=0.2~0.8 flag=bool
[PASS] 10.6 分组覆盖 通道与批量/并发/时序/齐射/退避/行为 — ['并发', '时序', '行为', '退避', '通道与批量', '齐射']
[PASS] 10.7 PATCH 合法值 200 且返回新值 — 200
============================================================
总计 52 项，PASS 52，FAIL 0
（退出码 0）

$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/smoke_api.py
[PASS] 7.1 非 dev 环境空 ADMIN_TOKEN → 管理接口 503（fail-closed）
总计 14 项，PASS 14，FAIL 0
（退出码 0）

$ PYTHONIOENCODING=utf-8 ./.venv/Scripts/python.exe audit/repro_chaos.py
总计 58 项，PASS 58，FAIL 0
（退出码 0）
```

---

## 7. 遗留风险 / 需要你决策的地方

1. **`app/api/v1/router.py` 建议正式 include（改动范围外，我没动）**
   现状：`router.py` 只 include 了 `admin.router` 与 `admin.queue_router`，本次不能改该文件，
   所以我在 `admin.py:819` 用 `router.routes.extend(seckill_router.routes)` 把增量路由并进
   `admin.router.routes`（`include_router` 是按 `route.path` 原样复制，前缀已在 `APIRouter(prefix=...)`
   阶段施加，不会被二次加前缀）。已用 `app.openapi()` 实测路径正确、无重复。
   **建议**：下次允许改 `router.py` 时改成一行显式 include，更直观：
   ```python
   api_router.include_router(admin.seckill_router)
   ```
   然后删掉 `admin.py` 末尾的 `extend`。

2. **`settings.purchase_http_first` 不受运行时开关影响（保持原状）**
   `purchase_mode` 是「虚拟键」：`purchase_mode()` / `purchase_http_first()` 是唯一入口，
   `purchase_manager.py:812/937`、`purchase_queue.py:706` 都走函数读，所以切通道照旧生效。
   但有代码直接读 `settings.purchase_http_first` 的话不会跟随（本仓库目前没有）。
   若你希望「settings 也一致」，可在 `_apply_overrides:477` 里同步
   `setattr(settings, "purchase_http_first", mode == "http")` —— 属于语义变更，**没有擅自做**。

3. **reset 默认连 `purchase_mode` 一起回退**（`reset(include_purchase_mode=True)`）。
   理由：`purchase_mode` 也在白名单里，「恢复默认」应当把所有可在线调整的键恢复原状，不留隐藏状态。
   如果运维只想重置节流参数、保留当前通道，用 `POST /api/v1/admin/seckill/reset?include_purchase_mode=false`。

4. **多 worker 写是「最后写入者胜」**（读-改-写之间没有文件锁）。
   两个运维同时 PATCH **不同键**时，理论上后写的可能覆盖前写（窗口是毫秒级，且只影响被并发提交的那几个键）。
   已做的隔离：写用原子替换（不会半截）、读失败带重试（`_read_text:460`）、非法值忽略并告警。
   **没做**：跨进程文件锁（需要额外依赖或 `msvcrt/fcntl` 平台分支，收益 < 复杂度）。
   建议：参数调整走单人/单入口操作。

5. **Windows 共享冲突**：并发 `os.replace` 与读者争用会短暂 `PermissionError`，
   `_write_file:487` 内做了 50 次 × 10ms 重试，最终仍失败会抛出（不静默丢写）。
   该重试是本轮回归脚本第 7 组压出来的真实问题（首次跑就复现了 `WinError 5`），不是防御性猜测。

6. **前端**：管理后台还没接这个面板。`schema` 字段足以直接驱动表单：
   按 `group` 分区、`unit` 显示后缀、`min/max` 做前端预校验（后端仍会二次校验，前端只是体验）。
   建议 PATCH 后直接用响应里的 `values` 刷新本地状态，不要再 GET 一次。

7. **审计**：PATCH / reset 都写了 `log_event`（`admin.seckill_config_update` / `seckill_config_reset`），
   操作日志会记录改了哪些键；详情里值是字符串化的（`{"seckill_http_concurrency": "4"}`）。

8. **未覆盖**：多 worker 真实多进程同时 PATCH 的竞态只有「子进程写 → 父进程读」这一条（5.3/5.4）；
   两进程同时读-改-写的场景按第 4 条「最后写入者胜」处理。
