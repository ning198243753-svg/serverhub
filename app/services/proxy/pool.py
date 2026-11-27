"""代理池：订阅刷新、健康检测、槽位分配与卡密绑定。"""

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx
from sqlalchemy import case, func, or_, select, update

from app.core.config import settings
from app.db.session import SessionLocal
from app.models.card_key import CardKey, utcnow
from app.models.proxy_node import ProxyNode
from app.models.purchase_job import PurchaseJob as PurchaseJobRecord
from app.services import lease
from app.services.audit import log_event
from app.services.proxy.manager import manager
from app.services.proxy.parser import parse_subscription

logger = logging.getLogger(__name__)

# 订阅体上限：订阅是不可信输入，httpx 默认会把整个 body 读进内存。
_MAX_SUBSCRIPTION_BYTES = 8 * 1024 * 1024
# 拉订阅的总时长预算：慢速滴流不能把 refresh 拖成十几分钟（期间一直占着管理租约）。
_FETCH_TOTAL_BUDGET = 90.0
# 代理管理租约 TTL：必须覆盖一轮完整 refresh（拉取 + 启动 + 30 个候选体检 + 修复），
# 60s 会让第二个 worker 中途夺权并并发刷新（findings-C.md C-05）。
_MANAGER_LEASE_TTL = 900
# 体检循环里每 N 个节点提交一次，避免长事务占死数据库连接。
_HEALTH_COMMIT_EVERY = 5

# 槽位延迟短缓存：slot_index -> (latency_ms | None, 记录时的 monotonic)
# 多账号同时开抢时，同一批槽位不必被重复实测几十次。
_latency_cache: dict[int, tuple[int | None, float]] = {}
# single-flight：同一槽位的并发探测合并成一次真实探针
_inflight_measure: dict[int, asyncio.Future] = {}


