from typing import Literal

from pydantic import BaseModel, Field

# 卡密格式：KM-YYYY-XXXX-XXXX（大写字母/数字，段长 2~8）
CARD_KEY_PATTERN = r"^KM-\d{4}-[A-Z0-9]{2,8}-[A-Z0-9]{4,8}$"


class CardKeyQueryRequest(BaseModel):
    """前端输入卡密查询请求体"""

    key: str = Field(
        ...,
        min_length=8,
        max_length=32,
        description="卡密编号，格式 KM-YYYY-XXXX-XXXX",
        examples=["KM-2025-SH01-8888"],
    )


class CardKeyInfoResponse(BaseModel):
    """后端返回卡密信息契约响应体"""

    key: str = Field(description="卡密编号")
    qr_code_image: str = Field(description="后端生成的二维码图片 Base64 Data URL")

    # 卡密状态：未使用 / 已使用
    key_status: Literal["未使用", "已使用"] = Field(
        description="卡密状态",
        examples=["已使用"],
    )

    # 4 项契约字段；未使用卡密尚未绑定信息，返回 null
    login_status: Literal[1, 0] | None = Field(
        description="登录信息：1(正常) / 0(不正常)；未使用时为 null",
        examples=[1],
    )
    session_time: str | None = Field(
        description="参与场次：'YYYY-MM-DD 10:00' / '15:00'；未使用时为 null",
        examples=["2025-05-20 10:00"],
    )
    region: Literal["北京", "上海", "广州"] | None = Field(
        description="地域：北京 / 上海 / 广州；未使用时为 null",
        examples=["上海"],
    )
    order_status: Literal["待完成", "失败", "待支付", "已支付"] | None = Field(
        description="订单状态：待完成 / 失败 / 待支付 / 已支付；未使用时为 null",
        examples=["待完成"],
    )
    pay_url: str | None = Field(
        default=None,
        description="订单待支付时的腾讯云支付/订单页地址",
    )
    fail_reason: str | None = Field(
        default=None,
        description="上次失败原因（如服务端拒绝下单的具体说明）",
    )


class CardKeyRegionUpdate(BaseModel):
    region: Literal["北京", "上海", "广州"] = Field(description="选择的地域")


class LoginStartResponse(BaseModel):
    key: str
    status: str = Field(description="starting / waiting_qr / logged_in")
    qr_code_image: str | None = Field(default=None, description="登录二维码 Base64")
    expires_in: int = Field(default=0, description="二维码有效期（秒）")
    message: str = ""


class LoginStatusResponse(BaseModel):
    key: str
    status: str = Field(description="idle / waiting_qr / logged_in / expired / failed")
    login_status: Literal[1, 0] | None = None
    qr_code_image: str | None = None
    message: str = ""


class PurchaseStartResponse(BaseModel):
    key: str
    status: str = Field(description="queued / running / success / failed")
    message: str = ""
    scheduled_for: str | None = Field(
        default=None,
        description="排队任务的开抢时间（服务器本地时间），为空表示立即执行",
    )
    # 排队分批信息（新增字段，旧前端忽略即可）
    batch_no: int | None = Field(default=None, description="本场次内的批次号（1 起）")
    batch_size: int | None = Field(default=None, description="每批执行多少张卡密")
    batch_session: str | None = Field(
        default=None, description="该批所属场次 'YYYY-MM-DD HH:MM'"
    )
    queue_position: int | None = Field(default=None, description="全局排队位次（1 起）")
    queue_ahead: int | None = Field(default=None, description="前面还有多少张在排队")


class PurchaseStatusResponse(BaseModel):
    key: str
    status: str = Field(description="idle / queued / running / success / failed")
    message: str = ""
    order_status: str | None = None
    order_no: str | None = None
    big_deal_no: str | None = None
    pay_url: str | None = None
    scheduled_for: str | None = None
    logs: list[str] = Field(default_factory=list)
    # 排队分批信息（新增字段，旧前端忽略即可）
    batch_no: int | None = Field(default=None, description="本场次内的批次号（1 起）")
    batch_size: int | None = Field(default=None, description="每批执行多少张卡密")
    batch_session: str | None = Field(
        default=None, description="该批所属场次 'YYYY-MM-DD HH:MM'"
    )
    queue_position: int | None = Field(default=None, description="全局排队位次（1 起）")
    queue_ahead: int | None = Field(default=None, description="前面还有多少张在排队")
    in_batch_position: int | None = Field(
        default=None, description="在本批内的位次（1 起）"
    )
