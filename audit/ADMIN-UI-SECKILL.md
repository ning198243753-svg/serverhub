# 管理后台：抢购参数面板 + 参考项目参数对照

## 1. 面板在哪、怎么用

入口：**管理后台 → 左侧「抢购参数」**（`/admin/seckill`）
接口：`GET/PATCH /api/v1/admin/seckill/config`、`POST /admin/seckill/reset`

页面结构：
- **顶部摘要**：当前通道（HTTP/浏览器）、每场张数、`runtime.json` 路径
- **快速套用**：两个预设按钮（见 §3），点一下把值填进表单，再点保存才生效
- **分组卡片**：6 组共 43 项，每行带「key + 中文说明 + 范围/单位 + 当前来源（在线设置 / 环境默认）」
- **保存**：只提交**改动过的键**；后端整批校验，任一项越界/类型不符 → 整批拒绝并回显原因
- **恢复默认**：清空在线覆盖（保留抢购通道），回落 `.env` 的值
- 改动过的行会高亮；生效边界是**下一个抢购任务**（一轮齐射开头读到的局部变量不会中途变）

前端实现：
- 页面 `src/views/admin/SeckillView.vue`（Vue 3 `<script setup>` + scoped style，无新依赖）
- 路由 `src/router/index.ts` → `admin/seckill`
- 导航 `src/layouts/AdminLayout.vue` → 「抢购参数」
- API 封装 `src/api/endpoints.ts` → `fetchSeckillConfig / updateSeckillConfig / resetSeckillConfig`
- 顺手修了 `src/api/client.ts` 的错误显示：后端校验失败的 `detail` 是对象
  （`{message, problems}`），原来会被拼成 `[object Object]`，现在优先取 `message`/首条 `problems`

### 前端源码在哪、怎么重新构建

**注意：前端源码不在 serverhub 仓库里。** 它在本机另一个工作目录：

```
E:\project\server-purchase\front        # Vue 3 + Vite + TS（package.json name=front）
```

构建与发布：

```bash
cd /e/project/server-purchase/front
npm run build-only                      # 只跑 vite（约 1.5s）
npx vue-tsc --build --force             # 类型检查（可选，本次 0 error）
rm -rf /e/project/serverhub-audit/front_dist
cp -r dist /e/project/serverhub-audit/front_dist
# 然后用 audit/deploy_phone_update.sh 部署（打包里要包含 front_dist）
```

serverhub 仓库里提交的是**构建产物** `front_dist/`（后端按单端口托管），因此每次改前端都要
重新构建并把 `front_dist/` 一起提交，否则手机上的 UI 不会变。

## 2. 参考项目参数对照（`E:\project\tencent-server-seckill`）

那个项目 2026-10-09 10:00 场**真实成单**，日志 `seckill.log` 原文关键行：

```
09:59:56.146  预热连接...
09:59:57.655    #0 code=1101001 msg=抱歉，秒杀尚未开始
09:59:57.655    预热完成 (结果: 未到时间，正常)
10:00:02.364  开始抢购：并发=10，间隔=20ms，持续=10s
10:00:07.502  下单成功  订单号: 20261009894182436667731
10:00:07.502  抢购结束: 40 次请求, 5.1s, 成功
```

它当天的对时记录是 **-5327ms / -5656ms**（用 HTTP `Date` 头 ×7 取中位数），也就是说
那台机器的本地时钟比腾讯快 5 秒多。把日志时间换算到**服务端时间**后：

| 事件 | 本地时间 | 换算服务端时间 | 相对 T0 |
| --- | --- | --- | --- |
| 预热请求 #0（被拒 1101001） | 09:59:57.655 | ≈ 09:59:52.3 | −7.7s |
| 开始抢购 | 10:00:02.364 | ≈ 09:59:57.0 | **−3.0s**（正好等于 `ADVANCE_MS=-3000`） |
| 下单成功 | 10:00:07.502 | ≈ 10:00:02.2 | **+2.2s** |
| 结束 | 10:00:07.502 | — | 共 40 次请求 / 5.1s |

参数对照：

