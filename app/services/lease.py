"""基于数据库的多 worker 领导选举租约。"""

import os
from datetime import timedelta

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.card_key import utcnow
from app.models.worker_lease import WorkerLease


def worker_id() -> str:
    return f"{settings.worker_id}-{os.getpid()}"


async def acquire(name: str, ttl_seconds: int | None = None) -> bool:
    me = worker_id()
    ttl = ttl_seconds or settings.lease_ttl_seconds
    now = utcnow()
    expires = now + timedelta(seconds=ttl)

    async with SessionLocal() as db:
        try:
            db.add(WorkerLease(name=name, worker_id=me, expires_at=expires))
            await db.commit()
        except IntegrityError:
            await db.rollback()

        result = await db.execute(
            update(WorkerLease)
            .where(
                WorkerLease.name == name,
                (WorkerLease.expires_at < now) | (WorkerLease.worker_id == me),
            )
            .values(worker_id=me, expires_at=expires, updated_at=now)
        )
        await db.commit()
        return result.rowcount == 1


async def release(name: str) -> None:
    async with SessionLocal() as db:
        await db.execute(
            update(WorkerLease)
            .where(WorkerLease.name == name, WorkerLease.worker_id == worker_id())
            .values(expires_at=utcnow())
        )
        await db.commit()