def _safe_url(url: str) -> str:
    """把订阅 URL 脱敏成 ``scheme://host/path``（丢弃 userinfo/query/fragment）。

    订阅地址常带 ``?token=SECRET``，原始串进日志或 ``last_error`` 就等于
    把线路凭据泄露到管理接口（findings-C.md C-01）。
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        path = (parts.path or "")[:40]
        return f"{parts.scheme}://{host}{path}" if host else "订阅地址"
    except ValueError:
        return "订阅地址"


def _safe_text(value, limit: int = 300) -> str:
    """异常/上游文本落库或回接口前统一裁剪 + 去控制字符。"""
    if value is None:
        return ""
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(value))
    return text.strip()[:limit]



@dataclass
class SlotRef:
    index: int
    port: int
    node_id: int
    node_tag: str
    node_name: str
    exit_ip: str | None = None


class ProxyPool:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._optimize_lock = asyncio.Lock()
        self._repair_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None
        self._pending_force = False
        self.refreshing = False
        self.last_refresh_at: datetime | None = None
        self.last_refresh_monotonic = 0.0
        self.last_error: str | None = None
        self.active_nodes: list[int] = []

    @property
    def enabled(self) -> bool:
        return settings.proxy_enabled

    def _subscription_urls(self) -> list[str]:
        """解析订阅地址列表，支持换行、逗号、分号分隔多订阅。

        只接受 http/https，且必须是能解析出 host 的完整 URL：
        ``file://``、``data:``、``http:///x`` 一律丢弃（订阅拉取不该能读本地文件）。
        """
        raw = settings.proxy_subscription_url or ""
        parts = re.split(r"[\r\n,;]+", raw)
        urls: list[str] = []
        for item in parts:
            candidate = item.strip()
            if not candidate.startswith(("http://", "https://")):
                continue
            try:
                if not urlsplit(candidate).hostname:
                    continue
            except ValueError:
                continue
            urls.append(candidate)
        return urls


    def _fetch_one(self, client: httpx.Client, url: str) -> bytes:
        """流式读取单个订阅，超过大小上限立即中止（不把 body 全读进内存）。"""
        chunks: list[bytes] = []
        total = 0
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > _MAX_SUBSCRIPTION_BYTES:
                    raise ValueError(
                        f"订阅体超过 {_MAX_SUBSCRIPTION_BYTES // (1024 * 1024)}MiB 上限"
                    )
                chunks.append(chunk)
        return b"".join(chunks)

    def _fetch_sync(self) -> list:
        """同步拉取并合并所有订阅源中的节点（带重试与标准浏览器 UA 防拦截）。"""
        urls = self._subscription_urls()
        if not urls:
            raise RuntimeError("未配置代理订阅地址")

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
        }
        all_nodes = []
        seen_tags = set()
        errors: list[str] = []
        started = time.monotonic()

        with httpx.Client(
            timeout=httpx.Timeout(connect=10.0, read=30.0, write=10.0, pool=10.0),
            follow_redirects=True,
            trust_env=False,
            headers=headers,
        ) as client:
            for url in urls:
                safe = _safe_url(url)
                if time.monotonic() - started > _FETCH_TOTAL_BUDGET:
                    errors.append(f"{safe}:超时预算已用尽")
                    logger.warning("拉取订阅超出总预算 %.0fs，提前结束", _FETCH_TOTAL_BUDGET)
                    break
                for attempt in range(3):
                    try:
                        content = self._fetch_one(client, url)
                        nodes = parse_subscription(content)
                        logger.info(
                            "从订阅源 %s 成功拉取并解析出 %d 个节点",
                            safe,
                            len(nodes),
                        )
                        for node in nodes:
                            if node.tag not in seen_tags:
                                seen_tags.add(node.tag)
                                all_nodes.append(node)
                        break
                    except Exception as exc:  # noqa: BLE001
                        # 只记录异常类型：异常字符串里常带完整 URL（含 token）
                        errors.append(f"{safe}:{type(exc).__name__}")
                        logger.warning(
                            "订阅 %s 获取失败（第 %s 次）: %s",
                            safe,
                            attempt + 1,
                            type(exc).__name__,
                        )
                        time.sleep(1.5 * (attempt + 1))

        if not all_nodes:
            detail = "；".join(errors[:4]) if errors else "无有效节点"
            raise RuntimeError(f"所有代理订阅获取均失败: {detail}")
        logger.info(
            "多订阅节点合并完成：共解析出 %d 个有效节点 (来源 %d 个订阅源)",
            len(all_nodes),
            len(urls),
        )
        return all_nodes


    async def _fetch_nodes(self) -> list:
        return await asyncio.to_thread(self._fetch_sync)

    async def _upsert_nodes(self, parsed: list) -> list[ProxyNode]:
        async with SessionLocal() as db:
            existing = {
                node.tag: node
                for node in (await db.execute(select(ProxyNode))).scalars().all()
            }
            result = []
            seen_tags: set[str] = set()
            for item in parsed:
                # DB 列宽必须在这里收敛：超长 name/host 在 Postgres 会整轮 refresh 500，
                # 在 SQLite 会被静默截断导致 tag 冲突（findings-C.md M-02）。
                tag = str(item.tag)[:32]
                if not tag or tag in seen_tags:
                    continue
                seen_tags.add(tag)
                name = str(item.name or "")[:128]
                host = str(item.host or "")[:255]
                node = existing.get(tag)
                if node is None:
                    node = ProxyNode(
                        tag=tag,
                        name=name,
                        scheme=str(item.scheme)[:16],
                        host=host,
                        port=item.port,
                        config_json=json.dumps(
                            item.outbound, ensure_ascii=False
                        ),
                    )
                    db.add(node)
                else:
                    node.name = name
                    node.scheme = str(item.scheme)[:16]
                    node.host = host
                    node.port = item.port
                    node.config_json = json.dumps(
                        item.outbound, ensure_ascii=False
                    )
                result.append(node)
            # 订阅里已经消失的节点：不删行（保持 DB 语义/历史），但标死并让出槽位，
            # 否则它们会永远参与「最久没测」轮转，白烧体检预算。
            for tag, node in existing.items():
                if tag in seen_tags:
                    continue
                if node.slot_port is None and not node.healthy:
                    continue
                node.healthy = False
                node.slot_index = None
                node.slot_port = None
                node.last_error = "订阅中已不存在"
            await db.commit()
            for node in result:
                await db.refresh(node)
            return result

    async def _tcp_latency(
        self,
        host: str,
        port: int,
        timeout: float = 2.0,
    ) -> float | None:
        started = time.perf_counter()
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(host, port), timeout=timeout
            )
            latency = (time.perf_counter() - started) * 1000
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001
                pass
            return latency
        except Exception:  # noqa: BLE001
            return None

    async def _candidates(self, nodes: list[ProxyNode]) -> list[ProxyNode]:
        """挑选本轮要体检的节点。

        组成：
        1. 在役/曾健康的节点（必须复检，否则死节点占着槽位）；
        2. 剩余名额先给「从未测过」的节点——否则永远只复检同一批，
           订阅里更快的节点永远没机会被发现；
        3. 最后按「失败少 + 最久没测」补齐。
        """
        budget = max(1, settings.proxy_health_candidates)
        if len(nodes) <= budget:
            return nodes

        in_service = [
            node for node in nodes if node.slot_port is not None or node.healthy
        ]
        in_service.sort(
            key=lambda node: (
                node.latency_ms if node.latency_ms is not None else 99999
            )
        )
        # 在役节点只保留必要数量，剩下载荷留给探索新节点；同时不能超过总预算，
        # 否则 proxy_health_candidates 调小时预算形同虚设（findings-C.md M-01）。
        keep_service = in_service[: min(budget, max(settings.proxy_max_slots + 2, 5))]

        chosen: list[ProxyNode] = list(keep_service)
        seen = {id(node) for node in chosen}

        untested = [node for node in nodes if node.last_checked_at is None]
        for node in untested:
            if len(chosen) >= budget:
                break
            if id(node) not in seen:
                chosen.append(node)
                seen.add(id(node))

        if len(chosen) < budget:
            # 先补「最久没测」的（保证轮转，死节点也能定期复检），
            # 同时间按失败次数少的优先
            rest = sorted(
                (node for node in nodes if id(node) not in seen),
                key=lambda node: (
                    node.last_checked_at or datetime.min,
                    node.fail_count,
                ),
            )
            for node in rest:
                if len(chosen) >= budget:
                    break
                chosen.append(node)
                seen.add(id(node))

        return chosen

    async def refresh(self, force: bool = False) -> None:
        if not self.enabled:
            self.last_error = "代理池未启用"
            return
        # 守卫必须放在 refresh 内部：看门狗、ensure_card_proxy、后台任务、
        # 管理接口都会走到这里，任何一条绕过去都会在开抢前重启 sing-box 断流。
        # 例外：sing-box 已经没在跑（本来就断了），恢复优先于守卫。
        if not force and manager.running and await self._session_imminent():
            self.last_error = "临近开抢，已跳过刷新（避免重启 sing-box 断流）"
            logger.info("临近开抢，跳过本轮代理池刷新")
            return
        if not await lease.acquire("proxy_manager", ttl_seconds=_MANAGER_LEASE_TTL):
            self.last_error = "其他 worker 正在管理代理池"
            return
        async with self._lock:
            self.refreshing = True
            self.last_error = None
            try:
                await log_event("proxy", "proxy_refresh_start", "开始刷新代理订阅")
                parsed = await self._fetch_nodes()
                if not parsed:
                    raise RuntimeError("订阅中没有解析到可用节点")
                await self._upsert_nodes(parsed)

                healthy: list[ProxyNode] = []
                async with SessionLocal() as db:
                    tags = [item.tag for item in parsed]
                    nodes = (
                        await db.execute(
                            select(ProxyNode).where(ProxyNode.tag.in_(tags))
                        )
                    ).scalars().all()
                    candidates = await self._candidates(list(nodes))
                    await manager.start(nodes)

                    for index, node in enumerate(candidates):
                        # 每个候选前都续约：一轮体检可能远超租约时长（C-05）
                        if not await lease.acquire(
                            "proxy_manager", ttl_seconds=_MANAGER_LEASE_TTL
                        ):
                            raise RuntimeError("代理管理权已转移到其他 worker")
                        # 单节点异常隔离：一个坏 tag/一次 API 抖动不能中断整轮刷新（H-04）
                        try:
                            result = await manager.test_node(node.tag)
                        except Exception as exc:  # noqa: BLE001
                            result = {
                                "ok": False,
                                "latency_ms": None,
                                "error": f"test_failed:{type(exc).__name__}",
                            }
                        node.last_checked_at = utcnow()
                        node.latency_ms = result.get("latency_ms")
                        if result.get("ok"):
                            node.healthy = True
                            node.success_count += 1
                            node.last_error = None
                            healthy.append(node)
                        else:
                            node.healthy = False
                            node.fail_count += 1
                            node.last_error = _safe_text(result.get("error"), 255)
                        # 小事务：别让网络等待期间一直占着同一个连接/长事务（H-04）
                        if (index + 1) % _HEALTH_COMMIT_EVERY == 0:
                            await db.commit()
                    await db.commit()

                healthy.sort(
                    key=lambda node: node.latency_ms
                    if node.latency_ms is not None
                    else 99999
                )
                if not healthy:
                    # 本轮候选全部失败（冷启动、或候选恰好来自失效线路）。
                    # 若已有在役槽位，保留它们，绝不能因为一轮体检把可用池清空。
                    async with SessionLocal() as db:
                        alive = (
                            await db.execute(
                                select(ProxyNode)
                                .where(
                                    ProxyNode.slot_port.is_not(None),
                                    ProxyNode.healthy.is_(True),
                                )
                                .order_by(ProxyNode.latency_ms.asc())
                            )
                        ).scalars().all()
                    if alive:
                        self.active_nodes = [node.id for node in alive]
                        self.last_error = "本轮候选全部失败，已保留原有槽位"
                        logger.warning(
                            "本轮体检全部失败，保留 %s 个在役槽位", len(alive)
                        )
                        await log_event(
                            "proxy",
                            "proxy_refresh_keep",
                            f"本轮体检全部失败，保留 {len(alive)} 个在役槽位",
                            level="warning",
                        )
                        # manager.start() 已切换到本轮临时配置；必须重启回旧槽位，
                        # 否则数据库记录与实际端口出口会错位。
                        await self._restore_previous_slots(force=True)
                        return
                    raise RuntimeError("所有候选节点均未通过腾讯接口检测")

                if not await lease.acquire(
                    "proxy_manager", ttl_seconds=_MANAGER_LEASE_TTL
                ):
                    raise RuntimeError("代理管理权已转移到其他 worker")
                # 只把「够快」的节点排进槽位；剩下的名额若没有合格节点，
                # 才用较慢的补齐（并明确告警，避免慢节点悄悄吃掉抢购窗口）
                fast_limit = settings.proxy_slot_max_latency_ms
                fast = [
                    node
                    for node in healthy
                    if node.latency_ms is not None
                    and node.latency_ms <= fast_limit
                ]
                selected = fast[: settings.proxy_max_slots]
                if len(selected) < settings.proxy_max_slots:
                    remainder = [
                        node for node in healthy if node not in selected
                    ]
                    extra = remainder[: settings.proxy_max_slots - len(selected)]
                    if extra:
                        selected += extra
                        logger.warning(
                            "合格（<%dms）节点只有 %d 个，用较慢节点补齐到 %d 个",
                            fast_limit,
                            len(fast),
                            len(selected),
                        )
                self.active_nodes = [node.id for node in selected]
                slot_ports = {item["index"]: item["port"] for item in manager.slots()}
                # 先做完 selector 切换（网络等待），再一次性写库，把事务窗口压到最小
                switched: list[tuple[int, ProxyNode]] = []
                for index, node in enumerate(selected):
                    if await manager.switch_slot(index, node):
                        switched.append((index, node))
                    else:
                        # 切换失败说明该槽位不在当前 sing-box 槽位表里：
                        # 绝不能把端口写进 DB，否则客户端会被指向一个不存在/错节点的端口
                        logger.warning("槽位 %s 切换失败，跳过绑定", index)
                infos = await asyncio.gather(
                    *(manager.exit_info(index) for index, _ in switched),
                    return_exceptions=True,
                )
                async with SessionLocal() as db:
                    await db.execute(
                        update(ProxyNode).values(slot_index=None, slot_port=None)
                    )
                    for (index, node), info in zip(switched, infos, strict=False):
                        db_node = await db.get(ProxyNode, node.id)
                        if db_node is None:
                            continue
                        db_node.slot_index = index
                        db_node.slot_port = slot_ports.get(index)
                        if isinstance(info, dict) and info:
                            db_node.exit_ip = info.get("exit_ip")
                            db_node.country = info.get("country")
                    await db.commit()

                self.last_refresh_at = utcnow()
                self.last_refresh_monotonic = time.monotonic()
                # 槽位换过节点，延迟缓存全部作废
                _latency_cache.clear()
                # 刚换完节点的槽位连接是冷的，且体检用的共享 selector 不保证
                # 结果可信，这里逐槽实测一遍并自动换掉不通的出口。
                repair = await self.repair_slots(from_refresh=True)

                await log_event(
                    "proxy",
                    "proxy_refresh_done",
                    f"代理池刷新完成，健康 {len(healthy)}，"
                    f"可用出口 {repair.get('alive')}/{repair.get('total')}",
                    detail={
                        "parsed": len(parsed),
                        "candidates": len(candidates),
                        "healthy": len(healthy),
                        "slots": len(selected),
                        "alive": repair.get("alive"),
                        "repaired": repair.get("repaired"),
                    },
                )
            except Exception as exc:  # noqa: BLE001
                # 只留安全文本：异常字符串可能带订阅 URL/凭据（C-01）
                message = _safe_text(str(exc) or type(exc).__name__, 300)
                self.last_error = message
                logger.exception("代理池刷新失败")
                await log_event(
                    "proxy",
                    "proxy_refresh_fail",
                    f"代理池刷新失败: {message}",
                    level="error",
                )
                # 自愈：刷新中途失败会把 sing-box 停掉，若不拉起，
                # DB 里的槽位全变死的，后续抢购直接没有出口。
                await self._restore_previous_slots(force=True)
            finally:
                self.refreshing = False

    async def _restore_previous_slots(self, force: bool = False) -> None:
        """用上一轮成功配置的节点把 sing-box 重新拉起来。"""
        if manager.running and not force:
            return
        try:
            if force and manager.running:
                await manager.stop()
            async with SessionLocal() as db:
                nodes = (
                    await db.execute(
                        select(ProxyNode)
                        .where(ProxyNode.slot_port.is_not(None))
                        .order_by(ProxyNode.slot_index.asc())
                    )
                ).scalars().all()
            if not nodes:
                return
            await manager.start(list(nodes))
            ports = {item["index"]: item["port"] for item in manager.slots()}
            async with SessionLocal() as db:
                for node in nodes:
                    db_node = await db.get(ProxyNode, node.id)
                    if db_node is not None and db_node.slot_index is not None:
                        db_node.slot_port = ports.get(db_node.slot_index)
                await db.commit()
            logger.warning(
                "代理池刷新失败后已用上一轮节点恢复，槽位 %s 个", len(nodes)
            )
            await log_event(
                "proxy",
                "proxy_restore",
                f"刷新失败，已用上一轮节点恢复 {len(nodes)} 个槽位",
                level="warning",
            )
        except Exception as exc:  # noqa: BLE001 - 自愈失败只记录，不再抛
            logger.warning("恢复上一轮代理配置失败: %s", exc)

    def needs_refresh(self, interval_seconds: int) -> bool:
        # sing-box 没在跑（进程重启、崩溃）时必须重建，否则 DB 里的槽位是死的
        if not manager.running:
            return True
        if self.last_refresh_monotonic <= 0:
            return True
        return time.monotonic() - self.last_refresh_monotonic > interval_seconds

    def start_refresh(self, force: bool = False) -> bool:
        """排一轮刷新；返回是否真的新起了任务。

        已有任务在跑时：``force`` 请求不会被丢弃，而是记成「待补跑」，
        当前任务结束后自动再跑一轮 force（否则管理员点了刷新却毫无反应）。
        """
        if self._refresh_task is not None and not self._refresh_task.done():
            if force:
                self._pending_force = True
            return False
        self._refresh_task = asyncio.create_task(self.refresh(force=force))
        self._refresh_task.add_done_callback(self._on_refresh_done)
        return True

    def _on_refresh_done(self, task: asyncio.Task) -> None:
        """接收任务异常，避免 'Task exception was never retrieved'（M-10）。"""
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                self.last_error = _safe_text(str(exc), 300) or type(exc).__name__
                logger.error("代理池刷新任务异常退出: %s", type(exc).__name__)
        if self._pending_force:
            self._pending_force = False
            logger.info("补跑管理员强制刷新")
            self.start_refresh(force=True)

    def start_watchdog(self) -> None:
        """启动守护循环：sing-box 掉了自动拉起，节点变差时定期换血。"""
        if self._watchdog_task is not None and not self._watchdog_task.done():
            return
        self._watchdog_task = asyncio.create_task(self._watchdog())
        logger.info(
            "代理池看门狗已启动（间隔 %ss）", settings.proxy_watchdog_interval_seconds
        )

    async def stop_watchdog(self) -> None:
        task = self._watchdog_task
        self._watchdog_task = None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 关闭阶段不再抛
                logger.warning("代理池看门狗退出时异常", exc_info=True)

    async def _session_imminent(self) -> bool:
        """临近开抢时不要重启 sing-box（会断流，毁掉正在进行的抢购）。

        守卫取两个配置的最大值：调度器用 ``proxy_refresh_start_guard_seconds``(420s)
        决定「不发起刷新」，而池内只按 ``proxy_refresh_guard_seconds``(180s) 判断，
        会让看门狗在 T-300s 这个被刻意避开的窗口里重启 sing-box（findings-C.md H-08）。
        """
        guard = max(
            max(0, settings.proxy_refresh_guard_seconds),
            max(0, settings.proxy_refresh_start_guard_seconds),
        )
        if guard <= 0:
            return False

        now = utcnow()
        deadline = now + timedelta(seconds=guard)
        # 下界只对 queued 生效：running 任务的 not_before 恒为 T-60s，
        # 套上下界的话开抢 1 秒后它就不再算「临近开抢」，
        # 看门狗会在抢购进行中重启 sing-box 断流。
        floor = now - timedelta(seconds=60)
        async with SessionLocal() as db:
            running = (
                await db.execute(
                    select(PurchaseJobRecord.id)
                    .where(PurchaseJobRecord.status == "running")
                    .limit(1)
                )
            ).first()
            if running is not None:
                return True
            row = (
                await db.execute(
                    select(PurchaseJobRecord.id)
                    .where(
                        PurchaseJobRecord.status == "queued",
                        or_(
                            PurchaseJobRecord.not_before.is_(None),
                            PurchaseJobRecord.not_before >= floor,
                        ),
                        or_(
                            PurchaseJobRecord.not_before.is_(None),
                            PurchaseJobRecord.not_before <= deadline,
                        ),
                    )
                    .limit(1)
                )
            ).first()
        return row is not None

    async def _slot_count(self) -> int:
        async with SessionLocal() as db:
            return int(
                (
                    await db.execute(
                        select(func.count())
                        .select_from(ProxyNode)
                        .where(
                            ProxyNode.slot_port.is_not(None),
                            ProxyNode.healthy.is_(True),
                        )
                    )
                ).scalar()
                or 0
            )

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(max(15, settings.proxy_watchdog_interval_seconds))
            try:
                await self._watchdog_tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 守护循环不能因为一次失败退出
                logger.exception("代理池看门狗异常")

    async def _watchdog_tick(self) -> None:
        """看门狗单次检查：进程是否还活着、槽位是否还在、是否该换血。"""
        if not self.enabled:
            return
        if not manager.available:
            self.last_error = f"sing-box 不可用: {manager.binary}"
            logger.error(self.last_error)
            return
        if not manager.running:
            # sing-box 不在了：先用上一轮配置快速拉起（不做耗时体检）
            logger.warning("看门狗发现 sing-box 未运行，尝试用上一轮配置恢复")
            await self._restore_previous_slots()
            if manager.running:
                await log_event(
                    "proxy",
                    "proxy_watchdog_restore",
                    "看门狗检测到 sing-box 停止，已用上一轮节点自动拉起",
                    level="warning",
                )
                return
            await self.refresh()
            return

        if await self._slot_count() == 0:
            logger.warning("看门狗发现没有可用槽位，触发刷新")
            await self.refresh()
            return

        if self.needs_refresh(settings.proxy_refresh_before_seconds):
            if await self._session_imminent():
                logger.info("临近开抢，跳过本轮代理池刷新")
                return
            logger.info("代理池到达刷新周期，开始刷新")
            await self.refresh()

    async def _mark_slot_dead(self, db, slot: SlotRef, reason: str) -> None:
        """把节点标记为不健康，并释放其槽位绑定。

        下一轮刷新会重新体检；在此之前该节点不会再被分配。

        注意：「一次探测失败」不等于「节点坏了」。sing-box 重启的那几秒、
        refreshing 期间、或腾讯接口抖动，都会让探测失败。此时标死节点会把
        整个池打空（历史上就是这样丢光了 5 个槽位），所以先做环境校验，
        并且要求连续两次失败才真正摘除。
        """
        if self.refreshing or not manager.running:
            logger.info(
                "槽位 %s 探测失败但环境不可信（refreshing=%s running=%s），"
                "本次只换槽：%s",
                slot.index,
                self.refreshing,
                manager.running,
                reason,
            )
            return
        # manager.slots() 返回的是 dict 列表，直接 `index not in list` 永远为真，
        # 会让整段摘除逻辑永远短路（历史 bug：坏节点永远留在槽位上）。
        known_indexes = {info["index"] for info in manager.slots()}
        if slot.index not in known_indexes:
            logger.info(
                "槽位 %s 不在当前 sing-box 槽位表中，本次只换槽：%s",
                slot.index,
                reason,
            )
            return
        node = await db.get(ProxyNode, slot.node_id)
        if node is None:
            return
        node.fail_count += 1
        node.last_checked_at = utcnow()
        node.last_error = reason[:255]
        if node.fail_count < 2:
            await db.commit()
            logger.info(
                "槽位 %s（%s）第 %s 次探测失败，暂不摘除：%s",
                slot.index,
                slot.node_name,
                node.fail_count,
                reason,
            )
            return
        node.healthy = False
        node.slot_index = None
        node.slot_port = None
        await db.commit()
        logger.warning(
            "代理节点失效，已停用槽位 %s（%s）: %s",
            slot.index,
            slot.node_name,
            reason,
        )
        await log_event(
            "proxy",
            "proxy_slot_dead",
            f"槽位 {slot.index} 节点失效，已停用: {slot.node_name}",
            level="warning",
            detail={"node_id": slot.node_id, "reason": reason},
        )

    async def _db_slots(self, db) -> list[SlotRef]:
        nodes = (
            await db.execute(
                select(ProxyNode)
                .where(
                    ProxyNode.slot_port.is_not(None),
                    ProxyNode.healthy.is_(True),
                )
                .order_by(ProxyNode.slot_index.asc())
            )
        ).scalars().all()
        # 端口以 manager 实际槽位表为准：单进程内 manager 才是「哪些端口在监听」的事实来源，
        # DB 里的 slot_port 可能因刷新中断/修复半途/人工改库而与实际漂移，
        # 拿错端口会把浏览器打到别的出口（表现为 CONNECTION_RESET → 误标死节点，M-12）。
        live_ports = (
            {info["index"]: info["port"] for info in manager.slots()}
            if manager.running
            else {}
        )
        slots: list[SlotRef] = []
        for node in nodes:
            index = node.slot_index or 0
            if live_ports and index not in live_ports:
                # 该 index 在当前 sing-box 里不存在 → 这条绑定不可用，跳过
                continue
            slots.append(
                SlotRef(
                    index=index,
                    port=live_ports.get(index) or (node.slot_port or 0),
                    node_id=node.id,
                    node_tag=node.tag,
                    node_name=node.name,
                    exit_ip=node.exit_ip,
                )
            )
        return slots

    async def repair_slots(
        self,
        max_try_per_slot: int = 8,
        from_refresh: bool = False,
        budget_seconds: float | None = None,
    ) -> dict[str, int]:
        """逐槽实测，把不通的槽位换到能出网的候选节点。

        为什么必须单独做一遍：``refresh()`` 用共用的 ``proxy-test-out``
        selector 串行体检候选节点，selector 是共享状态，测出来的「健康」
        并不可靠——实测出现过「体检 30+ 个健康、槽位端口只有 3 个能用」。
        这里改成**每个槽位走自己的端口**探测，是唯一可信的判据。

        切换只动 Clash API 的 selector，不重启 sing-box，不会断流。

        并发约束（findings-C.md C-03）：本函数会同时改 selector 和槽位表，
        必须独占；refresh 内部调用要传 ``from_refresh=True`` 才能穿过
        「正在刷新就跳过」的保护。
        """
        if not manager.running:
            return {"total": 0, "alive": 0, "repaired": 0}
        # 外部调用（管理接口 / 调度器）在刷新期间直接放弃：刷新末尾自己会修
        if self.refreshing and not from_refresh:
            logger.info("代理池正在刷新，跳过本次槽位修复")
            return {"total": 0, "alive": 0, "repaired": 0, "skipped": "refreshing"}
        async with self._repair_lock:
            return await self._repair_slots_locked(
                max_try_per_slot=max_try_per_slot,
                budget_seconds=budget_seconds,
            )

    async def _repair_slots_locked(
        self,
        max_try_per_slot: int = 8,
        budget_seconds: float | None = None,
    ) -> dict[str, int]:
        slots = manager.slots()
        if not slots:
            return {"total": 0, "alive": 0, "repaired": 0}

        timeout = max(2.0, min(6.0, settings.proxy_check_timeout))
        deadline = time.monotonic() + (
            budget_seconds
            if budget_seconds is not None
            else max(30.0, settings.proxy_optimize_budget_seconds * 4)
        )
        probes = await asyncio.gather(
            *(manager.slot_alive(info["index"], timeout) for info in slots)
        )
        alive: dict[int, bool] = {
            info["index"]: ok
            for info, ok in zip(slots, probes, strict=False)
        }
        bad = [idx for idx, ok in alive.items() if not ok]
        if not bad:
            return {"total": len(slots), "alive": len(slots), "repaired": 0}

        async with SessionLocal() as db:
            occupied = {
                row.tag
                for row in (
                    await db.execute(
                        select(ProxyNode).where(ProxyNode.slot_port.is_not(None))
                    )
                ).scalars().all()
            }
            candidates = (
                await db.execute(
                    select(ProxyNode)
                    .where(ProxyNode.tag.not_in(occupied) if occupied else True)
                    .order_by(
                        case(
                            (ProxyNode.latency_ms.is_(None), 1),
                            else_=0,
                        ),
                        ProxyNode.latency_ms.asc(),
                    )
                )
            ).scalars().all()

        cursor = 0
        repaired = 0
        for index in bad:
            for _ in range(max_try_per_slot):
                if cursor >= len(candidates):
                    break
                if time.monotonic() >= deadline:
                    logger.warning("槽位修复超出时间预算，提前结束")
                    break
                if not await lease.acquire(
                    "proxy_manager", ttl_seconds=_MANAGER_LEASE_TTL
                ):
                    logger.warning("槽位修复中丢失代理管理权，提前结束")
                    break
                node = candidates[cursor]
                cursor += 1
                # 返回 False（槽位不在当前槽位表）或抛错都换下一个候选
                if not await manager.switch_slot(index, node):
                    continue
                if not await manager.slot_alive(index, timeout):
                    continue
                port = next(
                    (
                        info["port"]
                        for info in manager.slots()
                        if info["index"] == index
                    ),
                    None,
                )
                await db.execute(
                    update(ProxyNode)
                    .where(ProxyNode.slot_index == index)
                    .values(slot_index=None, slot_port=None)
                )
                await db.execute(
                    update(ProxyNode)
                    .where(ProxyNode.id == node.id)
                    .values(
                        slot_index=index,
                        slot_port=port,
                        healthy=True,
                        last_error=None,
                        last_checked_at=utcnow(),
                    )
                )
                await db.commit()
                _latency_cache.pop(index, None)
                repaired += 1
                logger.info(
                    "槽位 %s 修复：换到 %s 并实测通过", index, node.name
                )
                break

        total_alive = sum(1 for ok in alive.values() if ok) + repaired
        if repaired:
            await log_event(
                "proxy",
                "proxy_slot_repair",
                f"槽位修复完成：可用 {total_alive}/{len(slots)}（换掉 {repaired} 个）",
                detail={"total": len(slots), "repaired": repaired},
            )
        else:
            logger.warning(
                "槽位修复未生效：可用仍为 %s/%s", total_alive, len(slots)
            )
        return {
            "total": len(slots),
            "alive": total_alive,
            "repaired": repaired,
        }

    async def _measure_slot(self, index: int) -> int | None:
        """实测槽位延迟，带短超时 + 短缓存 + 并发合并（single-flight）。

        多账号会在同一时刻各自做优化；若每个账号都把 5 个槽位测一遍，
        既拖时间又会把代理打满。缓存让同一轮（20s 内）只测一次；
        缓存未命中且已有同槽位的探针在飞时，直接等那次结果，不再发第二个探针。
        只缓存成功值：失败（None）缓存 20s 会让已恢复的槽位在开抢瞬间被当成死的（M-11）。
        """
        ttl = max(0.0, settings.proxy_optimize_cache_seconds)
        cached = _latency_cache.get(index)
        if cached is not None and ttl > 0 and time.monotonic() - cached[1] <= ttl:
            return cached[0]

        inflight = _inflight_measure.get(index)
        if inflight is not None:
            return await asyncio.shield(inflight)

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        _inflight_measure[index] = future
        try:
            ok, latency = await manager.slot_latency(
                index, timeout=max(1.0, settings.proxy_optimize_probe_timeout)
            )
            value = latency if ok and latency is not None else None
            if value is not None:
                _latency_cache[index] = (value, time.monotonic())
            else:
                _latency_cache.pop(index, None)
            if not future.done():
                future.set_result(value)
            return value
        except asyncio.CancelledError:
            # 发起者被取消（客户端断开/任务收尾）时也要唤醒等待者，否则它们会永久挂住
            if not future.done():
                future.set_result(None)
            raise
        except Exception:
            if not future.done():
                future.set_result(None)
            raise
        finally:
            _inflight_measure.pop(index, None)

    def _invalidate_latency(self, index: int) -> None:
        _latency_cache.pop(index, None)

    def _probe_timeout(self) -> float:
        """使用前复检的超时：宁可短（客户请求在等），但别短于一次冷握手。"""
        base = max(2.0, settings.proxy_optimize_probe_timeout * 2)
        return min(base, max(2.0, settings.proxy_check_timeout))

    async def prepare_card_proxy(self, card_key: str) -> tuple[str | None, dict]:
        """开抢前给卡密挑一个「最快且能出网」的出口。

        入队时分配的槽位可能是几小时前选的，节点延迟会变、也可能已经死了。
        这里在开抢前实测各槽位延迟，必要时换到更快的槽位。

        返回 (proxy_url, info)。
        """
        if not self.enabled:
            return None, {"skipped": "proxy_disabled"}
        if not manager.running:
            return None, {"skipped": "manager_not_running"}

        # 互斥锁保护：多账号并发优化时必须排队分配并绑定，
        # 否则所有账号会在同一毫秒看到同个最快槽位，导致多个账号挤到同一个出口！
        # 预算**拿锁之后**才起算：排队时间不能吃掉探测预算，否则后到的账号
        # 会直接判定「无可用槽位」丢掉抢购窗口（findings-C.md C-04）。
        async with self._optimize_lock:
            deadline = time.monotonic() + max(
                0.0, settings.proxy_optimize_budget_seconds
            )
            async with SessionLocal() as db:
                card = (
                    await db.execute(select(CardKey).where(CardKey.key == card_key))
                ).scalars().first()
                if card is None:
                    return None, {"skipped": "card_not_found"}

                slots = await self._db_slots(db)
                if not slots:
                    return None, {"skipped": "no_slots"}

                current = next(
                    (s for s in slots if s.node_id == card.proxy_node_id), None
                )
                measured: dict[int, int | None] = {}

                if current is not None:
                    latency = await self._measure_slot(current.index)
                    measured[current.index] = latency
                    if latency is None:
                        await self._mark_slot_dead(db, current, "开抢前复检失败")
                        self._invalidate_latency(current.index)
                        current = None

                # 排除本卡密自身，统计其他「待完成」卡密当前占用的出口
                counts = dict(
                    (
                        await db.execute(
                            select(CardKey.proxy_node_id, func.count())
                            .where(
                                CardKey.proxy_node_id.is_not(None),
                                CardKey.order_status == "待完成",
                                CardKey.key != card_key,
                            )
                            .group_by(CardKey.proxy_node_id)
                        )
                    ).all()
                )
                cap = max(1, settings.proxy_max_tasks_per_slot)
                # 若当前绑定的槽位已被其他账号占满，则不能继续留用，必须换槽
                if current is not None and counts.get(current.node_id, 0) >= cap:
                    current = None

                if not settings.proxy_optimize_before_purchase:
                    best = current or await self._pick_slot(db, slots)
                    if best is None:
                        return None, {"skipped": "no_slot_available"}
                    return await self._bind(db, card, best), measured

                # 只在「有空位」的槽位里比较，避免把别的账号挤掉
                others = [
                    s
                    for s in slots
                    if s.node_id != (current.node_id if current else None)
                    and counts.get(s.node_id, 0) < cap
                ][: max(0, settings.proxy_optimize_max_candidates)]

                # 并发探测（+ single-flight 合并），单账号最坏耗时 ≈ 一次 probe_timeout，
                # 而不是 proxy_optimize_max_candidates 次串行累加。
                pending = [s for s in others if time.monotonic() < deadline]
                if len(pending) < len(others):
                    logger.info(
                        "出口优选超出时间预算（%.0fs），按已测结果决定",
                        settings.proxy_optimize_budget_seconds,
                    )
                if pending:
                    results = await asyncio.gather(
                        *(self._measure_slot(s.index) for s in pending),
                        return_exceptions=True,
                    )
                    for candidate, value in zip(pending, results, strict=False):
                        measured[candidate.index] = (
                            value if isinstance(value, int) else None
                        )

                alive = [
                    s
                    for s in slots
                    if s.node_id != (current.node_id if current else None)
                    and measured.get(s.index) is not None
                ]
                alive_latencies = {s.index: measured[s.index] for s in alive}
                current_latency = (
                    measured.get(current.index) if current is not None else None
                )

                best = current
                if current is None:
                    best = (
                        min(alive, key=lambda s: alive_latencies[s.index])
                        if alive
                        else None
                    )
                elif alive:
                    fastest = min(alive, key=lambda s: alive_latencies[s.index])
                    faster_by = settings.proxy_optimize_gain_ratio
                    cur = current_latency or 99999
                    if alive_latencies[fastest.index] < cur * faster_by:
                        best = fastest

                if best is None:
                    return None, {"skipped": "no_slot_available", "measured": measured}

                # 按「绑定是否真的变化」判断，当前槽位不可用而被迫换走也算切换
                previous_node_id = card.proxy_node_id
                switched = (
                    previous_node_id is not None
                    and previous_node_id != best.node_id
                )
                url = await self._bind(db, card, best)
            if switched:
                await log_event(
                    "proxy",
                    "proxy_optimize",
                    f"开抢前换到更优出口：槽位 {best.index} / {best.node_name}"
                    f"（{measured.get(best.index)}ms）",
                    key=card.key,
                    detail={
                        "from_slot": current.index if current else None,
                        "from_latency_ms": current_latency,
                        "to_slot": best.index,
                        "to_latency_ms": measured.get(best.index),
                    },
                )
            return url, {
                "switched": switched,
                "slot": best.index,
                "node_name": best.node_name,
                "latency_ms": measured.get(best.index),
                "measured": measured,
            }

    async def _bind(self, db, card: CardKey, slot: SlotRef) -> str:
        """把卡密绑定到指定槽位并保持会话。"""
        if (
            card.proxy_node_id != slot.node_id
            or card.proxy_slot != slot.index
            or card.proxy_port != slot.port
            or card.proxy_exit_ip != slot.exit_ip
        ):
            card.proxy_node_id = slot.node_id
            card.proxy_slot = slot.index
            card.proxy_port = slot.port
            card.proxy_exit_ip = slot.exit_ip
            card.proxy_assigned_at = utcnow()
            await db.commit()
            await db.refresh(card)
        return f"http://{settings.proxy_gateway_host}:{slot.port}"

    async def ensure_card_proxy(
        self,
        db,
        card: CardKey,
    ) -> str | None:
        """为卡密分配粘性出口；返回本地/网关代理 URL。"""
        if not self.enabled:
            return None

        # sing-box 未运行（容器刚重启、进程崩溃）时，DB 里的槽位端口全是死的。
        # 此时既不能拿来用，也不能据此判定节点失效——只能重建。
        if not manager.running:
            self.start_refresh()
            if settings.proxy_required:
                raise RuntimeError("代理池正在初始化，请稍后重试")
            return None

        # 与 prepare_card_proxy 共用同一把锁：保证「读占用计数 → 复检 → 绑定」
        # 这一段原子执行，否则并发客户会同时选中同一个最空槽位、击穿
        # proxy_max_tasks_per_slot 上限（findings-C.md H-07）。
        async with self._optimize_lock:
            slots = await self._db_slots(db)
            if not slots:
                # 首次刷新要启动 sing-box 并逐个节点体检，不能卡住客户请求；
                # 后台刷新完成后，后续任务会自动拿到槽位。
                self.start_refresh()
                if settings.proxy_required:
                    raise RuntimeError("代理池正在初始化，请稍后重试")
                return None

            slot = next(
                (item for item in slots if item.node_id == card.proxy_node_id),
                None,
            )
            # 已绑定的槽位必须先复检：节点可能在两次刷新之间失效，
            # 继续复用会让浏览器直接 ERR_CONNECTION_RESET。
            if slot is not None and settings.proxy_verify_before_use:
                # 用短超时：这是在客户请求路径上，15s 级超时等不起（H-07）
                if not await manager.slot_alive(slot.index, self._probe_timeout()):
                    await self._mark_slot_dead(db, slot, "使用前复检失败")
                    slots = [item for item in slots if item.node_id != slot.node_id]
                    slot = None

            if slot is not None and (
                card.proxy_port != slot.port
                or card.proxy_slot != slot.index
                or card.proxy_exit_ip != slot.exit_ip
            ):
                card.proxy_slot = slot.index
                card.proxy_port = slot.port
                card.proxy_exit_ip = slot.exit_ip
                await db.commit()
                await db.refresh(card)
            if slot is None:
                # 重新挑选时排除刚刚判定失效的节点；换槽后必须复检新槽，
                # 否则可能从「一个死槽」换到「另一个死槽」，浏览器照样 reset
                for _ in range(3):  # 最多尝试 3 个新槽，仍受准备窗口约束
                    slot = await self._pick_slot(db, slots)
                    if slot is None:
                        break
                    if not settings.proxy_verify_before_use:
                        break
                    if await manager.slot_alive(slot.index, self._probe_timeout()):
                        break
                    await self._mark_slot_dead(db, slot, "换槽后复检失败")
                    slots = [item for item in slots if item.node_id != slot.node_id]
                    slot = None
                if slot is None:
                    if settings.proxy_required:
                        raise RuntimeError("没有可用的代理出口，请稍后重试")
                    return None
                card.proxy_node_id = slot.node_id
                card.proxy_slot = slot.index
                card.proxy_port = slot.port
                card.proxy_exit_ip = slot.exit_ip
                card.proxy_assigned_at = utcnow()
                await db.commit()
                await db.refresh(card)
                await log_event(
                    "proxy",
                    "proxy_assign",
                    f"分配代理槽位 {slot.index} / {slot.node_name}",
                    key=card.key,
                    detail={
                        "node_id": slot.node_id,
                        "slot": slot.index,
                        "port": slot.port,
                    },
                )

            return f"http://{settings.proxy_gateway_host}:{slot.port}"

    async def check_card_slot_alive(self, key: str) -> bool:
        """按卡密查它当前绑定的槽位是否还能出网。未启用代理时视为正常。"""
        if not self.enabled:
            return True
        if not manager.running:
            # sing-box 未运行属于池级问题，不是某个节点坏了
            return False
        async with SessionLocal() as db:
            card = (
                await db.execute(select(CardKey).where(CardKey.key == key))
            ).scalars().first()
            if card is None or not card.proxy_node_id:
                return True
            slots = await self._db_slots(db)
            slot = next(
                (item for item in slots if item.node_id == card.proxy_node_id),
                None,
            )
            if slot is None:
                return False
            if await manager.slot_alive(slot.index, self._probe_timeout()):
                return True
            await self._mark_slot_dead(db, slot, "抢购前复检失败")
            return False

    async def invalidate_card_slot(self, db, card: CardKey, reason: str) -> None:
        """卡密当前槽位实际不可用时，停用节点并解绑，便于立刻重新分配。"""
        if not card.proxy_node_id:
            return
        slots = await self._db_slots(db)
        slot = next(
            (item for item in slots if item.node_id == card.proxy_node_id),
            None,
        )
        if slot is not None:
            await self._mark_slot_dead(db, slot, reason)
        card.proxy_node_id = None
        card.proxy_slot = None
        card.proxy_port = None
        card.proxy_exit_ip = None
        card.proxy_assigned_at = None
        await db.commit()
        await db.refresh(card)

    async def _pick_slot(self, db, slots: list[SlotRef]):
        if not slots:
            return None
        counts = dict(
            (
                await db.execute(
                    select(CardKey.proxy_node_id, func.count())
                    .where(
                        CardKey.proxy_node_id.is_not(None),
                        CardKey.order_status == "待完成",
                    )
                    .group_by(CardKey.proxy_node_id)
                )
            ).all()
        )
        node_ids = [slot.node_id for slot in slots]
        latencies = dict(
            (
                await db.execute(
                    select(ProxyNode.id, ProxyNode.latency_ms).where(
                        ProxyNode.id.in_(node_ids)
                    )
                )
            ).all()
        )
        cap = max(1, settings.proxy_max_tasks_per_slot)
        available = [
            slot for slot in slots if counts.get(slot.node_id, 0) < cap
        ] or slots
        return min(
            available,
            key=lambda slot: (
                counts.get(slot.node_id, 0),
                latencies.get(slot.node_id) or 99999,
            ),
        )

    def proxy_for_card(self, card: CardKey) -> str | None:
        if not self.enabled or not card.proxy_port:
            return None
        return f"http://{settings.proxy_gateway_host}:{card.proxy_port}"

    async def status(self) -> dict:
        slots: list[dict] = []
        async with SessionLocal() as db:
            for slot in await self._db_slots(db):
                slots.append(
                    {
                        "index": slot.index,
                        "port": slot.port,
                        "node_id": slot.node_id,
                        "node_tag": slot.node_tag,
                        "node_name": slot.node_name,
                        "exit_ip": slot.exit_ip,
                    }
                )
        return {
            "enabled": self.enabled,
            "required": settings.proxy_required,
            "refreshing": self.refreshing,
            "last_refresh_at": self.last_refresh_at,
            "last_error": self.last_error,
            "active_nodes": len(slots),
            "manager": {
                **manager.status(),
                "slots": slots or manager.slots(),
            },
        }

    async def shutdown(self) -> None:
        """进程退出：先停看门狗，再停刷新任务，最后停 sing-box。

        顺序很关键：看门狗一个 tick 发现 sing-box 不在就会把它**重新拉起来**，
        所以必须先 cancel 掉它（findings-C.md H-05）。
        """
        await self.stop_watchdog()
        task = self._refresh_task
        self._refresh_task = None
        self._pending_force = False
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # noqa: BLE001 - 关闭阶段只记录
                logger.warning("退出时刷新任务异常", exc_info=True)
        await manager.stop()
        try:
            await lease.release("proxy_manager")
        except Exception:  # noqa: BLE001 - 退出路径不因租约失败而中断
            logger.warning("释放代理管理租约失败", exc_info=True)


pool = ProxyPool()
