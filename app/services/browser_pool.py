"""进程级共享浏览器池。

Playwright 的浏览器进程（Chromium/Chrome/Edge）启动一次约 150~300MB 内存，
原实现每个登录会话、每次登录态检测、每个抢购任务都各自 ``async_playwright().start()``，
并发一高就会同时拉起十几个浏览器进程。

这里改为「按需启动、空闲销毁」：
- 第一个 context 请求到来时才启动浏览器进程；
- 登录、抢购、检测共用浏览器进程，但 context 的 cookies / 代理互相隔离；
- 最后一个 context 关闭后，空闲宽限期结束即关闭 Chromium 与 Playwright driver；
- 宽限期内新任务到来会复用进程并取消关闭任务；
- 进程崩溃或断开时按需重建。
"""

import asyncio
import logging

from app.core.config import settings
from app.services.browser import create_context, launch_browser

logger = logging.getLogger(__name__)


class BrowserPool:
    def __init__(self) -> None:
        self._playwright = None
        self._browser = None
        self._lock = asyncio.Lock()
        self._context_count = 0
        self._context_reservations = 0
        self._idle_shutdown_task: asyncio.Task | None = None
        # 0 表示立即释放；默认给一个短宽限，连续扫码/检测不会反复拉起进程。
        self._idle_shutdown_seconds = max(
            0.0, float(getattr(settings, "browser_idle_shutdown_seconds", 3.0))
        )

    @property
    def running(self) -> bool:
        browser = self._browser
        if browser is None:
            return False
        try:
            return bool(browser.is_connected())
        except Exception:  # noqa: BLE001 - 进程已退出
            return False

    async def get_browser(self):
        async with self._lock:
            self._cancel_idle_shutdown_locked()
            if self.running:
                return self._browser
            await self._reset_locked()
            from playwright.async_api import async_playwright

            try:
                self._playwright = await async_playwright().start()
                self._browser = await launch_browser(
                    self._playwright, settings.browser_headless
                )
            except Exception:
                # 浏览器启动失败也要回收 Playwright driver，避免扫码失败后
                # 留下一份常驻 node 进程。
                await self._reset_locked()
                raise
            logger.info("按需启动共享浏览器进程")
            return self._browser

    def _cancel_idle_shutdown_locked(self) -> None:
        task = self._idle_shutdown_task
        self._idle_shutdown_task = None
        if task is not None and not task.done():
            task.cancel()

    def _schedule_idle_shutdown_locked(self) -> None:
        self._cancel_idle_shutdown_locked()
        if self._browser is None or self._context_count + self._context_reservations != 0:
            return
        if self._idle_shutdown_seconds <= 0:
            # 不在持锁期间 await，避免销毁过程阻塞新 context 请求。
            self._idle_shutdown_task = asyncio.create_task(
                self._shutdown_when_idle(0.0)
            )
        else:
            self._idle_shutdown_task = asyncio.create_task(
                self._shutdown_when_idle(self._idle_shutdown_seconds)
            )

    async def _shutdown_when_idle(self, delay: float) -> None:
        try:
            if delay > 0:
                await asyncio.sleep(delay)
            async with self._lock:
                if (
                    self._context_count + self._context_reservations == 0
                    and self._browser is not None
                ):
                    logger.info("浏览器上下文已全部关闭，释放空闲浏览器进程")
                    await self._reset_locked()
        except asyncio.CancelledError:
            return
        except Exception:  # noqa: BLE001
            logger.exception("释放空闲浏览器进程失败")
        finally:
            current = asyncio.current_task()
            if self._idle_shutdown_task is current:
                self._idle_shutdown_task = None

    async def new_context(
        self,
        storage_state: dict | None = None,
        proxy: str | None = None,
    ):
        """按需启动共享浏览器并创建一个隔离 context。"""
        async with self._lock:
            self._cancel_idle_shutdown_locked()
            self._context_reservations += 1
        try:
            browser = await self.get_browser()
            try:
                context = await create_context(browser, storage_state, proxy)
            except Exception:  # noqa: BLE001 - 上下文创建失败
                logger.warning("创建浏览器上下文失败，重试一次", exc_info=True)
                if not self.running:
                    # 只有「进程真的断开」才重建。原来这里无条件 reset()，
                    # 一次 context 创建失败会把同进程其它正在抢购的 context
                    # 一起销毁（最多 purchase_browser_max_concurrency 个账号）。
                    logger.warning("浏览器进程已断开，重建浏览器进程")
                    await self.reset()
                    browser = await self.get_browser()
                context = await create_context(browser, storage_state, proxy)
        except Exception:
            async with self._lock:
                self._context_reservations = max(0, self._context_reservations - 1)
                self._schedule_idle_shutdown_locked()
            raise

        async with self._lock:
            self._context_reservations = max(0, self._context_reservations - 1)
            self._context_count += 1
            logger.debug("创建浏览器上下文，当前活跃 %s", self._context_count)
        return context

    async def close_context(self, context) -> None:
        if context is None:
            return
        try:
            await context.close()
        except Exception:  # noqa: BLE001
            pass
        finally:
            async with self._lock:
                self._context_count = max(0, self._context_count - 1)
                if self._context_count + self._context_reservations == 0:
                    self._schedule_idle_shutdown_locked()
                    logger.debug("关闭浏览器上下文，已无活跃 context，排定进程释放")
                else:
                    logger.debug(
                        "关闭浏览器上下文，当前活跃 %s（创建中 %s）",
                        self._context_count,
                        self._context_reservations,
                    )

    async def reset(self) -> None:
        async with self._lock:
            self._cancel_idle_shutdown_locked()
            await self._reset_locked()

    async def _reset_locked(self) -> None:
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:  # noqa: BLE001
                pass
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:  # noqa: BLE001
                pass
        self._browser = None
        self._playwright = None
        self._context_count = 0

    async def shutdown(self) -> None:
        async with self._lock:
            self._cancel_idle_shutdown_locked()
            await self._reset_locked()
        logger.info("共享浏览器进程已关闭")


pool = BrowserPool()
