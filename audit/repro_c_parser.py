"""repro_c_parser.py — 订阅解析器对畸形/恶意输入的健壮性（离线，不联网）。

运行：cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe audit/repro_c_parser.py
"""

import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.services.proxy.parser import (  # noqa: E402
    MAX_NODES_PER_SUBSCRIPTION,
    decode_subscription,
    parse_node,
    parse_subscription,
)

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


def node(uri):
    return parse_node(uri)


# ---------- 1. 明文订阅 / base64 订阅 ----------
plain = "anytls://pw@example.com:8443#node-a\nvmess://xx\n#comment\n"
check("明文订阅按行解析", decode_subscription(plain.encode()) == [
    "anytls://pw@example.com:8443#node-a",
    "vmess://xx",
])
b64 = base64.b64encode(plain.encode()).decode()
check("标准 base64 订阅", len(decode_subscription(b64.encode())) == 2)
b64u = base64.urlsafe_b64encode(plain.encode()).decode().rstrip("=")
check("urlsafe base64 订阅（无 padding）", len(decode_subscription(b64u.encode())) == 2)

# 明文里带 base64 字母表字符也不能被误当 base64
plain2 = "tuic://uuid:pw@1.2.3.4:443#abc\n"
check(
    "明文优先于 base64（不被误解码）",
    decode_subscription(plain2.encode()) == ["tuic://uuid:pw@1.2.3.4:443#abc"],
)

# ---------- 2. host / port 白名单 ----------
cases = {
    "端口越界(70000)": "anytls://pw@example.com:70000#n",
    "端口为 0": "anytls://pw@example.com:0#n",
    "host 含空格": "anytls://pw@exa mple.com:443#n",
    "host 含换行注入": "anytls://pw@evil.com%0aX:443#n",
    "host 为空": "anytls://pw@:443#n",
    "缺少端口": "anytls://pw@example.com#n",
}
for name, uri in cases.items():
    got = node(uri)
    check(f"畸形节点被丢弃: {name}", got is None, f"got={got}")

ok = node("hysteria2://pw@ok.example.com:8443?sni=s.example.com#nice")
check("合法 hysteria2 通过", ok is not None and ok.port == 8443 and ok.host == "ok.example.com")

# ---------- 3. name 清洗：控制字符 + 长度 ----------
dirty = node("anytls://pw@example.com:443#" + ("a" * 500) + "%0d%0aX")
check("name 截断到 128", dirty is not None and len(dirty.name) == 128, str(len(dirty.name) if dirty else None))
check("name 无控制字符", dirty is not None and not any(ord(c) < 32 for c in dirty.name))

# ---------- 4. vmess 畸形载荷 ----------
bad_vmess = [
    "vmess://not-base64!!!",
    "vmess://" + base64.b64encode(b"[]").decode(),          # JSON 非对象
    "vmess://" + base64.b64encode(b'{"add":"h","port":70000,"id":"x"}').decode(),  # 端口越界
    "vmess://" + base64.b64encode(b'{"port":443,"id":"x"}').decode(),              # 缺 host
]
for uri in bad_vmess:
    check(f"vmess 畸形载荷不炸且被丢弃: {uri[:26]}", node(uri) is None)

good_vmess = "vmess://" + base64.b64encode(
    json.dumps({"add": "v.example.com", "port": 443, "id": "u-1", "ps": "vm " * 100,
                "net": "ws", "path": "/p", "host": "v.example.com", "tls": "tls"}).encode()
).decode()
gv = node(good_vmess)
check("合法 vmess 通过", gv is not None and gv.port == 443 and gv.scheme == "vmess")
check("vmess ps 名称被截断", gv is not None and len(gv.name) <= 128)

# ---------- 5. 数量上限 + 去重 ----------
many = "\n".join(f"anytls://pw@h{i}.example.com:443#n{i}" for i in range(MAX_NODES_PER_SUBSCRIPTION + 50))
nodes = parse_subscription(many.encode())
check("节点数受上限约束", len(nodes) == MAX_NODES_PER_SUBSCRIPTION, str(len(nodes)))

dup = "\n".join(["anytls://pw@same.example.com:443#a"] * 5)
check("同节点去重", len(parse_subscription(dup.encode())) == 1)

# ---------- 6. tag 稳定 + 安全字符集 ----------
a = node("tuic://uuid:pw@1.1.1.1:443#x")
b = node("tuic://uuid:pw@1.1.1.1:443#x")
check("tag 稳定可复现", a.tag == b.tag)
check("tag 只含安全字符", all(c.isalnum() for c in a.tag) and a.tag.startswith("n"), a.tag)

# 全部 outbound 都能被 json 序列化（防止把不可序列化对象塞进配置）
serializable = True
for item in [ok, gv, a]:
    try:
        json.dumps(item.outbound)
    except TypeError:
        serializable = False
check("outbound 可 JSON 序列化", serializable)

print()
if FAILED:
    print(f"RESULT: FAILED {len(FAILED)} -> {FAILED}")
    sys.exit(1)
print("RESULT: ALL PASS")
