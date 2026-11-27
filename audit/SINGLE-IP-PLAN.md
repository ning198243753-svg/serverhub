# 单 IP 出口 + 5 张卡密：可行性与风控评估

> 前提：没有多 IP 出口（`proxy_nodes` 为空、`PROXY_ENABLED=false`），5 张卡密全部从
> 本机公网 IP 出去；通道用 HTTP（`purchase_mode=http`，也是手机当前配置）。

## 1. 先说结论

| 问题 | 回答 |
| --- | --- |
| 5 张卡密只用服务器/手机单 IP，可行吗？ | **可行，但不能按现在的默认参数直接上**。原来的"按出口限流"在**没有代理时会整个失效**（见 §2），5 个任务各自动放开并发 = 互相把对方打进 408。本次已修，改完按 §3 的表配就行。 |
| HTTP 比浏览器更容易被风控吗？ | **本质上更容易（TLS/JS 指纹），但在本项目当前这条 API 边上，实际风险低**：`do-goods` 是纯 JSON 接口，实测过用 Python httpx 带合法 Cookie+CSRF 就能拿到 200/400 业务响应，没有出 JS 挑战页；历史失败原因是限频而不是风控。本次又把请求头补成 Chrome 形状，把"明显不是浏览器"这一档风险消掉。剩下无法消除的是 TLS 指纹。 |
| 那还该不该用浏览器？ | 只有当你要"看起来完全像真人"、且能接受浏览器栈 25% 的会话级异常率时才用。默认建议仍是 HTTP 主 + 浏览器兜底。 |

## 2. 关键发现：无代理时"按 IP 限流"是失效的（已修）

`_SlotInflight.acquire(proxy)` 原实现第一行是：

```python
limit = settings.seckill_http_max_inflight_per_slot
if not proxy or limit <= 0:
    return None          # ← 没有代理就直接不限流
```

也就是说：**你现在的部署（无代理）里，`seckill_http_max_inflight_per_slot=6` 从来没生效过。**
5 张卡各自从 1 并发 AIMD 往上爬，爬到的每一个"没被限频的响应"都可能是别的卡刚被
408 打掉之前抢到的，然后 5 张卡一起把同一个 IP 推进惩罚态（408 按 IP 判，持续数分钟）。

已修（`tencent.py` `_SlotInflight`）：无代理时用 `("direct", loop)` 作为共享键，
上限由新参数 `seckill_http_max_inflight_direct`（默认 4，0=不限）控制。
回归 `audit/repro_direct_egress.py` 10 项全绿，含"12 个并发任务实测峰值 ≤ 上限"。

## 3. 5 张卡 + 单 IP 的推荐参数

全部可以在线改（`PATCH /api/v1/admin/seckill/config`），不用重启：

| 参数 | 建议值 | 理由 |
| --- | --- | --- |
| `seckill_http_max_inflight_direct` | **3**（5 张卡时）/ 4（默认） | 5 张卡共用一条出口，在途超过 4 就容易被判限频；这是唯一能保护"别人的卡不被打死"的闸 |
| `seckill_http_start_concurrency` | 1 | 窗口内从 1 起，靠 AIMD 往上摸 |
| `seckill_http_burst_concurrency` | **1** | 单卡突发上限；5 张卡 × 8 突发 = 40 发同时出，409 都不用等，直接 408 |
| `seckill_http_concurrency` | **1** | 单卡稳态并发。设 2 会让快的那张卡霸占共享闸里的 2 个名额，靠后的卡饿死 |
| `seckill_http_interval_ms` | **300**（默认 120 偏激进） | 单卡发起间隔；5 卡共用一条出口时，节奏放慢比并发拉高更能保住额度 |
| `seckill_http_adaptive_advance` | true | 按实测 RTT 推提前量，别用固定 800ms |
| `seckill_http_max_backoff_ms` | 2000 | 命中 408/1100205 就真停，不要空转烧额度 |
| `seckill_abort_on_success` | true | 首单成功立刻收手，避免重复下单 |
| `seckill_duration` | 12 | 窗口就 12s，再长没意义且更可能吃惩罚 |
| `purchase_batch_size` | 5（保持不变） | 你要的"每场 5 张" |

**这套值已经下发到手机**（`data/runtime.json` 的 `seckill` 段），当前生效值：

```
purchase_mode=http            purchase_batch_size=5
seckill_http_max_inflight_direct=3   seckill_http_start_concurrency=1
seckill_http_concurrency=1           seckill_http_burst_concurrency=1
seckill_http_interval_ms=300
```

回退：`POST /api/v1/admin/seckill/reset?include_purchase_mode=false`（保留通道设置）。

一键下发（改完下一轮任务生效，所以**开抢前几分钟**做）：

```bash
curl -X PATCH https://svr.moon7.us.ci/api/v1/admin/seckill/config \
  -H "X-Admin-Token: $TOKEN" -H "Content-Type: application/json" \
  -d '{"values":{
        "seckill_http_max_inflight_direct":3,
        "seckill_http_start_concurrency":1,
        "seckill_http_burst_concurrency":1,
        "seckill_http_concurrency":1,
        "seckill_http_interval_ms":300,
        "seckill_http_adaptive_advance":true,
        "seckill_abort_on_success":true,
        "seckill_duration":12}}'
```

