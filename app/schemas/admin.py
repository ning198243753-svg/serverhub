from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import LocalDatetime
from app.schemas.key import CARD_KEY_PATTERN

SESSION_TIME_PATTERN = r"^\d{4}-\d{2}-\d{2} (10:00|15:00)$"

Region = Literal["北京", "上海", "广州"]
OrderStatus = Literal["待完成", "失败", "待支付", "已支付"]
KeyStatus = Literal["未使用", "已使用"]


class AdminKeyBase(BaseModel):
    key_status: KeyStatus = Field(default="未使用", description="卡密状态")
    login_status: Literal[1, 0] | None = Field(
        default=None, description="登录信息：1 正常 / 0 不正常"
    )
    session_time: str | None = Field(
        default=None,
        pattern=SESSION_TIME_PATTERN,
        description="参与场次：YYYY-MM-DD 10:00 / 15:00",
        examples=["2025-05-20 10:00"],
    )
    region: Region | None = Field(default=None, description="地域")
    order_status: OrderStatus | None = Field(default=None, description="订单状态")


class AdminKeyCreate(AdminKeyBase):
    key: str | None = Field(
        default=None,
        pattern=CARD_KEY_PATTERN,
        description="卡密编号；留空则由后端自动生成",
    )


class AdminKeyBatchCreate(BaseModel):
    """批量生成未使用卡密"""

    count: int = Field(default=10, ge=1, le=100, description="生成数量")
    login_status: Literal[1, 0] | None = Field(default=None)
    session_time: str | None = Field(default=None, pattern=SESSION_TIME_PATTERN)
    region: Region | None = Field(default=None)
    order_status: OrderStatus | None = Field(default=None)


class AdminKeyUpdate(BaseModel):
    key_status: KeyStatus | None = None
    login_status: Literal[1, 0] | None = None
    session_time: str | None = Field(default=None, pattern=SESSION_TIME_PATTERN)
    region: Region | None = None
    order_status: OrderStatus | None = None


class AdminKeyItem(BaseModel):
    id: int
    key: str
    key_status: KeyStatus
    login_status: Literal[1, 0] | None
    session_time: str | None
    region: Region | None
    order_status: OrderStatus | None
    has_login_state: bool = False
    login_state_expires_at: LocalDatetime | None = None
    login_checked_at: LocalDatetime | None = None
    login_invalid_at: LocalDatetime | None = None
    login_check_count: int = 0
    login_valid_seconds: int | None = None
    proxy_node_id: int | None = None
    proxy_slot: int | None = None
    proxy_exit_ip: str | None = None
    proxy_assigned_at: LocalDatetime | None = None
    purchase_started_at: LocalDatetime | None = None
    order_no: str | None = None
    big_deal_no: str | None = None
    order_created_at: LocalDatetime | None = None
    order_paid_at: LocalDatetime | None = None
    last_error: str | None = None
    # ---- 排队批次（F 期增量：全部带默认值，旧前端忽略即可）----
    # 该卡密当前排队任务被排进的场次与批次号（"YYYY-MM-DD HH:MM" 本地语义）
    batch_no: int | None = Field(default=None, description="本场次内的批次号")
    batch_session: str | None = Field(default=None, description="被排进的场次")
    heartbeat_at: str | None = Field(
        default=None, description="执行心跳（本地时间 ISO）"
    )
    queue_position: int | None = Field(
        default=None, description="在整个排队队列中的位次（1 起）"
    )
    created_at: LocalDatetime
    updated_at: LocalDatetime | None = None


class AdminKeyListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[AdminKeyItem]


class AdminKeyLogsResponse(BaseModel):
    key: str
    status: str
    message: str = ""
    logs: list[str] = Field(default_factory=list)
    order_status: OrderStatus | None = None
    order_no: str | None = None
    big_deal_no: str | None = None
    order_created_at: LocalDatetime | None = None
    order_paid_at: LocalDatetime | None = None
    last_error: str | None = None
    login_state_expires_at: LocalDatetime | None = None
    login_checked_at: LocalDatetime | None = None
    login_invalid_at: LocalDatetime | None = None
    login_check_count: int = 0
    login_valid_seconds: int | None = None
    purchase_started_at: LocalDatetime | None = None


class AdminLoginCheckResponse(BaseModel):
    key: str | None = None
    valid: bool | None = None
    message: str = ""
    checked_at: LocalDatetime | None = None
    valid_for_seconds: int | None = None
    login_status: Literal[1, 0] | None = None
    login_state_expires_at: LocalDatetime | None = None
    login_check_count: int = 0


