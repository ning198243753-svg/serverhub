"""repro_c_config.py — sing-box 配置生成/落盘的注入面与权限（离线，不启进程）。

运行：cd /e/project/serverhub-audit && ./.venv/Scripts/python.exe audit/repro_c_config.py
"""

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.core.config import settings  # noqa: E402
from app.services.proxy.manager import manager  # noqa: E402

FAILED = []


def check(name, cond, detail=""):
    if cond:
        print(f"PASS  {name}")
    else:
        print(f"FAIL  {name}  {detail}")
        FAILED.append(name)


class FakeNode:
    def __init__(self, tag, config_json, node_id=1, name="node"):
        self.tag = tag
        self.config_json = config_json
        self.id = node_id
        self.name = name


def outbound(tag, server="ok.example.com", port=443, **extra):
    data = {
        "type": "anytls",
        "server": server,
        "server_port": port,
        "password": "pw",
        "tag": tag,
        "tls": {"enabled": True, "server_name": server, "insecure": False},
    }
    data.update(extra)
    return json.dumps(data, ensure_ascii=False)


# ---------- 1. 恶意 tag 不能进配置 ----------
evil_tags = ['n1"}]', "n1\n", "../../etc/passwd", "n1/*", "a" * 40, ""]
bad_nodes = [FakeNode(tag, outbound("n0"[:2])) for tag in evil_tags]
check(
    "_valid_nodes 过滤非法 tag",
    manager._valid_nodes(bad_nodes) == [],
    str([n.tag for n in manager._valid_nodes(bad_nodes)]),
)

# ---------- 2. config_json 被改成非白名单类型/坏结构 → 跳过 ----------
poisoned = [
    FakeNode("nabc1", json.dumps({"type": "direct", "server": "x", "server_port": 1, "tag": "nabc1"})),
    FakeNode("nabc2", json.dumps({"type": "anytls", "server": "", "server_port": 1, "tag": "nabc2"})),
    FakeNode("nabc3", json.dumps({"type": "anytls", "server": "x", "server_port": 70000, "tag": "nabc3"})),
    FakeNode("nabc4", "not-json"),
    FakeNode("nabc5", json.dumps(["list"])),
]
check(
    "_valid_nodes 过滤被污染的 config_json",
    manager._valid_nodes(poisoned) == [],
    str([n.tag for n in manager._valid_nodes(poisoned)]),
)

# ---------- 3. 恶意 server 串不会破坏配置结构（JSON 转义） ----------
inject = 'x.example.com","log":{"level":"debug"},"route":{"rules":[]},"junk":{"a":"'
node = FakeNode("n1234567890", outbound("n1234567890", server=inject))
config = manager._build_config([node])
serialized = json.dumps(config)
check("注入串保持为字符串值", config["outbounds"][0]["server"] == inject)
check("配置里 log.level 未被改写", config["log"]["level"] == "warn")
check(
    "配置里 route.rules 结构完好",
    config["route"]["rules"]
    == [
        {"inbound": ["slot-0"], "outbound": "slot-0-out"},
        {"inbound": ["proxy-test"], "outbound": "proxy-test-out"},
    ],
)
check("注入串没有新增顶层键", set(config) == {
    "log", "dns", "inbounds", "outbounds", "route", "experimental"
}, str(set(config)))
check(
    "重新解析后配置仍合法 JSON",
    json.loads(serialized)["outbounds"][0]["server"] == inject,
)

# ---------- 4. 无合法节点时明确报错（而不是写出半截配置） ----------
try:
    manager._build_config([FakeNode("bad tag!", outbound("bad tag!"))])
    check("无合法节点时抛错", False)
except RuntimeError as exc:
    check("无合法节点时抛错", "没有可写入配置的合法节点" in str(exc), str(exc))

# ---------- 5. 配置落盘权限 0600 + 原子写 ----------
with tempfile.TemporaryDirectory() as tmp:
    old_dir = settings.proxy_data_dir
    settings.proxy_data_dir = str(Path(tmp) / "singbox")
    try:
        path = manager._write_config(config)
        mode = stat.S_IMODE(os.stat(path).st_mode)
        print(f"      config.json mode = {oct(mode)} (platform={sys.platform})")
        check("配置文件已写出", path.is_file())
        check("配置文件内容是合法 JSON", json.loads(path.read_text("utf-8"))["log"]["level"] == "warn")
        check("无残留临时文件", not path.with_suffix(".json.tmp").exists())
        if os.name == "posix":
            check("配置文件权限 0600", mode == 0o600, oct(mode))
            dir_mode = stat.S_IMODE(os.stat(path.parent).st_mode)
            check("配置目录权限 0700", dir_mode == 0o700, oct(dir_mode))
        else:
            print("      SKIP  POSIX 权限位断言（Windows 下 chmod 只映射只读位）")
        # 再写一次覆盖（旧文件存在时应原子替换）
        path2 = manager._write_config({**config, "log": {"level": "error"}})
        check("重复写入覆盖成功", json.loads(path2.read_text("utf-8"))["log"]["level"] == "error")
    finally:
        settings.proxy_data_dir = old_dir

# ---------- 6. 端口校验 ----------
old_base, old_slots, old_clash = (
    settings.proxy_slot_base_port,
    settings.proxy_max_slots,
    settings.proxy_clash_port,
)
try:
    settings.proxy_slot_base_port = 65533
    settings.proxy_max_slots = 5
    manager.test_port = settings.proxy_slot_base_port + settings.proxy_max_slots
    try:
        manager._validate_ports()
        check("端口越界被拦截", False)
    except RuntimeError as exc:
        check("端口越界被拦截", "非法" in str(exc), str(exc))

    settings.proxy_slot_base_port = 21001
    settings.proxy_max_slots = 5
    manager.test_port = settings.proxy_clash_port  # 故意撞 Clash 端口
    try:
        manager._validate_ports()
        check("端口重复被拦截", False)
    except RuntimeError as exc:
        check("端口重复被拦截", "重复" in str(exc), str(exc))
finally:
    settings.proxy_slot_base_port = old_base
    settings.proxy_max_slots = old_slots
    settings.proxy_clash_port = old_clash
    manager.test_port = settings.proxy_slot_base_port + settings.proxy_max_slots

print()
if FAILED:
    print(f"RESULT: FAILED {len(FAILED)} -> {FAILED}")
    sys.exit(1)
print("RESULT: ALL PASS")
