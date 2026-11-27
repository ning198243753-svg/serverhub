"""待完成卡密的批量登录态检测任务。"""

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.card_key import CardKey, utcnow
from app.services import login_checker
from app.services.audit import log_event

logger = logging.getLogger(__name__)


@dataclass
class BatchCheckJob:
    job_id: str
    status: str = "queued"  # queued / running / success / failed
    total: int = 0
    checked: int = 0
    valid_count: int = 0
    invalid_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    message: str = "排队中"
    results: list[dict] = field(default_factory=list)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    task: asyncio.Task | None = None


_jobs: dict[str, BatchCheckJob] = {}
_current: BatchCheckJob | None = None
# 两个管理员同时点「批量检测」时，检查-创建之间没有 await 也可能被另一个请求
# 插进来（await 点在 start_batch_check 内部），因此用锁串行化创建过程
_start_lock = asyncio.Lock()

# 历史批量检测任务只保留最近若干个，避免长期运行时内存增长
MAX_HISTORY_JOBS = 5


def get_job(job_id: str | None = None) -> BatchCheckJob | None:
    if job_id:
        return _jobs.get(job_id)
    return _current


async def start_batch_check() -> BatchCheckJob:
    global _current
    async with _start_lock:
        if _current is not None and _current.status in {"queued", "running"}:
            return _current

        job = BatchCheckJob(job_id=uuid.uuid4().hex)
        async with SessionLocal() as db:
            job.total = (
                await db.execute(
                    select(func.count())
                    .select_from(CardKey)
                    .where(CardKey.order_status == "待完成")
                )
            ).scalar_one()
        _jobs[job.job_id] = job
        _current = job
        # 原来的写法只保留最后 5 个，但 `_current` 可能正好被淘汰掉，
        # 导致前端轮询 `/batch/status` 查不到正在跑的任务。这里显式豁免。
        for old_id in list(_jobs):
            if len(_jobs) <= MAX_HISTORY_JOBS:
                break
            if old_id == job.job_id:
                continue
            if _jobs[old_id].status not in {"queued", "running"}:
                _jobs.pop(old_id, None)
        await log_event(
            "check",
            "check_batch_start",
            f"开始批量检测 {job.total} 张待完成卡密",
            detail={"job_id": job.job_id, "total": job.total},
        )
        job.task = asyncio.create_task(_run(job))
        return job


async def _run(job: BatchCheckJob) -> None:
    job.status = "running"
    job.started_at = utcnow()
    job.message = "正在读取待完成卡密"

    async with SessionLocal() as db:
        cards = (
            await db.execute(
                select(CardKey.id, CardKey.key, CardKey.login_state)
                .where(CardKey.order_status == "待完成")
                .order_by(CardKey.id.asc())
            )
        ).all()

    job.total = len(cards)
    if not cards:
        job.status = "success"
        job.message = "没有待完成的卡密"
        job.finished_at = utcnow()
        return

    job.message = f"开始检测 {job.total} 张卡密"
    semaphore = asyncio.Semaphore(max(1, settings.login_batch_concurrency))

    async def worker(card_id: int, key: str, login_state: str | None) -> None:
        async with semaphore:
            if not login_state:
                result = {
                    "valid": None,
                    "message": "未保存登录态",
                    "valid_for_seconds": None,
                    "skipped": True,
                }
                job.skipped_count += 1
            else:
                result = await login_checker.check_card(card_id)
                valid = result.get("valid")
                if valid is True:
                    job.valid_count += 1
                elif valid is False:
                    job.invalid_count += 1
                else:
                    job.error_count += 1

            job.checked += 1
            job.results.append(
                {
                    "key": key,
                    "valid": result.get("valid"),
                    "message": result.get("message", ""),
                    "valid_for_seconds": result.get("valid_for_seconds"),
                    "skipped": bool(result.get("skipped")),
                }
            )
            job.message = (
                f"已检测 {job.checked}/{job.total}，"
                f"有效 {job.valid_count}，失效 {job.invalid_count}"
            )

    try:
        await asyncio.gather(
            *(worker(card_id, key, state) for card_id, key, state in cards),
            return_exceptions=True,
        )
        job.status = "success"
        job.message = (
            f"检测完成：共 {job.total}，有效 {job.valid_count}，"
            f"失效 {job.invalid_count}，跳过 {job.skipped_count}，"
            f"异常 {job.error_count}"
        )
    except asyncio.CancelledError:
        job.status = "failed"
        job.message = "检测任务已取消"
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("批量登录态检测失败")
        job.status = "failed"
        job.message = f"检测失败: {exc}"
    finally:
        job.finished_at = utcnow()
        await log_event(
            "check",
            "check_batch_done",
            job.message,
            level="info" if job.status == "success" else "error",
            detail={
                "job_id": job.job_id,
                "status": job.status,
                "total": job.total,
                "valid": job.valid_count,
                "invalid": job.invalid_count,
                "skipped": job.skipped_count,
                "error": job.error_count,
            },
        )


async def shutdown() -> None:
    if _current is None or _current.task is None:
        return
    if not _current.task.done():
        _current.task.cancel()
        # gather(return_exceptions=True) 只吞掉「被取消的任务」的 CancelledError，
        # 不会连调用方自己的取消信号一起吞掉（原来的 except 会把上层取消也吃掉）
        await asyncio.gather(_current.task, return_exceptions=True)