class BatchLoginCheckItem(BaseModel):
    key: str
    valid: bool | None = None
    message: str = ""
    valid_for_seconds: int | None = None
    skipped: bool = False


class BatchLoginCheckStartResponse(BaseModel):
    job_id: str
    status: str
    total: int
    message: str


class BatchLoginCheckStatusResponse(BaseModel):
    job_id: str | None = None
    status: str = "idle"
    total: int = 0
    checked: int = 0
    valid_count: int = 0
    invalid_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    message: str = ""
    started_at: LocalDatetime | None = None
    finished_at: LocalDatetime | None = None
    results: list[BatchLoginCheckItem] = Field(default_factory=list)


class SingleCheckRequest(BaseModel):
    key: str = Field(min_length=1, max_length=64, description="卡密编号")


class CheckStatusResponse(BaseModel):
    login_check_enabled: bool
    login_check_interval_seconds: int
    pending_total: int
    login_normal: int
    login_abnormal: int
    last_batch: BatchLoginCheckStatusResponse | None = None


class AdminLogItem(BaseModel):
    id: int
    level: str
    category: str
    action: str
    card_key: str | None = None
    message: str
    detail: str | None = None
    created_at: LocalDatetime


class AdminLogListResponse(BaseModel):
    total: int
    page: int
    page_size: int
    items: list[AdminLogItem]


class AdminQueueCard(BaseModel):
    """批次总览里的一张卡密。"""

    key: str
    job_id: int
    region: str | None = None
    status: str = "queued"


class AdminQueueBatch(BaseModel):
    """一个场次里的一个批次（默认每批 = purchase_batch_size 张）。"""

    batch_no: int = 1
    count: int = 0
    cards: list[AdminQueueCard] = Field(default_factory=list)
    ready_at: str | None = Field(
        default=None, description="该批允许开抢的本地时间（YYYY-MM-DD HH:MM:SS）"
    )


class AdminQueueSession(BaseModel):
    session: str
    batches: list[AdminQueueBatch] = Field(default_factory=list)


class AdminQueueBatchesResponse(BaseModel):
    """「场次 → 批次 → 卡密」总览（只读，运维视角）。"""

    batch_size: int
    capacity_per_session: int
    sessions: list[AdminQueueSession] = Field(default_factory=list)
    # 还没有分批信息的排队任务（升级前的老任务 / 名额不足等后续场次的）
    unassigned: list[AdminQueueCard] = Field(default_factory=list)


class AdminStatsResponse(BaseModel):
    total: int
    key_unused: int
    key_used: int
    login_normal: int
    login_abnormal: int
    order_pending: int
    order_paying: int
    order_paid: int
    order_failed: int
    by_region: dict[str, int]


# ---- G 期：抢购参数在线可调（/admin/seckill/config）----
# 全部为新增模型，不改动既有响应结构。
TunableKind = Literal["int", "float", "bool", "str"]


class AdminSeckillTunableSchema(BaseModel):
    """一个可在线调整参数的白名单声明。"""

    key: str = Field(description="Settings 字段名")
    kind: TunableKind = Field(description="取值类型：int/float/bool/str")
    group: str = Field(description="分组：通道与批量/并发/时序/齐射/退避/行为")
    doc: str = Field(description="中文说明")
    unit: str = Field(default="", description="单位（毫秒/秒/次…）")
    min: float | int | None = Field(default=None, description="闭区间下限（布尔类为空）")
    max: float | int | None = Field(default=None, description="闭区间上限（布尔类为空）")
    choices: list[str] | None = Field(
        default=None, description="枚举取值（仅字符串类有）"
    )


class AdminSeckillConfigUpdate(BaseModel):
    """PATCH body：一次提交一组键值；任何一个非法则整批拒绝。"""

    values: dict[str, Any] = Field(
        description="键（Settings 字段名）→ 新值",
        examples=[{"seckill_http_concurrency": 4, "seckill_abort_on_success": False}],
    )


class AdminSeckillConfigResponse(BaseModel):
    """当前生效值 / 默认值 / 白名单 / 来源 / 文件路径。"""

    model_config = ConfigDict(populate_by_name=True)

    values: dict[str, Any] = Field(default_factory=dict, description="当前生效值")
    defaults: dict[str, Any] = Field(default_factory=dict, description="env/默认值")
    schema_: list[AdminSeckillTunableSchema] = Field(
        default_factory=list, alias="schema", description="白名单声明"
    )
    source: dict[str, str] = Field(
        default_factory=dict, description="每个键的来源：runtime / env"
    )
    path: str = Field(default="", description="运行时配置文件路径")
