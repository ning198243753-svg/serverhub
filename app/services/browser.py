"""Playwright 浏览器工具：优先复用本机 Chrome/Edge。"""

import logging
import os
import sys
from pathlib import Path

from app.core.config import settings

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    # 容器 /dev/shm 通常只有 64MB，不关掉会随机崩标签页
    "--disable-dev-shm-usage",
    # 无 GPU 环境（chroot / 容器）必须关掉硬件加速，
    # 否则 GPU 进程会反复崩溃并拖死整个浏览器：
    #   GPU process launch failed: error_code=1002
    #   FATAL: GPU process isn't usable. Goodbye.
    "--disable-gpu",
    "--disable-gpu-compositing",
    "--disable-software-rasterizer",
    "--in-process-gpu",
    # 没有 D-Bus / bluetooth 守护进程，避免启动阶段的报错与阻塞
    "--disable-features=DBus,Bluetooth",
    "--no-first-run",
    "--no-default-browser-check",
]

BROWSER_CHANNELS = ["chrome", "msedge", None]

BROWSER_LABEL = {
    "chrome": "本机 Chrome",
    "msedge": "本机 Edge",
    None: "playwright chromium",
}

BROWSER_PATHS = {
    "win": {
        "chrome": [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
        ],
        "msedge": [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"%LOCALAPPDATA%\Microsoft\Edge\Application\msedge.exe",
        ],
    },
    "darwin": {
        "chrome": ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"],
        "msedge": ["/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"],
    },
    "linux": {
        "chrome": ["/usr/bin/google-chrome", "/usr/bin/google-chrome-stable"],
        "msedge": ["/usr/bin/microsoft-edge", "/usr/bin/microsoft-edge-stable"],
    },
}

# 拦截 fetch / XHR，取出前端动态生成的 x-csrf-token
CSRF_HOOK_JS = """
window.__latestCsrf = null;
const _fetch = window.fetch;
window.fetch = function(...args) {
    try {
        const h = (args[1] && args[1].headers) || {};
        if (h['x-csrf-token']) window.__latestCsrf = h['x-csrf-token'];
    } catch (e) {}
    return _fetch.apply(this, args);
};
const _open = XMLHttpRequest.prototype.open;
const _set = XMLHttpRequest.prototype.setRequestHeader;
XMLHttpRequest.prototype.open = function(m, u) {
    return _open.apply(this, arguments);
};
XMLHttpRequest.prototype.setRequestHeader = function(k, v) {
    if (String(k).toLowerCase() === 'x-csrf-token') window.__latestCsrf = v;
    return _set.apply(this, arguments);
};
"""

HIDE_WEBDRIVER_JS = (
    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
)


def detect_browser() -> str | None:
    platform = (
        "win"
        if sys.platform.startswith("win")
        else "darwin"
        if sys.platform == "darwin"
        else "linux"
    )
    paths = BROWSER_PATHS.get(platform, {})

    for channel in BROWSER_CHANNELS:
        if channel is None:
            continue
        for raw_path in paths.get(channel, []):
            if Path(os.path.expandvars(raw_path)).exists():
                return channel
    return None


async def launch_browser(playwright, headless: bool | None = None):
    """按 Chrome → Edge → 内置 Chromium 的顺序尝试启动。"""
    if headless is None:
        headless = settings.browser_headless

    last_error: Exception | None = None
    for channel in BROWSER_CHANNELS:
        kwargs = {"headless": headless, "args": LAUNCH_ARGS}
        if channel:
            kwargs["channel"] = channel
        try:
            browser = await playwright.chromium.launch(**kwargs)
            logger.info("使用浏览器: %s", BROWSER_LABEL[channel])
            return browser
        except Exception as exc:  # noqa: BLE001 - playwright 异常类型不稳定
            last_error = exc
            if channel is None:
                logger.error("浏览器启动失败: %s", exc)

    raise RuntimeError(f"没有可用的浏览器: {last_error}")


async def create_context(
    browser,
    storage_state: dict | None = None,
    proxy: str | None = None,
):
    context = await browser.new_context(
        storage_state=storage_state,
        viewport={"width": 1440, "height": 900},
        user_agent=USER_AGENT,
        proxy={"server": proxy} if proxy else None,
    )
    try:
        await context.add_init_script(HIDE_WEBDRIVER_JS)
        await context.add_init_script(CSRF_HOOK_JS)
    except Exception:  # noqa: BLE001 - 注入失败不能让 context 泄漏在 driver 里
        try:
            await context.close()
        except Exception:  # noqa: BLE001
            pass
        raise
    return context
