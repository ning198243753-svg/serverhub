from typing import Literal

from pydantic import BaseModel, Field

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
