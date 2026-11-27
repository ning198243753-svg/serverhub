"""repro_c_redgreen.py — 红/绿证据：用修复前的基线提交复现缺陷。

注意：基线固定为 `8471e54`（仓库发布提交），**不要用 HEAD** ——
修复一旦被提交，HEAD 就是「已修复」版本，RED 断言会全部变成假失败。

不修改工作区：用 `git show HEAD:<path>` 把旧文件读进临时模块执行，
对比「旧行为（红）」与「新行为（绿）」。全程离线、不起进程。

运行：cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe audit/repro_c_redgreen.py
"""

import base64
import json
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


BASELINE = "8471e54"  # 修复前的发布提交，RED 断言的对照基线


def load_head(path: str, name: str):
    src = subprocess.run(
        ["git", "show", f"{BASELINE}:{path}"],
        cwd=ROOT, capture_output=True, text=True, check=True,
        # 源码是 UTF-8；Windows 默认按 GBK 解码会在注释里直接 UnicodeDecodeError
        encoding="utf-8", errors="replace",
    ).stdout
    module = types.ModuleType(name)
    module.__file__ = str(ROOT / path)
    exec(compile(src, f"{BASELINE}:{path}", "exec"), module.__dict__)  # noqa: S102
    return module


old_parser = load_head("app/services/proxy/parser.py", "old_parser")
old_manager = load_head("app/services/proxy/manager.py", "old_manager")

import app.services.proxy.manager as new_manager  # noqa: E402
import app.services.proxy.parser as new_parser  # noqa: E402


class FakeNode:
    def __init__(self, tag, config_json, node_id=1, name="n"):
        self.tag = tag
        self.config_json = config_json
        self.id = node_id
        self.name = name


def outbound(tag):
    return json.dumps({
        "type": "anytls", "server": "h.example.com", "server_port": 443,
        "password": "pw", "tag": tag,
    })


def vmess(port):
    payload = base64.b64encode(json.dumps({
        "add": "h.example.com", "port": port, "id": "u-1",
    }).encode()).decode()
    return f"vmess://{payload}"


# ---------- 红：旧解析器接受越界/负数端口（vmess 路径无边界）；绿：拒绝 ----------
# 注：anytls/hysteria2/tuic 走 urlparse.port，越界会抛 ValueError（被上游 try 吞掉），
# 真正没有边界的是 vmess 的 `int(obj.get("port") or 0)`。
for port in (70000, -1):
    old_node = old_parser.parse_node(vmess(port))
    new_node = new_parser.parse_node(vmess(port))
    check(
        f"红：修复前接受 vmess 非法端口 {port}（会写进 sing-box 配置）",
        old_node is not None and old_node.port == port,
        f"old={old_node}",
    )
    check(f"绿：修复后丢弃 vmess 非法端口 {port}", new_node is None)

# ---------- 红：旧解析器接受含空格的 host；绿：拒绝 ----------
bad_host_uri = "anytls://pw@exa mple.com:443#n"
old_host = old_parser.parse_node(bad_host_uri)
new_host = new_parser.parse_node(bad_host_uri)
check(
    "红：修复前接受含空格的 host",
    old_host is not None and " " in old_host.host,
    f"old={old_host.host if old_host else None}",
)
check("绿：修复后丢弃含空格的 host", new_host is None)

# ---------- 红：旧解析器保留控制字符 name；绿：清洗 ----------
dirty = "anytls://pw@example.com:443#abc%0d%0aX"
old_dirty = old_parser.parse_node(dirty)
new_dirty = new_parser.parse_node(dirty)
check(
    "红：修复前 name 含 CR/LF",
    old_dirty is not None and ("\r" in old_dirty.name or "\n" in old_dirty.name),
    repr(old_dirty.name if old_dirty else None),
)
check(
    "绿：修复后 name 无控制字符",
    new_dirty is not None and not any(ord(c) < 32 for c in new_dirty.name),
)

# ---------- 红：旧配置生成接受恶意 tag；绿：过滤 ----------
evil_tag = 'n1"}]'
evil = FakeNode(evil_tag, outbound(evil_tag))
try:
    old_cfg = old_manager.SingBoxManager()._build_config([evil])
    old_tags = [o.get("tag") for o in old_cfg["outbounds"]]
    red = evil_tag in old_tags
except Exception as exc:  # noqa: BLE001
    red = False
    print(f"      (旧版本直接抛错: {type(exc).__name__})")
check("红：修复前把含引号/大括号的 tag 写进配置", red)

mgr = new_manager.SingBoxManager()
check("绿：修复后 _valid_nodes 过滤该 tag", mgr._valid_nodes([evil]) == [])
try:
    mgr._build_config([evil])
    check("绿：修复后无合法节点时抛错", False)
except RuntimeError:
    check("绿：修复后无合法节点时抛错", True)

# ---------- 红：旧版本没有 0600 原子写 / 线程化孤儿清理的入口 ----------
check("红：修复前 manager 无 _write_config（无 0600/原子写）",
      not hasattr(old_manager.SingBoxManager, "_write_config"))
check("绿：修复后 manager 有 _write_config",
      hasattr(new_manager.SingBoxManager, "_write_config"))
check("红：修复前无 _kill_orphan_async（同步阻塞事件循环）",
      not hasattr(old_manager.SingBoxManager, "_kill_orphan_async"))
check("绿：修复后存在 _kill_orphan_async",
      hasattr(new_manager.SingBoxManager, "_kill_orphan_async"))

print()
if FAILED:
    print(f"RESULT: FAILED {len(FAILED)} -> {FAILED}")
    sys.exit(1)
print("RESULT: ALL PASS（红/绿均符合预期）")
