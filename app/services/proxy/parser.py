"""订阅解析：支持 anytls / hysteria2 / tuic / vmess。

订阅内容是**不可信输入**：节点名、host、port、sni、path 全部来自订阅方，
会被写进 sing-box 配置、数据库和管理接口。因此这里所有字段在进入
``ParsedNode`` 之前都必须过一遍白名单校验（见 findings-C.md H-01）。
"""

import base64
import binascii
import hashlib
import json
import logging
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse

logger = logging.getLogger(__name__)

# 单个订阅最多接受的节点数：防止恶意/异常订阅把解析与入库拖死。
MAX_NODES_PER_SUBSCRIPTION = 500
# 解码后文本上限（与 pool._MAX_SUBSCRIPTION_BYTES 呼应，防 base64 膨胀）。
_MAX_TEXT_BYTES = 16 * 1024 * 1024

_HOST_RE = re.compile(r"^[A-Za-z0-9._\-:\[\]]+$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


@dataclass
class ParsedNode:
    tag: str
    name: str
    scheme: str
    host: str
    port: int
    outbound: dict

    @property
    def node_key(self) -> str:
        return self.tag


def _clean_text(value: str, limit: int) -> str:
    """去掉控制字符并截断：订阅名/SNI/path 会进 DB 字符串列与前端。"""
    if not value:
        return ""
    cleaned = _CTRL_RE.sub("", str(value)).strip()
    return cleaned[:limit]


def _clean_host(value: str) -> str:
    """host 白名单校验：域名/IPv4/IPv6 字面量。非法则返回空串（节点被丢弃）。"""
    host = _clean_text(value, 255)
    if not host or len(host) > 255:
        return ""
    if not _HOST_RE.match(host):
        return ""
    return host


def _valid_port(value) -> int:
    """端口必须落在 1..65535，否则 sing-box 启动即解析失败（池级故障）。"""
    try:
        port = int(value)
    except (TypeError, ValueError):
        return 0
    return port if 0 < port < 65536 else 0


def _b64decode(raw: bytes) -> str:
    """订阅体解码：明文优先，其次 base64（标准/URL-safe）。

    先判明文很关键：``base64.b64decode`` 会**静默忽略**非字母表字符，
    明文订阅可能被解成乱码，偶尔恰好含 ``://`` 就被误判成功。
    """
    if len(raw) > _MAX_TEXT_BYTES:
        raise ValueError("订阅体超过上限")
    if b"://" in raw:
        return raw.decode("utf-8", "replace")

    compact = b"".join(raw.split())
    padded = compact + b"=" * ((4 - len(compact) % 4) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            data = decoder(padded, validate=False)
        except (binascii.Error, ValueError):
            continue
        if len(data) > _MAX_TEXT_BYTES:
            continue
        text = data.decode("utf-8", "replace")
        if "://" in text:
            return text
    return raw.decode("utf-8", "replace")


def decode_subscription(raw: bytes) -> list[str]:
    text = _b64decode(raw)
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _stable_tag(scheme: str, host: str, port: int, secret: str) -> str:
    digest = hashlib.sha1(
        f"{scheme}|{host}|{port}|{secret}".encode()
    ).hexdigest()[:10]
    return f"n{digest}"


def _query(u) -> dict[str, str]:
    return {k: v[-1] for k, v in parse_qs(u.query).items() if v}


def _tls_block(host: str, query: dict[str, str], alpn: list[str] | None = None) -> dict:
    block: dict = {
        "enabled": True,
        "server_name": _clean_text(query.get("sni") or host, 255),
        "insecure": query.get("insecure") in ("1", "true", "True"),
    }
    if alpn:
        block["alpn"] = alpn
    return block


def _parse_anytls(uri: str) -> tuple[dict, str, str, int, str]:
    u = urlparse(uri)
    query = _query(u)
    host, port = u.hostname or "", u.port or 0
    password = unquote(u.username or "")
    name = unquote(u.fragment or "")
    outbound = {
        "type": "anytls",
        "server": host,
        "server_port": port,
        "password": password,
        "tls": _tls_block(host, query),
    }
    return outbound, name, host, port, password


def _parse_hysteria2(uri: str) -> tuple[dict, str, str, int, str]:
    u = urlparse(uri)
    query = _query(u)
    host, port = u.hostname or "", u.port or 0
    password = unquote(u.username or "")
    name = unquote(u.fragment or "")
    outbound = {
        "type": "hysteria2",
        "server": host,
        "server_port": port,
        "password": password,
        "tls": _tls_block(host, query),
    }
    if query.get("obfs") == "salamander" and query.get("obfs-password"):
        outbound["obfs"] = {
            "type": "salamander",
            "password": _clean_text(query["obfs-password"], 512),
        }
    return outbound, name, host, port, password


def _parse_tuic(uri: str) -> tuple[dict, str, str, int, str]:
    u = urlparse(uri)
    query = _query(u)
    host, port = u.hostname or "", u.port or 0
    uuid = unquote(u.username or "")
    password = unquote(u.password or "")
    name = unquote(u.fragment or "")
    alpn = [
        item.strip()
        for item in (query.get("alpn") or "h3").split(",")
        if item.strip()
    ][:8]
    outbound = {
        "type": "tuic",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "password": password,
        "congestion_control": _clean_text(
            query.get("congestion_control") or "bbr", 32
        ),
        "udp_relay_mode": _clean_text(
            query.get("udp-relay-mode") or "native", 32
        ),
        "tls": _tls_block(host, query, alpn or ["h3"]),
    }
    return outbound, name, host, port, uuid


def _parse_vmess(uri: str) -> tuple[dict, str, str, int, str]:
    payload = uri.split("://", 1)[1]
    decoded = base64.b64decode(
        payload + "=" * ((4 - len(payload) % 4) % 4)
    ).decode("utf-8", "replace")
    obj = json.loads(decoded)
    if not isinstance(obj, dict):
        raise ValueError("vmess 载荷不是 JSON 对象")
    host = obj.get("add") or ""
    port = _valid_port(obj.get("port"))
    name = obj.get("ps") or ""
    try:
        alter_id = int(obj.get("aid") or 0)
    except (TypeError, ValueError):
        alter_id = 0
    outbound = {
        "type": "vmess",
        "server": host,
        "server_port": port,
        "uuid": str(obj.get("id") or "")[:128],
        "security": _clean_text(obj.get("scy") or "auto", 32),
        "alter_id": max(0, min(64, alter_id)),
    }
    network = _clean_text(obj.get("net") or "tcp", 16)
    if network == "ws":
        outbound["transport"] = {
            "type": "ws",
            "path": _clean_text(obj.get("path") or "/", 512),
            "headers": {"Host": _clean_text(obj.get("host") or host, 255)},
        }
    if (obj.get("tls") or "") in ("tls", "reality"):
        outbound["tls"] = {
            "enabled": True,
            "server_name": _clean_text(
                obj.get("sni") or obj.get("host") or host, 255
            ),
            "insecure": False,
        }
    return outbound, name, host, port, str(obj.get("id") or "")


_PARSERS = {
    "anytls": _parse_anytls,
    "hysteria2": _parse_hysteria2,
    "tuic": _parse_tuic,
    "vmess": _parse_vmess,
}


def parse_node(uri: str) -> ParsedNode | None:
    if "://" not in uri:
        return None
    scheme = uri.split("://", 1)[0].lower()
    parser = _PARSERS.get(scheme)
    if parser is None:
        return None

    try:
        outbound, raw_name, raw_host, raw_port, secret = parser(uri)
    except Exception:  # noqa: BLE001 - 畸形 URI 一律视为无效节点，不向上抛
        return None
    host = _clean_host(raw_host)
    port = _valid_port(raw_port)
    if not host or not port:
        return None
    # 统一的二次校验收口：任何解析器都别想绕过 host/port 白名单
    outbound["server"] = host
    outbound["server_port"] = port

    tag = _stable_tag(scheme, host, port, secret)
    outbound["tag"] = tag
    return ParsedNode(
        tag=tag,
        name=_clean_text(raw_name, 128),
        scheme=scheme,
        host=host,
        port=port,
        outbound=outbound,
    )


def parse_subscription(raw: bytes) -> list[ParsedNode]:
    nodes: list[ParsedNode] = []
    seen: set[str] = set()
    failed = 0
    for uri in decode_subscription(raw):
        if len(nodes) >= MAX_NODES_PER_SUBSCRIPTION:
            logger.warning(
                "订阅节点数超过上限 %d，其余条目已忽略", MAX_NODES_PER_SUBSCRIPTION
            )
            break
        try:
            node = parse_node(uri)
        except Exception:  # noqa: BLE001 - 单条畸形不应影响整体
            failed += 1
            continue
        if node is None or node.tag in seen:
            continue
        seen.add(node.tag)
        nodes.append(node)
    if failed:
        logger.debug("订阅中有 %d 条节点无法解析，已跳过", failed)
    return nodes
