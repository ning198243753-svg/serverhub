from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings, loaded from environment variables / .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "server-purchase"
    app_env: str = "dev"
    # 默认关闭：FastAPI 的 debug=True 会把异常堆栈直接回给请求方。
    # 本地开发用 .env 显式打开 DEBUG=true，比「忘配就泄露堆栈」安全。
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    # 业务时区：场次、排队时间都按该时区解析，部署到 UTC 机器也不会错位
    app_timezone: str = "Asia/Shanghai"

    # 管理后台口令；为空表示不启用鉴权（仅 dev 环境放行，见 api/deps.py）
    admin_token: str = ""
    # 公共接口限速（每 IP 每分钟请求数），0 表示关闭
    public_rate_limit_per_minute: int = 120
    # OpenAPI 文档（/docs、/redoc、/openapi.json）。
    # dev 环境总是开启；生产默认关闭，避免把全部接口与参数结构对外公开。
    enable_docs: bool = False

    # 登录态静态加密（Fernet key，可用 python -c "..." 生成）；为空则明文并告警
    login_state_key: str = ""

    # 默认 SQLite；生产可换 postgresql+asyncpg://... / mysql+aiomysql://...
    database_url: str = "sqlite+aiosqlite:///./app.db"
    # SQL echo 会打印每条语句，开发时按需打开即可
    db_echo: bool = False
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000", "http://localhost:5173"]
    )

    # 腾讯云抢购相关
    # 目标活动：上云精选·限时秒杀（轻量 4核4G3M 38元/年）。
    # 注意：这不是双十一大促（double11-202611），两者 activity_id/act_id 完全不同，
    # 打错活动会一直抢不到。
    tencent_activity_url: str = (
        "https://cloud.tencent.com/act/pro/featured-202607"
    )
    tencent_login_url: str = "https://cloud.tencent.com/login"
    tencent_do_goods_url: str = "https://act-api.cloud.tencent.com/dianshi/do-goods"
    tencent_vip_info_url: str = (
        "https://act-api.cloud.tencent.com/user/get-vip-info"
    )
    tencent_order_url: str = "https://console.cloud.tencent.com/expense/deal"

    # 浏览器与抢购参数
    browser_headless: bool = True
    # 最后一个浏览器 context 关闭后，等待这段时间再销毁 Chromium/Playwright。
    # 短宽限期可复用紧邻的扫码/抢购任务；设为 0 即立即销毁。
    # 默认给到 15s：扫码会话在「刷新二维码/切 tab」的瞬间可能出现 context 计数为 0
    # 的空窗，3s 太短，会把正在扫码的浏览器进程直接销毁。
    browser_idle_shutdown_seconds: float = 15.0
    login_qr_timeout: int = 300
    login_max_concurrency: int = 3
    login_queue_timeout: float = 30.0
    login_state_http_check: bool = True  # 先用 HTTP 校验登录态，避免为检测启动浏览器

    # 多 worker
    worker_id: str = "worker-1"
    purchase_worker_enabled: bool = True
    purchase_worker_poll_seconds: float = 1.0
    purchase_queue_batch_size: int = 5
    lease_ttl_seconds: int = 45

    # 登录 worker 转发（API worker 配置）
    login_worker_url: str = ""
    # 多登录 worker：逗号分隔，按卡密哈希粘性路由；优先于 login_worker_url
    login_worker_urls: str = ""
    login_worker_mode: bool = False
    # 浏览器通道开抢瞬间的并发请求数
    seckill_concurrency: int = 8
    seckill_duration: int = 12
    seckill_advance_ms: int = 800
    seckill_round_interval_ms: int = 20
    # 首个成功返回后立即中止本轮其余请求，降低重复下单概率
    seckill_abort_on_success: bool = True
    # 浏览器通道限频退避（实测 2026-11-03：10 并发齐射会把 do-goods 打进 408
    # 惩罚态并持续数分钟，09:59:57 的那一波直接让 10:00:00 正秒全部被拒，
    # 因此命中限频必须真正停下来等待，而不是继续空转烧额度）
    seckill_throttle_backoff_ms: int = 300
    seckill_throttle_max_backoff_ms: int = 1500
    # 首个请求期望「落到服务端」的时刻：开售正秒之后多少毫秒
    seckill_landing_margin_ms: int = 40
    # 多出口齐射：把同一账号的请求分散到全部代理出口（每口只打几发），
    # 因为 408 是按出口 IP 判的硬惩罚，单 IP 打满就等于整场报废。
    seckill_fanout_enabled: bool = True
    # 齐射阶段每个出口打几发
    seckill_fanout_per_slot: int = 3
    # 齐射波次间隔
    seckill_fanout_wave_gap_ms: int = 130
    # 过了齐射阶段后的轮转间隔
    seckill_fanout_slow_gap_ms: int = 500
    # 单个出口整场最多允许发射多少发（防止把一个 IP 打穿）
    seckill_fanout_max_per_slot: int = 8
    # 每个出口按自己的实测延迟单独算提前量。
    # 只用最快出口的延迟去指挥全部出口，会让快出口提前抵达（被判「尚未开始」），
    # 慢出口拖在队尾（吃「系统繁忙」），两头都浪费额度。
    seckill_fanout_per_slot_advance: bool = True
    # 往返延迟里「单程」占多大比例。公网链路基本对称，取 0.5；
    # 跨境/家宽上行窄时单程更接近 0.4，可按实测下调。
    seckill_fanout_one_way_ratio: float = 0.5
    # 单出口提前量的上下限（毫秒）
    seckill_fanout_advance_min_ms: int = 30
    seckill_fanout_advance_max_ms: int = 1500
    # 每个出口测几次往返取中位数（连接已预热，多次采样很便宜）
    seckill_fanout_rtt_samples: int = 3
    # 「系统繁忙」(1100205) 的第十次惩罚：柔性加压，命中越多这个出口歇得越久，
    # 但绝不判死；收到正常响应立刻清零。
    seckill_fanout_congestion_backoff_ms: int = 150
    seckill_fanout_congestion_max_backoff_ms: int = 500
    # 逐出口「迟到修正」：命中 1101001「尚未开始」说明这一发到早了，
    # 该出口下一发就按这个步长往后推，直到落进闸门之后。
    # 1101001 是全场唯一无歧义的到达时刻反馈（1100205 含义模糊，不能反推早晚）。
    seckill_fanout_late_step_ms: int = 25
    seckill_fanout_late_max_ms: int = 400
    # 拿到正常业务响应后是否把迟到修正收回来。
    # 默认关闭：波次是递增排程的，「第 N 波落在闸门后」并不能证明第 N-1 波的
    # 系统性偏差已经修正；回撤只会让下一个出口重新早到，形成震荡。
    # 12 秒窗口内链路 RTT 偏差是稳定的，单向修正才收敛。
    seckill_fanout_late_recover: bool = False
    # 单出口连续传输失败几次就踢掉（隧道已断，继续喂只是烧窗口）
    seckill_fanout_fail_streak_limit: int = 3
    # 开售前商品探测发现 user_available=0 时是否直接放弃本场。
    # 默认 False：开售前额度可能尚未下发，误判代价比白打一轮更大；
    # 打开后按「无资格」直接终止，省掉整场额度。
    seckill_qualification_gate: bool = False
    # 距最近场次不足这么多秒时，禁止再启动代理池刷新：
    # 一次刷新要体检几十个候选（2~3 分钟）并重启 sing-box，
    # 跨过开售时刻就等于自己把出口全打挂。
    proxy_refresh_start_guard_seconds: int = 420
    # 距最近场次在这个秒数以内时，做一次「逐槽实测 + 换掉不通出口」的轻量修复
    # （只切 Clash selector，不重启 sing-box，可安全地放到开抢前几分钟）
    proxy_repair_window_seconds: int = 900
    # 抢购突发走纯 HTTP（不再加载活动页浏览器）；token 失效自动回退浏览器
    purchase_http_first: bool = False
    # HTTP 通道节流参数。
    # 实测：窗口外接口基本不限频（120 req/s 也无 408）；只有秒杀窗口内
    # 才返回「系统访问频率过快」。所以策略是「开抢瞬间小爆发 + 之后降速」，
    # 而不是全程高并发——后者会在开售前把额度烧光。
    # 每账号允许的稳态并发
    seckill_http_concurrency: int = 3
    # 每个出口 IP 同时在途的请求上限（多个账号共用一个 IP 时按 IP 限流）
    seckill_http_max_inflight_per_slot: int = 6
    # 没有代理出口、直接用本机公网 IP 时的共享在途上限。
    # 5 张卡共用一个 IP 时，如果各自放开并发，会互相把对方打进 408 惩罚态
    # （408 是按 IP 判的硬惩罚）。0 表示不限制（不建议）。
    seckill_http_max_inflight_direct: int = 4
    # HTTP 通道是否补齐 Chrome 风格的请求头（sec-ch-ua / accept-language / priority）。
    # 这些头缺了，是「明显不是浏览器」的低成本识别信号；补上不影响任何业务语义。
    seckill_http_browser_headers: bool = True
    # 开抢后每收到一个正常响应就把并发 +N，逐步逼近上限（AIMD 加压步长）
    seckill_http_ramp_step: int = 1
    seckill_http_interval_ms: int = 120
    # 开抢瞬间的并发（流水线模式下只作用于第一波，之后回落到稳态并发）
    seckill_http_burst_concurrency: int = 8
    # 开打时的起始并发：窗口内限频很严，默认从 1 起步再 AIMD 往上加
    seckill_http_start_concurrency: int = 1
    # HTTP 通道提前量：活动通常整点开，太早只会换来「秒杀尚未开始」并烧限频
    seckill_http_advance_ms: int = 800
    # 按实测往返延迟自动推算提前量（advance ≈ 单程 + 余量），比写死值更准
    seckill_http_adaptive_advance: bool = True
    # 自适应提前量的余量与上下限（毫秒）
    seckill_http_advance_margin_ms: int = 200
    seckill_http_advance_min_ms: int = 250
    seckill_http_advance_max_ms: int = 1000
    # 命中限频后的最大退避时长
    seckill_http_max_backoff_ms: int = 2000
    # 未抢到后是否在本场次内自动再试（默认关闭，避免重复下单）
    purchase_auto_retry: bool = False
    purchase_max_retries: int = 1
    purchase_retry_interval_seconds: int = 3

    # 自动抢购调度
    scheduler_enabled: bool = True
    scheduler_interval_seconds: int = 5
    purchase_start_lead_seconds: int = 60
    purchase_window_seconds: int = 600
    # 客户未指定地域时按此下单（REGIONS 支持 北京/上海/广州）
    default_region: str = "北京"
    # 同时抢购的账号数上限（HTTP 通道可开大，纯接口几乎不吃内存）
    # 每场最多同时执行的账号数；调度器按 session_time 统计并顺延超出名额的账号
    purchase_max_concurrency: int = 10

    # ---- 排队分批：每场次只抢排好队的 N 张 ----
    # 每个场次最多执行多少张卡密（同批次）。超出部分按入队顺序顺延到下一场，
    # 前端可看到自己在「哪一场、第几批、本批第几位、前面还有几张」。
    purchase_batch_size: int = 5
    # 同一场次内分几波执行（默认 1 波；>1 时第 k 波按 wave_gap 错峰）
    purchase_batches_per_session: int = 1
    # 同一场次内相邻两波的间隔（秒）；仅 batches_per_session > 1 时生效，
    # 必须小于 purchase_window_seconds，否则后面几波会落在窗口外。
    purchase_batch_wave_gap_seconds: int = 60
    # 分批时向前看多少个场次：排不上的卡密保持「排队中」，等后续场次释放
    purchase_queue_sessions_ahead: int = 24

    # ---- 任务心跳：跨进程判定「任务是否还活着」----
    # 执行中的任务每隔该秒数写一次 heartbeat_at；超过 stale 倍数没心跳
    # 才允许被其它进程回收，避免把仍在跑的任务当僵尸重复执行（重复下单）。
    purchase_heartbeat_interval_seconds: float = 15.0
    # 心跳失效判定 = interval × 该倍数
    purchase_heartbeat_stale_factor: int = 8
    # 浏览器通道每账号一个隔离 context。
    # 10 个活动页 context 实测峰值约 6.0GiB，机器可用内存约 6.2GiB，
    # 会进入 swap；按用户要求设为 10，但 worker 会严格限制每场最多 10 个账号。
    purchase_browser_max_concurrency: int = 10
    # 并发槽位不足时任务会排队；超过这个延迟才轮到就没必要再打了，
    # 直接标记「并发已满，错过开抢」，避免打一轮注定失败的突发。
    purchase_late_start_grace_seconds: int = 30
    purchase_prepare_seconds: int = 30  # 开抢前多少秒才启动浏览器
    session_grace_minutes: int = 2  # 场次开始后多久内仍绑定本场（补抢）
    # 业务时间偏移缓存周期；抢购场景用 30s 降低 T0 漂移
    time_sync_interval_seconds: int = 30

    # 订单生命周期
    order_pay_timeout_seconds: int = 3600  # 待支付超过该时长自动释放卡密；0 表示不处理
    order_expire_check_interval_seconds: int = 60

    # 日志：按天滚动文件，保留 N 天
    log_dir: str = "logs"
    log_retention_days: int = 14
    # 数据库操作日志保留天数（0 表示不清理）。operation_logs 没有保留策略时
    # 会随运行时间无限增长，抢购高峰期每条任务都写日志，增长很快。
    operation_log_retention_days: int = 30

    # 活动配置（可从 JSON 覆盖，便于活动切换）
    activity_config_path: str = "data/activity.json"

    # 运行时开关（管理后台可热切换，优先级高于环境变量）
    runtime_config_path: str = "data/runtime.json"

    # 前端构建产物目录；存在时由后端直接托管 UI（单端口部署）
    front_dist_dir: str = "front_dist"

    # 空库时是否预置演示卡密。默认关闭：演示卡密是固定可猜的 key
    # （KM-2025-UN01-0001 …），在生产库里等于几张谁都能用的通行证。
    seed_demo_keys: bool = False

    # 通知（企业微信/钉钉/通用 webhook），为空则关闭
    notify_webhook_url: str = ""
    notify_webhook_type: str = "generic"  # generic / wecom / dingtalk / serverchan
    notify_events: str = "purchase_success,purchase_fail,login_invalid"

    # 登录态定时检测
    login_check_enabled: bool = True
    login_check_interval_seconds: int = 1800
    login_check_initial_delay_seconds: int = 60
    login_check_concurrency: int = 2
    login_check_batch_size: int = 20
    login_batch_concurrency: int = 2

    # 代理出口池
    proxy_enabled: bool = False
    proxy_required: bool = False
    proxy_subscription_url: str = ""
    proxy_singbox_path: str = "/usr/local/bin/sing-box"
    proxy_data_dir: str = "data/singbox"
    proxy_max_slots: int = 5
    proxy_min_healthy: int = 3
    proxy_health_candidates: int = 30
    # 槽位只收「够快」的节点（抢购窗口内每轮往返越短越好）
    proxy_slot_max_latency_ms: int = 2500
    proxy_check_timeout: float = 15.0
    # 使用槽位前复检连通性；节点失效时自动换槽，避免浏览器连接被重置
    proxy_verify_before_use: bool = True
    proxy_refresh_before_seconds: int = 600
    # 看门狗：定期确认 sing-box 还活着、槽位还在；掉了自动拉起
    proxy_watchdog_interval_seconds: int = 60
    # 临近开抢时不要刷新（刷新会重启 sing-box，中途断流会毁掉抢购）
    proxy_refresh_guard_seconds: int = 180
    # 每个出口 IP 最多承载几个账号（窗口内限频按 IP 算，别堆太多）
    proxy_max_tasks_per_slot: int = 2
    # 开抢前实测各槽位延迟，必要时换到更快的出口
    proxy_optimize_before_purchase: bool = True
    # 需要快多少才值得换槽（0.7 = 快 30% 以上才换）
    proxy_optimize_gain_ratio: float = 0.7
    # 每次最多实测几个候选槽位，控制开抢前的探测耗时
    proxy_optimize_max_candidates: int = 4
    # 单次探测超时要短：多账号同时开抢时，15s 级超时会直接吃掉抢购窗口
    proxy_optimize_probe_timeout: float = 3.0
    # 槽位延迟缓存秒数：10 个账号不必把同样几个槽位重复测一遍
    proxy_optimize_cache_seconds: float = 20.0
    # 整个优化步骤的时间预算，超了就按已有结果决定
    proxy_optimize_budget_seconds: float = 8.0
    proxy_gateway_host: str = "127.0.0.1"
    proxy_gateway_listen: str = "127.0.0.1"
    proxy_clash_port: int = 19090
    proxy_slot_base_port: int = 21001
    proxy_test_target_url: str = (
        "https://act-api.cloud.tencent.com/user/get-vip-info"
    )

    @property
    def is_dev(self) -> bool:
        return self.app_env.lower() in {"dev", "development", "local"}

    def runtime_warnings(self) -> list[str]:
        """启动时检查「配置之间」的一致性。

        这些组合配错不会报错，只会让任务注定失败，实战里很难发现：
        - `window < late_grace`：排队任务被误判「场次已结束」
        - `lead < prepare`：还没到准备时间就已经允许领取
        - 每场容量 > 执行并发：后面的卡密永远等不到名额
        - 波次间隔 × 波数 ≥ 窗口：第 2 波起落在抢购窗口外
        """
        problems: list[str] = []

        if self.purchase_window_seconds < self.purchase_late_start_grace_seconds:
            problems.append(
                f"PURCHASE_WINDOW_SECONDS({self.purchase_window_seconds}) "
                f"< PURCHASE_LATE_START_GRACE_SECONDS"
                f"({self.purchase_late_start_grace_seconds})："
                "排队任务会被误判「场次已结束」"
            )
        if self.purchase_start_lead_seconds < self.purchase_prepare_seconds:
            problems.append(
                f"PURCHASE_START_LEAD_SECONDS({self.purchase_start_lead_seconds}) "
                f"< PURCHASE_PREPARE_SECONDS({self.purchase_prepare_seconds})："
                "任务会被提前领取、空等浏览器启动"
            )

        capacity = max(1, self.purchase_batch_size) * max(
            1, self.purchase_batches_per_session
        )
        if capacity > max(1, self.purchase_max_concurrency):
            problems.append(
                f"每场容量({capacity} = batch_size × batches_per_session) "
                f"> PURCHASE_MAX_CONCURRENCY({self.purchase_max_concurrency})："
                "同一场次里靠后的卡密抢不到执行名额"
            )
        if self.purchase_batches_per_session > 1:
            span = max(0, self.purchase_batch_wave_gap_seconds) * (
                self.purchase_batches_per_session - 1
            )
            if span >= self.purchase_window_seconds:
                problems.append(
                    f"波次间隔×波数({span}s) ≥ PURCHASE_WINDOW_SECONDS"
                    f"({self.purchase_window_seconds}s)：第 2 波起落在抢购窗口外"
                )
        if self.purchase_queue_batch_size_invalid():
            problems.append("PURCHASE_BATCH_SIZE 必须 ≥ 1")

        return problems

    def purchase_queue_batch_size_invalid(self) -> bool:
        return self.purchase_batch_size < 1


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