### 为什么"少而准"比"多而猛"更划算

单 IP 场景下限制你的不是带宽也不是 CPU，而是**同 IP 的限频惩罚**：
一旦被判 408/1100205，后面几秒到几分钟基本全废。所以：

- 5 张卡同时猛打 → 一起被罚 → 5 张全输；
- 5 张卡低并发、错峰（共享闸会自然把它们排开）、节拍放慢 → 每张卡在 T0 附近还能
  有 3~6 发是"干净"的，只要其中一发落在闸门内就能成单。

也就是说：**单 IP 能不能成，取决于"第一发是否落在 T0 之后几十毫秒内"**（这部分我们
已经把到点误差压到 ~1ms 量级，并且时钟偏差会打进日志），而不是取决于总发数。

## 4. 风控：HTTP 到底危险在哪，危险到什么程度

### 4.1 浏览器能看到而 httpx 天然没有的东西

| 维度 | 浏览器（页面内 fetch） | Python httpx | 能否补齐 |
| --- | --- | --- | --- |
| 请求头（sec-ch-ua / accept-language / priority / accept） | 有 | 原来没有 → **本次已补** | ✅ 可补（默认开启，`seckill_http_browser_headers`） |
| Cookie / CSRF | 自动维护 | 被动使用缓存 token | ⚠️ 部分（有 T0 前探测 + 提前改道） |
| HTTP/2 帧指纹 | 真实 | 现在是 HTTP/1.1（`http2=False`） | ❌ 需换 h2 库且指纹仍不同 |
| TLS 指纹（JA3/JA4、cipher 顺序、扩展） | Chrome | OpenSSL 默认 | ❌ 无法真正对齐（除非上 curl-impersonate 这类方案） |
| JS 执行 / 行为特征（鼠标、时区、canvas） | 有 | 无 | ❌ |

所以「HTTP 更容易被识别为非浏览器」在技术上是成立的，**但它只有在上游真的开启
指纹校验时才会转化成失败**。

### 4.2 本项目的实际情况（有证据的那部分）

- `do-goods` / `check-available` / `get-vip-info` 都是 `act-api.cloud.tencent.com`
  的纯 JSON 接口，不是页面；历史失败记录是 **408 / 1100205（限频）**，不是 403 挑战页。
- 现有的登录态定时检测（`probe_login_auth`）也是**纯 HTTP** 打的同一族接口，长期在跑，
  没有出现过"被风控拦截"的日志类别。
- 唯一一次真实外呼证据（审计期 D 组的 selftest 意外打到线上）返回的是 **HTTP 400 业务
  错误**，不是挑战/验证码页。

结论：**当前这条边上没有指纹校验**，限制是速率与账号资质。风险点在于"上游哪天加上"，
这属于不可控项；真到那天，浏览器通道也会因为同 IP 速率问题一起死，不是换通道能救的。

### 4.3 如果就是担心风控，怎么取舍

| 方案 | 风控面 | 稳定性面 | 适合 |
| --- | --- | --- | --- |
| **HTTP（推荐，本次默认）** | 头部已对齐；TLS 仍非浏览器 | 无 Chromium 依赖、失败可三分支归因 | 日常主力 |
| **浏览器 + 齐射（代码里的 `mode=browser` + fanout）** | 页面真发请求时最像真人 | 但要先把浏览器拉起来（p90 870ms），且 fanout 实际还是 httpx | 只在怀疑被风控时临时切 |
| **浏览器内 JS 发射（`fanout_enabled=false`）** | 最像真人（同源、真实 TLS、真实头） | 25% 会话级异常、860MB/context、单 IP 无分散 | 小批量、可接受失败率时 |

我的建议：**先用 HTTP 打一两个真场次**，把日志里的三行（`抢购通道:`、`到点开抢…实际偏差`、
`时间偏移`）和返回码收集起来。如果出现 403/挑战页/空响应这类"非限频"失败，再切浏览器模式；
如果一直是 408/1100205，那是速率问题，切通道没用，应该降并发/减卡数/加出口。

## 5. 单 IP 的硬上限（要有心理预期）

- **一场 5 张卡**：可以，但要按 §3 配。
- **一场 8~10 张卡单 IP**：不建议。执行侧并发上限本来就压不住同 IP 的限频，
  建议把 `purchase_batch_size` 降到 3，让批次把卡分到不同场次。
- **多场连打**：408 惩罚会持续数分钟，10:00 场被打进惩罚态，15:00 场开抢时可能还没恢复
  —— 这也是"每场 5 张"之外需要考虑的节奏问题。
- 什么时候必须上多 IP：单场超过 5 张、或连续场次都要打、或实测 408 比例 > 30% 时。

## 6. 本次改动清单

| 文件 | 改动 |
| --- | --- |
| `app/services/tencent.py` | `_SlotInflight` 支持无代理（`direct` 键）共享限流；`_http_purchase_headers` 补 Chrome 头；`check_goods_available` 复用同一套头 |
| `app/core/config.py` | 新增 `seckill_http_max_inflight_direct=4`、`seckill_http_browser_headers=true` |
| `app/services/runtime_config.py` | 两个新键进白名单（并发组 / 行为组），在线可调 |
| `audit/repro_direct_egress.py` | 10 项回归（限流上限、逃生阀、loop 隔离、代理/直连分离、头部一致性） |