| 项 | 参考项目 | 我们（当前线上） | 说明 |
| --- | --- | --- | --- |
| 发射方式 | 浏览器页面内 `fetch()`（同源、真实指纹） | HTTP（`mode=http`） | 参考项目也是"浏览器内 JS"，和我们 `TencentClient.rapid_purchase` 同类 |
| 并发 | **10** | HTTP 单卡 1 / 共享闸 3 | 它单账号单 IP 打到 10；我们 5 张卡共用一条出口，必须共用闸 |
| 间隔 | **20ms** | HTTP 300ms | 参考项目靠"密集齐射"覆盖不确定性 |
| 持续 | **10s** | 12s | 基本一致 |
| 提前量 | **−3000ms（提前 3 秒开打）** | 浏览器 800ms / HTTP 自适应 | **最大差异**：它不追求精确落点，用 3 秒提前量覆盖时钟误差 |
| 预热 | T0−10s 建连 + T0−2.3s 打一发探针 | 浏览器通道 T0−10s `_warmup()` | 一致 |
| 对时 | HTTP `Date` 头 ×7 中位数 | NTP 多源 + `Date` 兜底 | 一致（它偏差 5 秒都能成单，说明不必纠结毫秒） |
| 出口 | 单 IP | 单 IP | 一致 |

### 从这次成功里能学到的三件事

1. **它赢在"覆盖"而不是"精准"**：提前 3 秒起打、连打 10 秒，最终成单发生在 T0+2.2s。
   说明那场库存至少撑了 2 秒 —— 在这种情况下，把请求撒在 T0 前后几秒内比"精确打一发"更稳。
2. **5 秒的时钟偏差也能成**：因为提前 3 秒 + 持续 10 秒的窗口把误差吃掉了。
   我们这台机器的对时误差中位 −668ms，比它小一个数量级，所以窗口覆盖足够。
3. **单 IP + 高并发能成一次，但不代表可复制**：它 40 次请求 5.1s（≈7.8 req/s，并发 10 却
   这么慢）说明大量请求在排队/被限。我们 5 张卡共用一条出口，如果照搬并发 10，5×10=50 并发
   必然触发 408 惩罚，反而全灭。

## 3. 两个预设（页面上的按钮）

### 预设 A：参考成功参数（浏览器内 JS）
```json
{"purchase_mode":"browser","seckill_fanout_enabled":false,
 "seckill_concurrency":10,"seckill_round_interval_ms":20,
 "seckill_duration":10,"seckill_advance_ms":3000,"seckill_abort_on_success":true}
```
= 完全复刻参考项目：页面内 JS、并发 10、间隔 20ms、提前 3 秒起打、持续 10 秒。
**代价**：会把 Chromium 拉起来（每 context ≈860MB，实测登录期 25% 会话异常率），
且 `seckill_fanout_enabled=false` 时请求由页面发出，单出口无分散。

### 预设 B：单 IP 保守（HTTP）
```json
{"purchase_mode":"http","seckill_http_max_inflight_direct":3,
 "seckill_http_start_concurrency":1,"seckill_http_concurrency":1,
 "seckill_http_burst_concurrency":1,"seckill_http_interval_ms":300,
 "seckill_http_adaptive_advance":true,"seckill_abort_on_success":true,
 "seckill_duration":12}
```
= 当前线上这套（已下发并生效）：共享闸 3 在途、单卡并发 1、间隔 300ms、持续 12s。

### 什么时候用哪个

| 场景 | 建议 |
| --- | --- |
| 常规、要成功率、能接受"可能被识别为脚本"（实测这条边上没有指纹校验） | **预设 B（HTTP）** |
| 怀疑被风控/出现非限频类失败（403、挑战页、空响应） | **预设 A**（页面内 JS，最像真人） |
| 想复刻那次成功 | 预设 A；若 5 张卡同场，把 `seckill_concurrency` 降到 3~4 再试 |

## 4. 本次上线记录

- 前端：新增 `SeckillView.vue` + 路由 + 导航 + 3 个 API 封装 + 错误显示修正
- 构建：`npm run build-only` → `vue-tsc --build` 0 error → 产物 17 个 chunk（含
  `SeckillView-BG0JDS28.js` 6.5KB）→ 覆盖 `serverhub/front_dist/`
- 部署：2026-11-28 00:16 第四次原地更新（备份 `app.bak.20261128-001657`）
- 验收（公网 + 设备内）：

```
GET  /                        -> 200，index-iq0BBBxF.js（新构建）
GET  /assets/SeckillView-BG0JDS28.js -> 200，6584 bytes
GET  /admin/seckill           -> 200 text/html（SPA 路由）
GET  /admin/seckill/config    -> 200，43 键 / 43 schema / 6 组
当前生效：mode=http batch=5 direct_cap=3 conc=1 burst=1 interval=300
          browser: adv=800 conc=6 interval=20 dur=12   headers_patch=True
```
