from datetime import datetime

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.session import Base
from app.models.card_key import utcnow


class PurchaseJob(Base):
    """数据库抢购任务队列，供多 worker 原子领取。"""

    __tablename__ = "purchase_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    card_key: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="queued", index=True, nullable=False
    )
    worker_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lease_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    active_key: Mapped[str | None] = mapped_column(
        String(64), unique=True, nullable=True
    )
    session_time: Mapped[str | None] = mapped_column(String(32), nullable=True)
    region: Mapped[str | None] = mapped_column(String(32), nullable=True)
    proxy_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # 允许开抢的 UTC 时间；为空表示立即可执行
    not_before: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, index=True
    )

    message: Mapped[str] = mapped_column(Text, default="排队中", nullable=False)
    order_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    order_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    big_deal_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, nullable=False, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
