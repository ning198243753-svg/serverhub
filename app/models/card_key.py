from datetime import datetime, timezone

try:
    from datetime import UTC
except ImportError:
    UTC = timezone.utc  # noqa: UP017

from sqlalchemy import DateTime, Integer, String, Text, TypeDecorator
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base
from app.services.secretbox import decrypt_text, encrypt_text


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class EncryptedText(TypeDecorator):
    """透明加解密的文本列；未配置 key 时退化为明文。"""

    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):  # noqa: ANN001
        return encrypt_text(value)

    def process_result_value(self, value, dialect):  # noqa: ANN001
        return decrypt_text(value)


class CardKey(Base):
    """卡密任务表（单表承载二维码、登录态与订单信息）"""

    __tablename__ = "card_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )

    # 卡密状态：未使用 / 已使用
    key_status: Mapped[str] = mapped_column(
        String(16), default="未使用", nullable=False, index=True
    )

    # 业务信息（未使用时为 NULL）
    login_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    session_time: Mapped[str | None] = mapped_column(String(32), nullable=True)
    region: Mapped[str | None] = mapped_column(String(32), nullable=True)
    order_status: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # 二维码：payload 为二维码内容，image 为缓存的 Base64 PNG
    qr_payload: Mapped[str | None] = mapped_column(String(512), nullable=True)
    qr_image: Mapped[str | None] = mapped_column(Text, nullable=True)
    qr_updated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # 登录态：Playwright storage_state JSON（cookies + origins）
    login_state: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    # 页面动态生成的 x-csrf-token，抢购/HTTP 校验需要，随登录态一起更新
    login_csrf_token: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    login_state_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    login_state_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    login_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    login_invalid_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    login_check_count: Mapped[int] = mapped_column(
        Integer, default=0, nullable=False
    )
    login_valid_seconds: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )

    # 代理出口绑定（扫码登录前分配，抢购复用同一出口）
    proxy_node_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proxy_slot: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proxy_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    proxy_exit_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proxy_assigned_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )

    # 抢购任务
    purchase_started_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )

    # 订单结果
    order_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    big_deal_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    order_created_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    order_paid_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    @property
    def has_login_state(self) -> bool:
        return bool(self.login_state)
