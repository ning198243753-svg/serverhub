"""订阅解析：支持 anytls / hysteria2 / tuic / vmess。"""

import base64
import hashlib
import json
from dataclasses import dataclass
from urllib.parse import parse_qs, unquote, urlparse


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


def _b64decode(raw: bytes) -> str:
    compact = b"".join(raw.split())
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            data = decoder(compact + b"=" * ((4 - len(compact) % 4) % 4))
            text = data.decode("utf-8", "replace")
            if "://" in text:
                return text
        except Exception:  # noqa: BLE001
            continue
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


def _parse_anytls(uri: str) -> tuple[dict, str, str, int, str]:
    u = urlparse(uri)
    query = {k: v[-1] for k, v in parse_qs(u.query).items()}
    host, port = u.hostname or "", u.port or 0
    password = unquote(u.username or "")
    name = unquote(u.fragment or "")
    outbound = {
        "type": "anytls",
        "server": host,
        "server_port": port,
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": query.get("sni") or host,
            "insecure": query.get("insecure") in ("1", "true", "True"),
        },
    }
    return outbound, name, host, port, password


def _parse_hysteria2(uri: str) -> tuple[dict, str, str, int, str]:
    u = urlparse(uri)
    query = {k: v[-1] for k, v in parse_qs(u.query).items()}
    host, port = u.hostname or "", u.port or 0
    password = unquote(u.username or "")
    name = unquote(u.fragment or "")
    outbound = {
        "type": "hysteria2",
        "server": host,
        "server_port": port,
        "password": password,
        "tls": {
            "enabled": True,
            "server_name": query.get("sni") or host,
            "insecure": query.get("insecure") in ("1", "true", "True"),
        },
    }
    if query.get("obfs") == "salamander" and query.get("obfs-password"):
        outbound["obfs"] = {
            "type": "salamander",
            "password": query["obfs-password"],
        }
    return outbound, name, host, port, password


def _parse_tuic(uri: str) -> tuple[dict, str, str, int, str]:
    u = urlparse(uri)
    query = {k: v[-1] for k, v in parse_qs(u.query).items()}
    host, port = u.hostname or "", u.port or 0
    uuid = unquote(u.username or "")
    password = unquote(u.password or "")
    name = unquote(u.fragment or "")
    outbound = {
        "type": "tuic",
        "server": host,
        "server_port": port,
        "uuid": uuid,
        "password": password,
        "congestion_control": query.get("congestion_control") or "bbr",
        "udp_relay_mode": query.get("udp-relay-mode") or "native",
        "tls": {
            "enabled": True,
            "server_name": query.get("sni") or host,
            "alpn": query.get("alpn", "h3").split(","),
            "insecure": query.get("insecure") in ("1", "true", "True"),
        },
    }
    return outbound, name, host, port, uuid


def _parse_vmess(uri: str) -> tuple[dict, str, str, int, str]:
    payload = uri.split("://", 1)[1]
    decoded = base64.b64decode(
        payload + "=" * ((4 - len(payload) % 4) % 4)
    ).decode("utf-8", "replace")
    obj = json.loads(decoded)
    host = obj.get("add") or ""
    port = int(obj.get("port") or 0)
    name = obj.get("ps") or ""
    outbound = {
        "type": "vmess",
        "server": host,
        "server_port": port,
        "uuid": obj.get("id") or "",
        "security": obj.get("scy") or "auto",
        "alter_id": int(obj.get("aid") or 0),
    }
    network = obj.get("net") or "tcp"
    if network == "ws":
        outbound["transport"] = {
            "type": "ws",
            "path": obj.get("path") or "/",
            "headers": {"Host": obj.get("host") or host},
        }
    if (obj.get("tls") or "") in ("tls", "reality"):
        outbound["tls"] = {
            "enabled": True,
            "server_name": obj.get("sni") or obj.get("host") or host,
            "insecure": False,
        }
    return outbound, name, host, port, obj.get("id") or ""


_PARSERS = {
    "anytls": _parse_anytls,
    "hysteria2": _parse_hysteria2,
    "tuic": _parse_tuic,
    "vmess": _parse_vmess,
}


def parse_node(uri: str) -> ParsedNode | None:
    scheme = uri.split("://", 1)[0].lower()
    parser = _PARSERS.get(scheme)
    if parser is None:
        return None

    outbound, name, host, port, secret = parser(uri)
    if not host or not port:
        return None

    tag = _stable_tag(scheme, host, port, secret)
    outbound["tag"] = tag
    return ParsedNode(
        tag=tag,
        name=name,
        scheme=scheme,
        host=host,
        port=port,
        outbound=outbound,
    )


def parse_subscription(raw: bytes) -> list[ParsedNode]:
    nodes: list[ParsedNode] = []
    seen: set[str] = set()
    for uri in decode_subscription(raw):
        try:
            node = parse_node(uri)
        except Exception:  # noqa: BLE001
            continue
        if node is None or node.tag in seen:
            continue
        seen.add(node.tag)
        nodes.append(node)
    return nodes
