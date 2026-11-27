"""sing-box 进程与代理槽位管理。"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

# 配置文件含全部节点凭据（uuid/password/obfs-password），落盘必须 0600；
# 目录 0700 防止同机其他用户列出/复制。
_CONFIG_FILE_MODE = 0o600
_DATA_DIR_MODE = 0o700
_MAX_LOG_BYTES = 20 * 1024 * 1024
# 只接受解析器产出的协议类型：DB 里的 config_json 若被篡改成
# {"type": "direct"} 之类的条目，绝不能进 sing-box 配置。
_ALLOWED_OUTBOUND_TYPES = {"anytls", "hysteria2", "tuic", "vmess"}
# 用 fullmatch + \Z：Python 正则的 `$` 会放过尾随换行（"n1\n" 会被当成合法 tag）
_TAG_RE = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")


@dataclass
class ProxySlot:
    index: int
    port: int
    selector: str
    node_id: int | None = None
    node_tag: str | None = None
    node_name: str = ""
    exit_ip: str | None = None

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


class SingBoxManager:
    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._log_file = None
        self._lock = asyncio.Lock()
        self._slots: dict[int, ProxySlot] = {}
        self._started_at: float | None = None
        self.last_error: str | None = None
        self.test_port = settings.proxy_slot_base_port + settings.proxy_max_slots

    @property
    def binary(self) -> Path:
        path = Path(settings.proxy_singbox_path)
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[3] / path
        if path.is_file():
            return path
        resolved = shutil.which("sing-box")
        if resolved:
            return Path(resolved)
        return path

    @property
    def data_dir(self) -> Path:
        path = Path(settings.proxy_data_dir)
        if not path.is_absolute():
            path = Path(__file__).resolve().parents[3] / path
        return path

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def available(self) -> bool:
        return self.binary.is_file() and os.access(self.binary, os.X_OK)

    def proxy_url(self, slot_index: int) -> str | None:
        slot = self._slots.get(slot_index)
        return slot.proxy_url if slot else None

    def slot_for_node(self, node_id: int) -> ProxySlot | None:
        for slot in self._slots.values():
            if slot.node_id == node_id:
                return slot
        return None

    def slot_objects(self) -> list[ProxySlot]:
        return sorted(self._slots.values(), key=lambda s: s.index)

    def slots(self) -> list[dict]:
        return [
            {
                "index": slot.index,
                "port": slot.port,
                "node_id": slot.node_id,
                "node_tag": slot.node_tag,
                "node_name": slot.node_name,
                "exit_ip": slot.exit_ip,
            }
            for slot in sorted(self._slots.values(), key=lambda s: s.index)
        ]

    @staticmethod
    def _node_outbound(node) -> dict | None:
        """从 DB 行的 config_json 取回 outbound 并做结构校验。

        订阅内容不可信，DB 内容也可能被历史脏数据/人工改库污染：
        这里拒绝非 dict、拒绝非白名单协议类型、拒绝空 server/port，
        非法节点直接跳过（整池可用性优先于「每个节点都上」）。
        """
        try:
            outbound = json.loads(node.config_json or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(outbound, dict):
            return None
        if outbound.get("type") not in _ALLOWED_OUTBOUND_TYPES:
            return None
        server = outbound.get("server")
        if not isinstance(server, str) or not server:
            return None
        port = outbound.get("server_port")
        if not isinstance(port, int) or not 0 < port < 65536:
            return None
        tag = outbound.get("tag") or getattr(node, "tag", "")
        if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
            return None
        outbound["tag"] = tag
        return outbound

    def _valid_nodes(self, nodes: list) -> list:
        """过滤出可以安全写进 sing-box 配置的节点，并按 tag 去重。"""
        valid: list = []
        seen: set[str] = set()
        for node in nodes:
            tag = getattr(node, "tag", None)
            if not isinstance(tag, str) or not _TAG_RE.fullmatch(tag):
                logger.warning("跳过非法节点 tag: %r", tag)
                continue
            if tag in seen:
                continue
            if self._node_outbound(node) is None:
                logger.warning("跳过配置非法的节点: %s", tag)
                continue
            seen.add(tag)
            valid.append(node)
        return valid

    def _build_config(self, nodes: list) -> dict:
        nodes = self._valid_nodes(nodes)
        if not nodes:
            raise RuntimeError("没有可写入配置的合法节点")
        slot_count = min(settings.proxy_max_slots, max(1, len(nodes)))
        node_tags = [node.tag for node in nodes]

        inbounds = [
            {
                "type": "mixed",
                "tag": f"slot-{index}",
                "listen": settings.proxy_gateway_listen,
                "listen_port": settings.proxy_slot_base_port + index,
            }
            for index in range(slot_count)
        ]
        inbounds.append(
            {
                "type": "mixed",
                "tag": "proxy-test",
                "listen": "127.0.0.1",
                "listen_port": self.test_port,
            }
        )

        outbounds: list[dict] = []
        for node in nodes:
            outbound = self._node_outbound(node)
            if outbound is None:  # 理论上不会发生（已过滤），防御性跳过
                continue
            outbounds.append(outbound)

        for index in range(slot_count):
            outbounds.append(
                {
                    "type": "selector",
                    "tag": f"slot-{index}-out",
                    "outbounds": node_tags,
                    "default": node_tags[index % len(node_tags)],
                }
            )
        outbounds.append(
            {
                "type": "selector",
                "tag": "proxy-test-out",
                "outbounds": node_tags,
                "default": node_tags[0],
            }
        )
        outbounds.append({"type": "direct", "tag": "direct"})

        rules = [
            {
                "inbound": [f"slot-{index}"],
                "outbound": f"slot-{index}-out",
            }
            for index in range(slot_count)
        ]
        rules.append({"inbound": ["proxy-test"], "outbound": "proxy-test-out"})

        return {
            "log": {"level": "warn", "timestamp": True},
            "dns": {
                "servers": [{"type": "udp", "tag": "ali", "server": "223.5.5.5"}],
                "final": "ali",
                "strategy": "ipv4_only",
            },
            "inbounds": inbounds,
            "outbounds": outbounds,
            "route": {"rules": rules, "final": "direct"},
            "experimental": {
                "clash_api": {
                    "external_controller": f"127.0.0.1:{settings.proxy_clash_port}",
                    "secret": "",
                }
            },
        }

    @property
    def config_path(self) -> Path:
        return self.data_dir / "config.json"

    @staticmethod
    def _uses_config(cmdline: list[str], expected_config: Path) -> bool:
        """只认领带有当前服务配置路径的 sing-box 进程。

        进程名和 ``config.json`` 文件名都不是服务归属标识；公共主机上可能
        同时运行多个 sing-box。只有 ``-c``/``--config`` 的完整路径与当前
        manager 的配置文件一致时，进程才属于本服务。
        """
        if not cmdline or Path(cmdline[0]).name.lower() not in {
            "sing-box",
            "sing-box.exe",
        }:
            return False
        expected = expected_config.resolve(strict=False)
        for index, arg in enumerate(cmdline[1:], start=1):
            if arg in {"-c", "--config"} and index + 1 < len(cmdline):
                return Path(cmdline[index + 1]).resolve(strict=False) == expected
            if arg.startswith("--config="):
                return Path(arg.split("=", 1)[1]).resolve(strict=False) == expected
        return False

    def _kill_orphan_singbox(self) -> int:
        """只终止使用当前 serverhub 配置的残留 sing-box 进程。"""
        if not sys.platform.startswith("linux"):
            return 0
        killed = 0
        current_pid = os.getpid()
        expected_config = self.config_path
        try:
            for pid_dir in os.listdir("/proc"):
                if not pid_dir.isdigit():
                    continue
                pid = int(pid_dir)
                if pid == current_pid:
                    continue
                try:
                    cmdline_path = f"/proc/{pid}/cmdline"
                    if not os.path.exists(cmdline_path):
                        continue
                    with open(cmdline_path, "rb") as f:
                        raw_cmdline = f.read()
                    cmdline = [
                        part.decode("utf-8", "ignore")
                        for part in raw_cmdline.split(b"\0")
                        if part
                    ]
                    if self._uses_config(cmdline, expected_config):
                        logger.warning(
                            "发现当前 serverhub 残留进程 (PID %d)，发送 SIGTERM",
                            pid,
                        )
                        os.kill(pid, signal.SIGTERM)
                        for _ in range(10):
                            if not os.path.exists(f"/proc/{pid}"):
                                break
                            time.sleep(0.1)
                        else:
                            logger.warning(
                                "serverhub sing-box (PID %d) 未响应，发送 SIGKILL",
                                pid,
                            )
                            os.kill(pid, signal.SIGKILL)
                        killed += 1
                except Exception:
                    pass
        except Exception:
            pass
        return killed

    async def _kill_orphan_async(self) -> int:
        """线程化包装：``/proc`` 扫描 + 等待退出是同步阻塞操作。

        直接在事件循环里跑会卡住所有槽位探测/HTTP 请求（见 findings-C.md H-06）。
        """
        return await asyncio.to_thread(self._kill_orphan_singbox)

    def _write_config(self, config: dict) -> Path:
        """原子写配置：临时文件 0600 → fsync → ``os.replace``。

        1. 权限：配置含全部节点 uuid/password，必须 0600（findings-C.md C-02）；
        2. 原子：非原子写入中途崩溃会毁掉上一份可用配置。
        """
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, _DATA_DIR_MODE)
        except OSError:
            logger.warning("无法设置 %s 权限为 0700", self.data_dir)
        config_path = self.config_path
        tmp_path = config_path.with_suffix(".json.tmp")
        payload = json.dumps(config, ensure_ascii=False, indent=2)
        fd = os.open(
            tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, _CONFIG_FILE_MODE
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        os.replace(tmp_path, config_path)
        try:
            os.chmod(config_path, _CONFIG_FILE_MODE)
        except OSError:
            pass
        return config_path

    def _open_log(self):
        """轮转一次超大日志，再以追加模式打开（长期运行不留无限增长文件）。"""
        log_path = self.data_dir / "sing-box.log"
        try:
            if log_path.exists() and log_path.stat().st_size > _MAX_LOG_BYTES:
                os.replace(log_path, log_path.with_suffix(".log.1"))
        except OSError:
            pass
        return open(log_path, "ab")

    def _close_log(self) -> None:
        handle = self._log_file
        self._log_file = None
        if handle is not None:
            try:
                handle.close()
            except OSError:
                pass

    def _validate_ports(self) -> None:
        """启动前校验端口范围/冲突：配置错误应在这里报清楚，而不是等 sing-box 退出。"""
        ports = [
            settings.proxy_clash_port,
            self.test_port,
            *[
                settings.proxy_slot_base_port + index
                for index in range(settings.proxy_max_slots)
            ],
        ]
        for port in ports:
            if not 0 < port < 65536:
                raise RuntimeError(f"代理端口配置非法: {port}")
        if len(set(ports)) != len(ports):
            raise RuntimeError(f"代理端口配置重复: {ports}")

    async def start(self, nodes: list) -> None:
        nodes = self._valid_nodes(nodes)
        if not nodes:
            raise RuntimeError("没有可用代理节点")
        if not self.available:
            raise RuntimeError(f"未找到 sing-box: {self.binary}")
        self._validate_ports()

        async with self._lock:
            await self._stop_unlocked()
            if not await self._wait_ports_free():
                if await self._kill_orphan_async() > 0:
                    await asyncio.sleep(1.0)
                if not await self._wait_ports_free():
                    raise RuntimeError(
                        "代理端口被占用，请检查是否有残留 sing-box 进程"
                    )
            config_path = self._write_config(self._build_config(nodes))

            self._log_file = self._open_log()
            kwargs = {}
            if sys.platform.startswith("win"):
                kwargs["creationflags"] = getattr(
                    subprocess, "CREATE_NO_WINDOW", 0x08000000
                )
            try:
                self._process = await asyncio.create_subprocess_exec(
                    str(self.binary),
                    "run",
                    "-c",
                    str(config_path),
                    stdout=self._log_file,
                    stderr=self._log_file,
                    **kwargs,
                )
            except OSError as exc:
                # 漏 fd 修复：spawn 失败时 _stop_unlocked 不会被走到
                self._close_log()
                self.last_error = (
                    f"sing-box 启动失败: {exc.strerror or type(exc).__name__}"
                )
                raise RuntimeError(self.last_error) from exc
            self._started_at = time.time()

            if not await self._wait_ready():
                await self._stop_unlocked()
                raise RuntimeError(self.last_error or "sing-box 启动超时")

            slot_count = min(settings.proxy_max_slots, len(nodes))
            self._slots = {
                index: ProxySlot(
                    index=index,
                    port=settings.proxy_slot_base_port + index,
                    selector=f"slot-{index}-out",
                    node_id=nodes[index % len(nodes)].id,
                    node_tag=nodes[index % len(nodes)].tag,
                    node_name=nodes[index % len(nodes)].name,
                )
                for index in range(slot_count)
            }
            # 初始化 selector 失败必须把进程收掉，否则留下「进程在跑但 start 抛异常」
            # 的半状态（findings-C.md H-03）。
            try:
                for slot in self._slots.values():
                    if slot.node_tag:
                        await self._switch(slot.selector, slot.node_tag)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"sing-box 初始化槽位失败: {exc}"
                await self._stop_unlocked()
                raise RuntimeError(self.last_error) from exc
            logger.info("sing-box 已启动，槽位 %s 个", slot_count)


    def _ports_available(self) -> bool:
        """检查槽位端口能否绑定。

        注意必须带 SO_REUSEADDR：刚做完健康检查的槽位端口上常有
        TIME_WAIT 连接，裸 bind 会误报「端口被占用」，导致刷新失败、
        整个代理池被停掉。sing-box 自身也带 SO_REUSEADDR，能正常占用。
        """
        ports = [
            settings.proxy_clash_port,
            self.test_port,
            *[
                settings.proxy_slot_base_port + index
                for index in range(settings.proxy_max_slots)
            ],
        ]
        for port in ports:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
            except OSError:
                return False
            finally:
                sock.close()
        return True

    async def _wait_ports_free(self, attempts: int = 6) -> bool:
        """等旧进程彻底释放端口（TIME_WAIT 会短暂占位）。"""
        for index in range(attempts):
            if self._ports_available():
                return True
            await asyncio.sleep(0.3 * (index + 1))
        return False

    async def _wait_ready(self, attempts: int = 40) -> bool:
        url = f"http://127.0.0.1:{settings.proxy_clash_port}/version"
        async with httpx.AsyncClient(timeout=1.5) as client:
            for _ in range(attempts):
                if self._process is not None and self._process.returncode is not None:
                    self.last_error = f"sing-box 退出码 {self._process.returncode}"
                    return False
                try:
                    response = await client.get(url)
                    if response.status_code == 200:
                        return True
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.25)
        self.last_error = "sing-box Clash API 未就绪"
        return False

    async def _switch(self, selector: str, node_tag: str, attempts: int = 2) -> None:
        """切换 selector，Clash API 抖动时重试一次。

        URL 里的 selector 是内部常量（``slot-N-out`` / ``proxy-test-out``），
        node_tag 来自解析器（``n<10 hex>`` 白名单），不含用户可控路径片段。
        """
        url = (
            f"http://127.0.0.1:{settings.proxy_clash_port}"
            f"/proxies/{quote(selector, safe='')}"
        )
        last_exc: Exception | None = None
        for attempt in range(max(1, attempts)):
            try:
                async with httpx.AsyncClient(timeout=3) as client:
                    response = await client.put(url, json={"name": node_tag})
                    response.raise_for_status()
                return
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.15)
        raise RuntimeError(
            f"切换出口失败({selector}→{node_tag}): {type(last_exc).__name__}"
        )

    async def switch_slot(self, slot_index: int, node) -> bool:
        """切换槽位出口；槽位不存在返回 False（调用方必须据此决定是否写库）。"""
        slot = self._slots.get(slot_index)
        if slot is None:
            logger.warning("切换槽位失败：slot %s 不在当前槽位表中", slot_index)
            return False
        try:
            await self._switch(slot.selector, node.tag)
        except Exception as exc:  # noqa: BLE001 - 单槽失败不该炸掉调用方
            logger.warning("槽位 %s 切换出口失败: %s", slot_index, exc)
            return False
        slot.node_id = node.id
        slot.node_tag = node.tag
        slot.node_name = node.name
        return True

    async def test_node(self, node_tag: str, timeout: float | None = None) -> dict:
        """通过测试槽位实际请求腾讯接口。

        sing-box 刚启动时首个连接要建 DNS + TLS 握手，冷启动很容易超过单次超时，
        因此传输层异常会重试一次（HTTP 非 200 属于节点真实不可用，不重试）。

        selector 切换失败不再向外抛：体检循环里一个坏 tag 不该中断整轮刷新
        （findings-C.md H-04）。
        """
        try:
            await self._switch("proxy-test-out", node_tag)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "latency_ms": None, "error": f"switch_failed:{type(exc).__name__}"}
        proxy = f"http://127.0.0.1:{self.test_port}"
        timeout = timeout or settings.proxy_check_timeout
        last_error = "未知错误"
        for attempt in range(2):
            started = time.perf_counter()
            try:
                async with httpx.AsyncClient(timeout=timeout, proxy=proxy) as client:
                    response = await client.post(
                        settings.proxy_test_target_url,
                        json={},
                        headers={"Content-Type": "application/json"},
                    )
                latency = (time.perf_counter() - started) * 1000
                if response.status_code == 200:
                    return {
                        "ok": True,
                        "latency_ms": round(latency),
                        "error": None,
                    }
                return {
                    "ok": False,
                    "latency_ms": round(latency),
                    "error": f"HTTP {response.status_code}",
                }
            except Exception as exc:  # noqa: BLE001
                last_error = type(exc).__name__
                if attempt == 0:
                    # 冷启动：给 sing-box 一点时间完成握手再试一次
                    await asyncio.sleep(1.0)
                    continue
        return {"ok": False, "latency_ms": None, "error": last_error}


    async def slot_alive(self, slot_index: int, timeout: float | None = None) -> bool:
        """校验某个业务槽位当前是否还能出网（走它自己的端口）。

        节点会在两次订阅刷新之间失效，使用前必须复检，否则浏览器会
        直接 ERR_CONNECTION_RESET。
        """
        ok, _ = await self.slot_latency(slot_index, timeout)
        return ok

    async def slot_latency(
        self, slot_index: int, timeout: float | None = None
    ) -> tuple[bool, int | None]:
        """实测某个业务槽位出网一次的真实往返延迟（毫秒）。

        开抢前用它挑选最快的出口；节点延迟会随线路抖动变化，
        刷新时记录的 latency_ms 可能已经过时。
        """
        slot = self._slots.get(slot_index)
        if slot is None:
            return False, None
        timeout = timeout or settings.proxy_check_timeout
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=timeout, proxy=slot.proxy_url
            ) as client:
                response = await client.post(
                    settings.proxy_test_target_url,
                    json={},
                    headers={"Content-Type": "application/json"},
                )
            latency = round((time.perf_counter() - started) * 1000)
            if response.status_code == 200:
                return True, latency
            return False, latency
        except Exception:  # noqa: BLE001 - 连通性失败一律视为不可用
            return False, None

    async def exit_info(self, slot_index: int) -> dict:
        slot = self._slots.get(slot_index)
        if slot is None:
            return {}
        try:
            async with httpx.AsyncClient(
                timeout=5, proxy=slot.proxy_url
            ) as client:
                response = await client.get(
                    "http://ip-api.com/json/",
                    params={"fields": "status,country,city,query"},
                )
                response.raise_for_status()
                data = response.json()
            if isinstance(data, dict) and data.get("status") == "success":
                slot.exit_ip = data.get("query")
                return {
                    "exit_ip": data.get("query"),
                    "country": data.get("country"),
                }
        except Exception:  # noqa: BLE001 - 出口信息只是展示字段
            pass
        return {}

    async def stop(self) -> None:
        async with self._lock:
            await self._stop_unlocked()

    async def _stop_unlocked(self) -> None:
        process = self._process
        self._slots = {}
        try:
            if process is not None and process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                    await process.wait()
                except ProcessLookupError:
                    pass
        finally:
            # 置空放在 wait 之后：过早置空会让 running 提前变 False，
            # 看门狗/needs_refresh 会在子进程还没退出的几百毫秒内误判「sing-box 没了」
            # 并触发一轮恢复（findings-C.md M-09）。
            self._process = None
        # /proc 扫描是同步阻塞操作，放线程里跑，避免卡住事件循环（H-06）
        await self._kill_orphan_async()
        self._close_log()

    def status(self) -> dict:
        return {
            "enabled": settings.proxy_enabled,
            "available": self.available,
            "running": self.running,
            "slots": self.slots(),
            "started_at": self._started_at,
            "last_error": self.last_error,
        }


manager = SingBoxManager()
