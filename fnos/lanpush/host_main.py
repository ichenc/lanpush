# -*- coding: utf-8 -*-
"""
LANPush 主控端
- 提供网页控制台（默认 http://本机IP:8080）
- 管理被控端在线状态、文件仓库、分发任务
- 通过 HTTP Range 支持断点续传，UDP 广播供被控端自动发现
"""
import atexit
import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from tray import tray_available, run_tray, stop_tray, IDI_INFORMATION, IDI_WARNING

VERSION = "1.4.6"
APP_NAME = "LANPush"
DISCOVERY_PORT = 8099      # 主控 -> 被控，广播
DISCOVERY_REPLY_PORT = 8098  # 被控 -> 主控，主动询问
CHUNK = 1024 * 1024
AGENT_ONLINE_SECONDS = 15
LOW_DISK_BYTES = 10 * 1024 * 1024 * 1024  # 被控端可用空间告警阈值
MAX_UPLOAD_BYTES = int(os.environ.get("LANPUSH_MAX_UPLOAD") or str(2 * 1024 * 1024 * 1024))
MAX_TASK_FILES = 20000

# 命令行参数需在模块初始化前解析，确保 --data / --repo / --port 对全局路径生效
_PARSER = argparse.ArgumentParser(description="LANPush 主控端")
_PARSER.add_argument("--port", type=int, default=0, help="TCP 监听端口")
_PARSER.add_argument("--data", default="", help="运行数据目录")
_PARSER.add_argument("--repo", default="", help="待分发文件仓库")
_PARSER.add_argument("--socket", default="", help="统一网关 Unix Socket 路径")
_PARSER.add_argument("--gateway", action="store_true", help="从飞牛统一网关提供控制台")
_PARSER.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
BOOT_ARGS = _PARSER.parse_args()

# 实际监听端口（可能被顺延），广播和接口一律用它
ACTIVE_PORT = int(BOOT_ARGS.port or os.environ.get("LANPUSH_PORT") or os.environ.get("TRIM_SERVICE_PORT") or 8080)
# fnOS 统一网关前缀（同时保留独立 TCP 端口供被控端发现与下载）
GATEWAY_PREFIX = os.environ.get("LANPUSH_GATEWAY_PREFIX") or "/app/lanpush"
GATEWAY_MODE = bool(BOOT_ARGS.gateway or BOOT_ARGS.socket or os.environ.get("LANPUSH_GATEWAY") == "1")
NAS_MODE = bool(os.environ.get("TRIM_APPNAME") or os.environ.get("LANPUSH_NAS_MODE"))
# 访问控制（v1.2.0 起不再使用访问令牌）：
# - 经 fnOS 统一网关（/app/lanpush）进入的请求，由 fnOS 自身的 NAS 登录态保护
#   （网关校验会话后才转发，并注入 X-Trim-Userid 身份头）
# - 直连 TCP 端口的请求视为「可信内网」访问，不做鉴权
# 因此管理接口的鉴权依据是「是否经过网关」，而不是共享密钥。


# ---------------------------------------------------------------- 基础工具
def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE = base_dir()


def _ensure_dir(p: Path) -> Path:
    """确保目录可写；不可写时回退到临时目录，避免启动即崩（fnOS 权限/目录未建场景）"""
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".w"
        probe.write_text("1", encoding="utf-8")
        probe.unlink()
        return p
    except Exception as e:
        import tempfile

        fb = Path(tempfile.gettempdir()) / "lanpush" / p.name
        try:
            fb.mkdir(parents=True, exist_ok=True)
        except Exception:
            fb = BASE / "data"
            fb.mkdir(parents=True, exist_ok=True)
        print("目录不可写（%s：%s），已回退到 %s" % (p, e, fb), file=sys.stderr)
        return fb


DATA = _ensure_dir(Path(
    BOOT_ARGS.data
    or os.environ.get("LANPUSH_DATA")
    or os.environ.get("TRIM_PKGVAR")
    or (BASE / "data")
).expanduser())


def _default_repo() -> Path:
    env = BOOT_ARGS.repo or os.environ.get("LANPUSH_REPO")
    if env:
        return Path(env).expanduser()
    shares = os.environ.get("TRIM_DATA_SHARE_PATHS") or ""
    first = next((s for s in shares.split(":") if s.strip()), "")
    if first:
        return Path(first).expanduser()
    return BASE / "待分发"


CONFIG_PATH = DATA / "host_config.json"
HISTORY_PATH = DATA / "history.json"   # 传输历史：按电脑分组展示，长期保留
HISTORY_LIMIT = 800                    # 最多保留的记录条数
RELEASE_PATH = DATA / "release.json"   # 已发布的新版被控端信息（版本 / SHA-256 / 大小）
RELEASE_EXE = DATA / "LANPush-Agent.exe"  # 新版被控端安装包
UPGRADE_PATH = DATA / "upgrades.json"  # 远程升级任务记录，长期保留
AGENTS_PATH = DATA / "agents.json"      # 设备注册表：主控重启后离线设备不丢失
WOL_PATH = DATA / "wol.json"           # 网络唤醒自定义设备（未装被控端的电脑也可以唤醒）

DEFAULT_CONFIG = {
    "port": ACTIVE_PORT,
    "repo": str(_default_repo()),
    "autoOpenBrowser": True,
}


def load_json(path: Path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: Path, obj):
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception as e:
        print("写入 %s 失败：%s" % (path, e), file=sys.stderr)


def msgbox(text: str, title: str = APP_NAME):
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    except Exception:
        print(text)


# ---------------------------------------------------------------- 运行日志
# 主控端运行日志：内存环形缓冲（供网页实时查看）+ 滚动落盘（重启后仍可查）
RUNTIME_LOG = []          # 最近若干条 [{time, level, msg}]
RUNTIME_LOG_MAX = 2000    # 内存中最多保留的条数
RUNTIME_LOG_FILE = DATA / "runtime.log"
RUNTIME_LOG_FILE_MAX = 2 * 1024 * 1024   # 落盘文件上限（2 MB），超出自动截断


def rlog(msg: str, level: str = "info") -> None:
    """写一条运行日志（同时输出到控制台）。"""
    ts = time.time()
    entry = {"time": ts, "level": level, "msg": str(msg)[:600]}
    try:
        with LOCK:
            RUNTIME_LOG.append(entry)
            if len(RUNTIME_LOG) > RUNTIME_LOG_MAX:
                del RUNTIME_LOG[:len(RUNTIME_LOG) - RUNTIME_LOG_MAX]
    except Exception:
        pass
    try:
        print("[%s] %s" % (time.strftime("%H:%M:%S", time.localtime(ts)), msg), flush=True)
    except Exception:
        pass
    # 异步落盘，避免阻塞主流程
    try:
        threading.Thread(target=_rlog_flush, args=(entry,), daemon=True).start()
    except Exception:
        pass


def _rlog_flush(entry: dict) -> None:
    try:
        if RUNTIME_LOG_FILE.exists() and RUNTIME_LOG_FILE.stat().st_size > RUNTIME_LOG_FILE_MAX:
            # 超过上限时保留后半段
            raw = RUNTIME_LOG_FILE.read_bytes()
            RUNTIME_LOG_FILE.write_bytes(raw[len(raw) // 2:])
        line = "%s\t%s\t%s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry["time"])),
            entry["level"], entry["msg"])
        with open(RUNTIME_LOG_FILE, "a", encoding="utf-8") as fh:
            fh.write(line)
    except Exception:
        pass


def runtime_log_tail(limit: int = 300) -> list:
    """取最近若干条运行日志（供网页展示）。"""
    limit = max(1, min(limit, RUNTIME_LOG_MAX))
    try:
        with LOCK:
            return list(RUNTIME_LOG[-limit:])
    except Exception:
        return list(RUNTIME_LOG[-limit:])


def runtime_log_file_tail(limit: int = 300) -> list:
    """从落盘文件里读最近若干条（主控端刚重启、内存里还没内容时用）。"""
    try:
        if not RUNTIME_LOG_FILE.exists():
            return []
        raw = RUNTIME_LOG_FILE.read_text(encoding="utf-8", errors="ignore")
        lines = [x for x in raw.splitlines() if x.strip()]
        out = []
        for ln in lines[-limit:]:
            parts = ln.split("\t", 2)
            if len(parts) == 3:
                out.append({
                    "timeText": parts[0],
                    "level": parts[1],
                    "msg": parts[2],
                })
        return out
    except Exception:
        return []


def clear_runtime_log() -> int:
    """清空运行日志（内存 + 文件），返回清掉的条数。"""
    n = 0
    try:
        with LOCK:
            n = len(RUNTIME_LOG)
            RUNTIME_LOG.clear()
    except Exception:
        pass
    try:
        if RUNTIME_LOG_FILE.exists():
            RUNTIME_LOG_FILE.unlink()
    except Exception:
        pass
    return n


def lan_ip() -> str:
    """默认路由网段的本机 IP（用于页面显示）"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        try:
            s.close()
        except Exception:
            pass


def ip_to(target: str) -> str:
    """到指定目标时本机使用的源 IP —— 比 lan_ip 更可靠（多网卡/虚拟网卡场景）"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 9))
        return s.getsockname()[0]
    except Exception:
        return lan_ip()
    finally:
        try:
            s.close()
        except Exception:
            pass


def local_broadcasts():
    """本机所有网卡的广播地址，确保多网卡时每个网段都发到"""
    ips = {"255.255.255.255"}
    targets = {"8.8.8.8", "10.255.255.255"}
    for t in list(targets):
        ips.add(ip_to(t))
    try:
        info = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        for item in info:
            ip = item[4][0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
    except Exception:
        pass
    out = set()
    for ip in ips:
        if ip == "255.255.255.255":
            out.add(ip)
            continue
        parts = ip.split(".")
        if len(parts) == 4:
            out.add(".".join(parts[:3]) + ".255")
    return sorted(out)


def discovery_info(peer_ip: str = "") -> dict:
    """发现应答；url 一律使用到对端的源 IP，避免多网卡/虚拟网卡给错地址"""
    ip = ip_to(peer_ip) if peer_ip else lan_ip()
    return {
        "service": "lanpush",
        "name": socket.gethostname(),
        "url": "http://%s:%d" % (ip, ACTIVE_PORT),
        "port": ACTIVE_PORT,
        "ver": VERSION,
    }


def discovery_payload():
    return json.dumps(discovery_info()).encode("utf-8")


def discovery_loop():
    """主控 -> 被控：UDP 广播，每 3 秒一次；每轮刷新广播地址以适应网络变化"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        pass
    while True:
        for b in local_broadcasts():
            # 每个广播地址使用「到该网段的源 IP」，多网卡时不会给错地址
            probe = "8.8.8.8" if b == "255.255.255.255" else (b.rsplit(".", 1)[0] + ".1")
            payload = json.dumps(discovery_info(probe)).encode("utf-8")
            try:
                sock.sendto(payload, (b, DISCOVERY_PORT))
            except Exception:
                pass
        time.sleep(3)


def discovery_reply_loop():
    """被控 -> 主控：主动询问时单播回复，绕开被控端无法接收广播的环境"""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    except Exception:
        pass
    try:
        sock.bind(("0.0.0.0", DISCOVERY_REPLY_PORT))
    except Exception:
        return
    while True:
        try:
            data, addr = sock.recvfrom(2048)
        except Exception:
            time.sleep(1)
            continue
        try:
            info = json.loads(data.decode("utf-8"))
        except Exception:
            continue
        if info.get("service") != "lanpush" or not info.get("hello"):
            continue
        # 关键：用「到该被控端的源 IP」回复，避免多网卡时给错地址
        src = ip_to(addr[0])
        reply = json.dumps(discovery_info(addr[0])).encode("utf-8")
        try:
            sock.sendto(reply, addr)
        except Exception:
            pass


def safe_name(name: str) -> str:
    name = (name or "").replace("\\", "/").split("/")[-1].strip()
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name)
    if name in ("", ".", ".."):
        name = "unnamed"
    return name[:180]


def safe_rel(name: str) -> str:
    """仓库内相对路径：保留子目录结构，剔除越界与非法字符；非法返回空串"""
    raw = (name or "").replace("\\", "/").strip()
    parts = []
    for seg in raw.split("/"):
        seg = seg.strip()
        if not seg or seg == ".":
            continue
        if seg == "..":
            return ""
        seg = re.sub(r'[<>:"|?*\x00-\x1f]', "_", seg)
        if seg in ("", ".", ".."):
            return ""
        parts.append(seg[:180])
    return "/".join(parts)[:400]


def human(n) -> str:
    try:
        n = float(n)
    except Exception:
        return "-"
    if n < 0:
        return "无法获取"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "-"


# ---------------------------------------------------------------- 状态
CFG = dict(DEFAULT_CONFIG)
_saved = load_json(CONFIG_PATH, {})
if isinstance(_saved, dict):
    CFG.update(_saved)
# 环境变量优先级最高；否则沿用配置文件，最后回退到 exe 旁的"待分发"。
# 不再无条件把 repo 覆盖成 BASE/待分发：fnOS 共享目录与自定义仓库必须生效。
if os.environ.get("LANPUSH_REPO") or os.environ.get("TRIM_DATA_SHARE_PATHS"):
    CFG["repo"] = str(_default_repo())
elif not CFG.get("repo"):
    CFG["repo"] = str(BASE / "待分发")
if os.environ.get("LANPUSH_PORT") or os.environ.get("TRIM_SERVICE_PORT"):
    CFG["port"] = ACTIVE_PORT
try:
    CFG["port"] = int(CFG.get("port") or 8080)
except Exception:
    CFG["port"] = 8080
REPO = _ensure_dir(Path(CFG["repo"]).expanduser())
save_json(CONFIG_PATH, CFG)

LOCK = threading.RLock()
AGENTS = {}       # id -> {name, ip, last, saveDir, free}
_AGENTS_DIRTY = False  # 设备注册表有改动，待落盘
TASKS = {}        # tid -> task —— 仅本次运行有效，不落盘（重启主控即清空）
TASK_ORDER = []
HISTORY = []      # 传输历史记录，落盘到 history.json，长期保留
HISTORY_INDEX = {}  # (tid, aid, file) -> 记录，避免心跳重复上报产生重复条目
_HISTORY_DIRTY = False
RELEASE = load_json(RELEASE_PATH, None)  # dict or None：{version, size, sha256, uploadedAt, notes}
UPGRADES = load_json(UPGRADE_PATH, [])   # 远程升级任务记录（最新在前）
UPGRADE_PENDING = {}  # aid -> 待下发升级指令，心跳时随 /api/sync 返回
POWER_CMDS = {}       # aid -> 待下发的电源指令（shutdown / restart），心跳时取走并清除
# 静默更新：开启后，所有被控端（含离线设备）上线即自动替换到最新版本，
# 全程无需用户确认。批次本身复用 UPGRADES 机制，只是 scope 标记为「静默」。
SILENT = {"enabled": False, "version": "", "batchId": ""}
# 主控端自带的被控端升级包（v1.4.2 起构建时嵌入 exe / fpk），启动时自动发布并静默升级
BUNDLED = {"path": "", "version": ""}
BUNDLED_PATTERN = re.compile(r"^LANPush-Agent-(\d+(?:\.\d+){1,3})\.exe$", re.I)


def _netmask_for(ip: str) -> str:
    """探测某个 IP 所在子网的掩码。

    优先用 ioctl 直接问内核要（SIOCGIFNETMASK），不依赖任何本地化文本；
    Windows 无此 ioctl 时退回解析 ipconfig /all（按「冒号后是 IP 格式」匹配，
    不依赖「子网掩码」这类会被本地化成乱码的关键词）。
    """
    ip = str(ip or "")
    if not ip:
        return "255.255.255.255"

    # 1) ioctl：Linux/macOS 通用
    try:
        import fcntl
        import struct

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = socket.inet_aton(ip)
            # struct ifreq: 16 字节名称 + sockaddr_in
            ifreq = struct.pack("16sH14s", b"lo", 0, packed)[:16] + packed
            mask = fcntl.ioctl(s.fileno(), 0x891B, ifreq[16:20])  # SIOCGIFNETMASK
            return socket.inet_ntoa(mask)
        finally:
            s.close()
    except Exception:
        pass

    # 2) Windows：解析 ipconfig /all
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["ipconfig", "/all"], capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout or b""
            if isinstance(out, bytes):
                # Windows 中文版 ipconfig 是 GBK 编码，先试 UTF-8 再退回 GBK；
                # IP 与掩码本身是 ASCII，两种编码都能正确解析出来。
                text = out.decode("utf-8", "ignore")
                if ip not in text:
                    text = out.decode("gbk", "ignore")
            else:
                text = str(out)
            if ip in text:
                m = _mask_near_ip(text, ip)
                if m:
                    return m
        except Exception:
            pass

    # 3) Linux/macOS：解析 ip route
    try:
        out = subprocess.run(["ip", "-4", "route", "get", ip],
                             capture_output=True, text=True).stdout or ""
        m = re.search(r"(\d+\.\d+\.\d+\.\d+/\d+)", out)
        if m:
            prefix = int(m.group(1).split("/")[1])
            mask = (0xFFFFFFFF << (32 - prefix)) & 0xFFFFFFFF
            return "%d.%d.%d.%d" % (
                (mask >> 24) & 0xFF, (mask >> 16) & 0xFF, (mask >> 8) & 0xFF, mask & 0xFF)
    except Exception:
        pass
    return "255.255.255.255"


def _mask_near_ip(text: str, ip: str) -> str:
    """在 ipconfig 文本里找到 ip 所在行，并取其下方第一个形如 a.b.c.d 的掩码。

    ipconfig 的布局是：
        IPv4 地址 . . . . . . . . . . . . : 192.168.1.17(首选)
        子网掩码  . . . . . . . . . . . . : 255.255.255.0
    两行的冒号后半段都是 IP 格式，所以不依赖任何中文/英文关键词。
    """
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if ip not in line:
            continue
        for j in range(i + 1, min(i + 6, len(lines))):
            nxt = lines[j]
            if ":" not in nxt:
                break
            val = nxt.split(":", 1)[-1].strip()
            # 去掉 (首选)/(Preferred) 之类后缀
            val = re.split(r"[(（]", val)[0].strip()
            if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", val):
                parts = val.split(".")
                if all(0 <= int(x) <= 255 for x in parts):
                    return val
    return ""


def broadcast_of(ip: str, netmask: str) -> str:
    """按 IP 与子网掩码算子网广播地址（参考 UpSnap 的 getBroadcastIp）。"""
    try:
        a = [int(x) for x in str(ip).split(".")]
        m = [int(x) for x in str(netmask).split(".")]
        if len(a) != 4 or len(m) != 4:
            return "255.255.255.255"
        return ".".join(str(a[i] | (255 ^ m[i])) for i in range(4))
    except Exception:
        return "255.255.255.255"


def magic_packet(mac: str) -> bytes:
    """构造 WoL 魔术包：6×0xFF + 16×MAC，共 102 字节。"""
    raw = re.sub(r"[^0-9A-Fa-f]", "", str(mac or ""))
    if len(raw) != 12:
        raise ValueError("MAC 地址无效：%s" % mac)
    return b"\xff" * 6 + bytes.fromhex(raw) * 16


def send_magic_packet(mac: str, device_ip: str = "", netmask: str = "") -> dict:
    """发送 Wake-on-LAN 魔术包。

    实现参考开源项目 UpSnap（seriousm4x/UpSnap）的做法，
    一次唤醒同时发往多个目的地，兼容各种网络环境：

    1. 子网定向广播 <bcast>:9 与 <bcast>:7
       —— 由设备 IP + 子网掩码算出，比 255.255.255.255 更容易被路由器放行
    2. 设备单播 <ip>:9 与 <ip>:7
       —— 跨网段/路由网络下最有效的送达方式
    3. 全局广播 255.255.255.255:9 与 :7
       —— 兜底

    netmask 优先用被控端上报的值；没有则本机探测（只能探到本机网段）。

    返回 {"ok": bool, "dests": [...]}。
    """
    try:
        pkt = magic_packet(mac)
    except ValueError:
        return {"ok": False, "dests": [], "error": "MAC 地址无效：%s" % mac}

    dests = []
    if device_ip:
        mask = str(netmask or "").strip()
        if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", mask):
            mask = _netmask_for(device_ip)
        bcast = broadcast_of(device_ip, mask)
        dests += ["%s:9" % bcast, "%s:7" % bcast]
        dests += ["%s:9" % device_ip, "%s:7" % device_ip]
    dests += ["255.255.255.255:9", "255.255.255.255:7"]

    ok = False
    sent = []
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for d in dests:
            host, _, port = d.rpartition(":")
            try:
                sock.sendto(pkt, (host, int(port)))
                sent.append(d)
                ok = True
            except Exception:
                continue
    finally:
        sock.close()
    return {"ok": ok, "dests": sent}


def hist_key(r):
    return (str(r.get("tid") or ""), str(r.get("aid") or ""), str(r.get("file") or ""))


# ---------------- 网络唤醒：自定义设备 ----------------
# 参考开源项目 UpSnap：除了已装被控端的设备，还允许手工录入
# 任意局域网主机的 MAC/IP（比如没装被控端的电脑、打印机、NAS），
# 一键发送魔术包，并在发送后用 ping 检测是否真的醒了。
WOL_CUSTOM = []  # [{id, name, mac, ip, addedAt}]


def save_wol():
    save_json(WOL_PATH, WOL_CUSTOM)


def load_wol():
    global WOL_CUSTOM
    data = load_json(WOL_PATH, [])
    if not isinstance(data, list):
        data = []
    WOL_CUSTOM = []
    for x in data:
        if not isinstance(x, dict):
            continue
        mac = re.sub(r"[^0-9A-Fa-f]", "", str(x.get("mac") or "")).upper()
        if len(mac) != 12:
            continue
        WOL_CUSTOM.append({
            "id": str(x.get("id") or ("W%08x" % int(time.time() * 1000))),
            "name": str(x.get("name") or "自定义设备")[:64],
            "mac": "-".join(mac[i:i + 2] for i in range(0, 12, 2)),
            "ip": str(x.get("ip") or "")[:64],
            "addedAt": float(x.get("addedAt") or 0),
        })


def ping_host(ip: str) -> bool:
    """用系统 ping 探测主机是否在线（UpSnap 的做法；ICMP 比 TCP 端口更通用）。"""
    ip = str(ip or "").strip()
    if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
        return False
    if sys.platform == "win32":
        cmd = ["ping", "-n", "1", "-w", "1500", ip]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        cmd = ["ping", "-c", "1", "-W", "2", ip]
        flags = 0
    try:
        r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           timeout=6, creationflags=flags)
        return r.returncode == 0
    except Exception:
        return False


def time_text(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or time.time()))


def load_history():
    data = load_json(HISTORY_PATH, [])
    if not isinstance(data, list):
        return
    with LOCK:
        for r in data:
            if not isinstance(r, dict) or not r.get("aid") or not r.get("file"):
                continue
            key = hist_key(r)
            if key in HISTORY_INDEX:
                continue
            r.setdefault("tid", "")
            r.setdefault("name", r.get("aid"))
            r.setdefault("status", "done")
            r.setdefault("size", 0)
            r["time"] = r.get("time") or 0
            r["timeText"] = r.get("timeText") or time_text(r["time"])
            HISTORY.append(r)
            HISTORY_INDEX[key] = r
        trim_history()


def trim_history():
    if len(HISTORY) > HISTORY_LIMIT:
        dropped = HISTORY[:-HISTORY_LIMIT]
        HISTORY[:] = HISTORY[-HISTORY_LIMIT:]
        for r in dropped:
            HISTORY_INDEX.pop(hist_key(r), None)


def save_history():
    global _HISTORY_DIRTY
    with LOCK:
        items = list(HISTORY[-HISTORY_LIMIT:])
        _HISTORY_DIRTY = False
    save_json(HISTORY_PATH, items)


def history_flush_loop():
    """合并高频进度上报的落盘，避免大文件夹分发时每个文件都全量重写 history.json"""
    global _HISTORY_DIRTY
    while True:
        time.sleep(2)
        if _HISTORY_DIRTY:
            try:
                save_history()
            except Exception as e:
                print("历史落盘失败：%s" % e, file=sys.stderr)


def record_history(tid, aid, name, file, status, size):
    """被控端每报出一个文件的最终状态时记一条；同一文件状态没变化则不重复写。"""
    global _HISTORY_DIRTY
    key = (str(tid), str(aid), str(file))
    ts = time.time()
    with LOCK:
        r = HISTORY_INDEX.get(key)
        if r and r.get("status") == status:
            return False
        if r:
            r.update({
                "status": status, "time": ts, "timeText": time_text(ts),
                "name": name or r.get("name") or aid, "size": size or r.get("size") or 0,
            })
        else:
            r = {
                "tid": str(tid), "aid": str(aid), "name": name or str(aid),
                "file": str(file), "status": status, "size": int(size or 0),
                "time": ts, "timeText": time_text(ts),
            }
            HISTORY.append(r)
            HISTORY_INDEX[key] = r
            trim_history()
        _HISTORY_DIRTY = True
    return True


def clear_task_progress():
    """只清内存里的本次进度，文件传输不受影响。"""
    with LOCK:
        n = len(TASK_ORDER)
        TASKS.clear()
        TASK_ORDER.clear()
    return n


def clear_history_records():
    with LOCK:
        n = len(HISTORY)
        HISTORY.clear()
        HISTORY_INDEX.clear()
    save_history()
    return n


_DIR_CACHE = {}   # name -> (computed_at, size, count)


def rel_to_repo(full: Path) -> str:
    """计算文件相对仓库根的路径；仓库路径含 8.3 短名或软链时也不会失败"""
    try:
        rel = os.path.relpath(os.path.realpath(str(full)), os.path.realpath(str(REPO)))
    except Exception:
        return ""
    rel = rel.replace("\\", "/")
    return "" if rel.startswith("..") else rel


def within_repo(path: Path) -> bool:
    """判断路径是否真的位于仓库内（防止 ../ 越界）"""
    try:
        target = os.path.realpath(str(path))
        root = os.path.realpath(str(REPO))
        return target == root or target.startswith(root + os.sep)
    except Exception:
        return False


def walk_files(root: Path):
    """递归列出目录下的文件（跳过传输临时目录），返回 [(相对路径, 完整路径, 大小, mtime)]"""
    out = []
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d != ".lanpush_tmp"]
        for fn in files:
            full = Path(cur) / fn
            if fn.endswith(".part") or fn.endswith(".meta"):
                continue
            try:
                st = full.stat()
            except Exception:
                continue
            rel = rel_to_repo(full)
            if not rel:
                continue
            out.append((rel, full, st.st_size, int(st.st_mtime)))
    return out


def dir_stat(p: Path, ttl=8.0):
    """目录大小做缓存，避免每秒轮询都去遍历大盘"""
    now = time.time()
    hit = _DIR_CACHE.get(p.name)
    if hit and now - hit[0] < ttl:
        return hit[1], hit[2]
    size = 0
    cnt = 0
    for _rel, _full, s, _mt in walk_files(p):
        size += s
        cnt += 1
    _DIR_CACHE[p.name] = (now, size, cnt)
    return size, cnt


def repo_list():
    out = []
    try:
        items = sorted(REPO.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        for p in items:
            if p.name.startswith(".lanpush"):
                continue
            if p.is_dir():
                size, cnt = dir_stat(p)
                out.append({"name": p.name, "size": size, "isDir": True, "count": cnt})
            elif p.is_file() and not p.name.endswith(".uploading"):
                try:
                    out.append({"name": p.name, "size": p.stat().st_size, "isDir": False, "count": 1})
                except Exception:
                    pass
    except Exception:
        pass
    return out


def agent_online(a) -> bool:
    return (time.time() - a.get("last", 0)) < AGENT_ONLINE_SECONDS


def next_tid() -> str:
    return "T" + time.strftime("%Y%m%d%H%M%S") + str(int(time.time() * 1000) % 1000).zfill(3)


def bump_patch(ver: str) -> str:
    m = re.match(r"^(\d+\.\d+\.)(\d+)$", ver or "")
    return (m.group(1) + str(int(m.group(2)) + 1)) if m else "1.0.3"


# 被控端支持「心跳下发 update 指令」的最早版本。
# v1.0.3 之前的被控端（v1.0.1 / v1.0.2）只解析 heartbeat 里的 server + tasks，
# 完全不认 update 字段，因此永远无法被远程升级 —— 必须先人工换一次 exe。
# v1.4.5 起：自动升级要求被控端 ≥ v1.4.5（该版本起升级改为旧进程直启新版 +
# 健康检查 + 看门狗回滚，老版本 ≤ v1.4.4 的替换链路存在「新版启动即死、
# 回滚也失败」的隐患，不容许再赌）。更旧的设备请在被控端未运行时
# 手动用新版 exe 覆盖 LANPush-Agent.exe，跑起来之后即恢复全自动。
MIN_UPGRADABLE_VER = "1.4.5"


def ver_key(ver: str):
    """把版本号拆成可比较的数值元组：'v1.0.4' -> (1, 0, 4)"""
    parts = re.findall(r"\d+", str(ver or ""))
    return tuple(int(p) for p in parts[:4])


def ver_lt(a: str, b: str) -> bool:
    """a 是否低于 b；无法解析的版本视为最低（视为过旧）"""
    ka, kb = ver_key(a), ver_key(b)
    if not ka:
        return True
    if not kb:
        return False
    n = max(len(ka), len(kb))
    ka = ka + (0,) * (n - len(ka))
    kb = kb + (0,) * (n - len(kb))
    return ka < kb


def agent_can_upgrade(a: dict) -> bool:
    """该被控端是否具备远程升级能力（版本足够新）"""
    return not ver_lt(str(a.get("ver") or ""), MIN_UPGRADABLE_VER)


def make_bootstrap_bat(ver: str) -> str:
    """生成「升级引导包」里的一键替换脚本（GBK 编码，中文 Windows 控制台可直接运行）

    流程：停旧进程 → 备份旧 exe → 覆盖新 exe → 重启 → 失败自动回滚。
    data/ 目录（机器 ID、接收目录配置）不在替换范围内，设备身份保持不变。
    """
    lines = [
        "@echo off",
        "chcp 936 >nul",
        "title LANPush 被控端升级引导 v%s" % ver,
        "echo.",
        "echo  ==== LANPush 被控端一键升级 v%s ====" % ver,
        "echo.",
        "echo  本机被控端版本早于 v%s，不支持被主控端远程升级，" % MIN_UPGRADABLE_VER,
        "echo  需要手动替换一次 exe。替换完成后即可支持远程升级。",
        "echo.",
        "set /p DIR=请输入本机被控端程序所在目录（直接回车 = 本目录）: ",
        'if "%DIR%"=="" set "DIR=%~dp0"',
        "rem 定位目标 exe：兼容带版本号与不带版本号两种命名",
        'set "EXE="',
        'for %%F in ("%DIR%\\LANPush-Agent-*.exe") do set "EXE=%%F"',
        'if not defined EXE if exist "%DIR%\\LANPush-Agent.exe" set "EXE=%DIR%\\LANPush-Agent.exe"',
        'if not defined EXE (',
        "  echo  [!] 在 %DIR% 里找不到被控端程序（LANPush-Agent-*.exe），请检查目录后重试。",
        "  pause & exit /b 1",
        ")",
        "rem 定位随包附带的新版 exe",
        'set "NEWEXE="',
        'for %%F in ("%~dp0LANPush-Agent-*.exe") do set "NEWEXE=%%F"',
        'if not defined NEWEXE if exist "%~dp0LANPush-Agent.exe" set "NEWEXE=%~dp0LANPush-Agent.exe"',
        'if not defined NEWEXE (',
        "  echo  [!] 引导包里没有找到新版被控端程序，请重新生成升级引导包。",
        "  pause & exit /b 1",
        ")",
        "echo.",
        "echo  即将停止正在运行的被控端...",
        'for %%F in ("%DIR%\\LANPush-Agent-*.exe") do taskkill /f /im "%%~nF" >nul 2>&1',
        "taskkill /f /im LANPush-Agent.exe >nul 2>&1",
        "timeout /t 2 /nobreak >nul",
        'if exist "%EXE%.bak" del /f /q "%EXE%.bak"',
        'copy /y "%NEWEXE%" "%EXE%" >nul',
        "if errorlevel 1 (",
        "  echo  [!] 替换失败。",
        "  pause & exit /b 1",
        ")",
        "echo.",
        "echo  [OK] 已升级到 v%s，正在重启被控端..." % ver,
        "echo  旧版本已备份为同名 .bak 文件（机器 ID 仍在 data 目录，不会变）",
        'start "" "%EXE%"',
        "timeout /t 3 /nobreak >nul",
        'del /f /q "%NEWEXE%" >nul 2>&1',
        "echo.",
        "echo  完成！可以关闭此窗口，回到主控端刷新设备列表。",
        "pause",
    ]
    return "\r\n".join(lines) + "\r\n"


def mark_upgrade_unsupported(aid: str, uid: str, ver: str):
    """被控端版本过旧：不支持心跳下发升级指令，直接标记为「需人工升级」

    v1.0.3 之前的被控端只解析 heartbeat 的 server/tasks 字段，
    收到 update 也不会执行，任务会永远停在「等待中 0%」。
    这里当场判定，避免用户反复等待一个永远不会完成的推送。
    """
    with LOCK:
        UPGRADE_PENDING.pop(aid, None)   # 不再下发无意义的升级指令
        for u in reversed(UPGRADES):
            if uid and u.get("id") != uid:
                continue
            for r in u.get("rows", []):
                if r.get("aid") != aid:
                    continue
                if r.get("status") in ("done", "rolled_back", "failed"):
                    return
                r["status"] = "unsupported"
                r["pct"] = 0
                r["msg"] = "被控端 v%s 早于 v%s，不支持远程升级，请用「升级引导包」人工替换一次" % (
                    ver or "未知", MIN_UPGRADABLE_VER)
            # 整批都判定完则收尾
            if all(x.get("status") in TERMINAL_UPGRADE
                   for x in u.get("rows", [])):
                u["status"] = "done"
                u["finished"] = time.time()
            save_upgrades()
            return


def task_recalc(t: dict):
    """根据各被控端回报刷新整体进度与状态；已取消的任务永不被进度回报复活"""
    if t.get("cancel"):
        t["status"] = "cancelled"
        return
    files_total = sum(f.get("size", 0) for f in t.get("files", []))
    done_cnt = 0
    err_cnt = 0
    for aid, st in t.get("agents", {}).items():
        if st.get("status") in ("done", "skipped"):
            done_cnt += 1
            st["done"] = files_total
        elif st.get("status") == "error":
            err_cnt += 1
        st["total"] = files_total
    n = len(t.get("agents", {}))
    if n and done_cnt == n:
        t["status"] = "done"
    elif n and (done_cnt + err_cnt) == n:
        t["status"] = "partial" if done_cnt else "failed"
    else:
        t["status"] = "running"


# ---------------------------------------------------------------- F16 / F19
def stats_payload() -> dict:
    """在线率与最后在线统计（F16）"""
    with LOCK:
        agents = list(AGENTS.values())
    now = time.time()
    online = [a for a in agents if agent_online(a)]
    offline = [a for a in agents if not agent_online(a)]
    last_ago = None
    if agents:
        last_ago = int(max(0, now - max(a.get("last", now) for a in agents)))
    oldest = max(offline, key=lambda a: now - a.get("last", 0), default=None)
    low_disk = sum(1 for a in agents if 0 < (a.get("free") if a.get("free") is not None else -1) < LOW_DISK_BYTES)
    return {
        "total": len(agents),
        "online": len(online),
        "offline": len(offline),
        "rate": round(len(online) / len(agents) * 100) if agents else 0,
        "lastAgo": last_ago,
        "oldestOffline": oldest.get("name") if oldest else "",
        "oldestOfflineAgo": int(now - oldest.get("last", now)) if oldest else None,
        "lowDisk": low_disk,
    }


def release_info():
    """已发布升级包信息；exe 被手工删掉时视为未发布"""
    if not RELEASE or not RELEASE_EXE.is_file():
        return None
    r = dict(RELEASE)
    r["size"] = RELEASE_EXE.stat().st_size
    return r


# ---------------------------------------------------------------- GitHub 自动检查更新
# 目的：发新版不再需要人工装 FPK —— 主控端自己去 GitHub Releases 拉新版被控端，
# 自动发布 + 自动静默升级。人工只在「装主控端自身的新 FPK」时才需要。
GITHUB_REPO = "ichenc/lanpush"
GITHUB_API = "https://api.github.com/repos/%s/releases/latest" % GITHUB_REPO
GITHUB_TOKEN = os.environ.get("LANPUSH_GITHUB_TOKEN", "").strip()
AUTO_CHECK = {"enabled": True, "interval": 3600, "last": 0.0, "lastVer": "",
              "state": "", "msg": "", "checking": False}
AUTO_CHECK_PATH = DATA / "autocheck.json"


def _gh_headers() -> dict:
    h = {"User-Agent": "LANPush/%s" % VERSION, "Accept": "application/vnd.github+json"}
    if GITHUB_TOKEN:
        h["Authorization"] = "Bearer " + GITHUB_TOKEN
    return h


def _http_get(url: str, timeout: int = 20) -> bytes:
    """用标准库取回 URL 内容（不依赖 requests）。fnOS 上 Python 3.8+ 均可用。"""
    import urllib.request
    req = urllib.request.Request(url, headers=_gh_headers())
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_get_to_file(url: str, dest: Path, timeout: int = 600) -> int:
    """流式下载到文件，返回写入字节数。"""
    import urllib.request
    req = urllib.request.Request(url, headers=_gh_headers())
    tmp = dest.with_suffix(dest.suffix + ".part")
    got = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(tmp, "wb") as fh:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            fh.write(chunk)
            got += len(chunk)
    os.replace(str(tmp), str(dest))
    return got


def github_latest_release() -> dict:
    """取 GitHub 最新 Release 的 {tag, assets:[{name,url}]}"""
    data = json.loads(_http_get(GITHUB_API).decode("utf-8"))
    assets = []
    for a in data.get("assets") or []:
        assets.append({
            "name": str(a.get("name") or ""),
            "url": str(a.get("browser_download_url") or ""),
            "size": int(a.get("size") or 0),
        })
    return {"tag": str(data.get("tag_name") or ""), "assets": assets}


def pick_agent_asset(assets: list, ver: str) -> str:
    """在 Release 资产里挑出匹配版本号的新版被控端 exe"""
    want = "LANPush-Agent-%s.exe" % ver
    for a in assets:
        if a.get("name") == want:
            return a.get("url") or ""
    # 兜底：取版本号数字最大的 Agent 资产
    best = None
    best_key = None
    for a in assets:
        m = re.match(r"LANPush-Agent-([\d.]+)\.exe$", str(a.get("name") or ""))
        if not m:
            continue
        key = ver_key(m.group(1))
        if best_key is None or key > best_key:
            best_key, best = key, a
    return (best or {}).get("url") or ""


def check_github_update(force: bool = False) -> dict:
    """检查 GitHub 是否有更新的被控端；有则下载并自动发布 + 开启静默更新。

    返回 {ok, state, msg, version, ...}。state 取值：
      uptodate / updated / error / no_asset / skipped
    """
    global RELEASE
    with LOCK:
        if AUTO_CHECK["checking"]:
            return {"ok": False, "state": "busy", "msg": "正在检查中"}
        if not force and not AUTO_CHECK["enabled"]:
            return {"ok": False, "state": "skipped", "msg": "自动检查已关闭"}
        last = float(AUTO_CHECK.get("last") or 0)
        if not force and AUTO_CHECK.get("interval") and (time.time() - last) < AUTO_CHECK["interval"]:
            return {"ok": True, "state": "cached", "msg": "距上次检查不足一个周期",
                    "version": AUTO_CHECK.get("lastVer") or ""}
        AUTO_CHECK["checking"] = True
    try:
        rel = github_latest_release()
        tag = str(rel.get("tag") or "").lstrip("v")
        AUTO_CHECK["last"] = time.time()
        AUTO_CHECK["lastVer"] = tag
        cur = str((RELEASE or {}).get("version") or "")
        cur = cur or str((BUNDLED or {}).get("version") or "")
        if not tag:
            AUTO_CHECK.update(state="error", msg="GitHub 返回的版本号为空")
            return {"ok": False, "state": "error", "msg": "GitHub 返回的版本号为空"}
        if cur and not ver_lt(cur, tag):
            AUTO_CHECK.update(state="uptodate", msg="当前已是最新 v%s" % tag)
            rlog("自动检查更新：已是最新 v%s" % tag)
            return {"ok": True, "state": "uptodate", "msg": "已是最新 v%s" % tag, "version": tag}
        url = pick_agent_asset(rel.get("assets") or [], tag)
        if not url:
            AUTO_CHECK.update(state="no_asset", msg="Release v%s 里没有被控端安装包" % tag)
            rlog("自动检查更新：Release v%s 里没有被控端安装包，跳过" % tag, "warn")
            return {"ok": False, "state": "no_asset", "msg": "Release v%s 里没有被控端安装包" % tag}
        rlog("自动检查更新：发现新版本 v%s，开始下载被控端安装包…" % tag)
        tmp = DATA / (".gh-agent-%s.exe" % tag)
        got = _http_get_to_file(url, tmp)
        if got < 100000:
            try:
                tmp.unlink()
            except Exception:
                pass
            AUTO_CHECK.update(state="error", msg="下载的安装包过小，疑似失败")
            rlog("自动检查更新：下载的安装包过小（%d 字节），放弃" % got, "error")
            return {"ok": False, "state": "error", "msg": "下载的安装包过小，疑似失败"}
        # 校验 SHA-256 并发布
        h = hashlib.sha256()
        with open(tmp, "rb") as fh:
            for chunk in iter(lambda: fh.read(CHUNK), b""):
                h.update(chunk)
        sha = h.hexdigest()
        os.replace(str(tmp), str(RELEASE_EXE))
        RELEASE = {
            "version": tag, "size": got, "sha256": sha,
            "uploadedAt": time.strftime("%Y-%m-%d %H:%M"),
            "notes": "自动从 GitHub Release v%s 获取" % tag,
            "fromGithub": True,
        }
        save_json(RELEASE_PATH, RELEASE)
        AUTO_CHECK.update(state="updated", msg="已自动发布 v%s" % tag)
        rlog("自动检查更新：已从 GitHub 获取并发布 v%s（%s）" % (tag, human(got)))
        # 自动开启静默更新，让所有被控端（包括离线的，上线即补）自己升级
        if AUTO_CHECK.get("autoSilent", True):
            res = start_silent_upgrade(tag)
            if res.get("ok"):
                rlog("已自动开启静默更新：目标 v%s，%d 台已知设备待升级（离线设备上线后自动补）" % (
                    tag, res.get("count") or 0))
        return {"ok": True, "state": "updated", "msg": "已自动发布 v%s" % tag,
                "version": tag, "size": got}
    except Exception as e:
        msg = str(e)[:200]
        AUTO_CHECK.update(state="error", msg=msg)
        rlog("自动检查更新失败：%s" % msg, "error")
        return {"ok": False, "state": "error", "msg": msg}
    finally:
        with LOCK:
            AUTO_CHECK["checking"] = False


def auto_check_loop():
    """后台定时检查 GitHub 新版本（默认每小时一次）"""
    while True:
        time.sleep(60)
        try:
            with LOCK:
                en = bool(AUTO_CHECK.get("enabled"))
                iv = int(AUTO_CHECK.get("interval") or 3600)
                last = float(AUTO_CHECK.get("last") or 0)
            if not en:
                continue
            if time.time() - last < iv:
                continue
            check_github_update(force=False)
        except Exception:
            pass


def load_auto_check():
    d = load_json(AUTO_CHECK_PATH, None)
    if isinstance(d, dict):
        for k in ("enabled", "interval", "autoSilent"):
            if k in d:
                AUTO_CHECK[k] = d[k]
        AUTO_CHECK["last"] = float(d.get("last") or 0)
        AUTO_CHECK["lastVer"] = str(d.get("lastVer") or "")
    save_auto_check()


def save_auto_check():
    save_json(AUTO_CHECK_PATH, {
        "enabled": bool(AUTO_CHECK.get("enabled")),
        "interval": int(AUTO_CHECK.get("interval") or 3600),
        "autoSilent": bool(AUTO_CHECK.get("autoSilent", True)),
        "last": float(AUTO_CHECK.get("last") or 0),
        "lastVer": str(AUTO_CHECK.get("lastVer") or ""),
    })


def save_upgrades():
    save_json(UPGRADE_PATH, UPGRADES[-20:])


def save_agents():
    """设备注册表落盘：主控重启后离线设备仍在列表里（否则「无人值守」名不副实）"""
    global _AGENTS_DIRTY
    with LOCK:
        _AGENTS_DIRTY = False
        data = {aid: dict(a) for aid, a in AGENTS.items()}
    save_json(AGENTS_PATH, data)


def mark_agents_dirty():
    global _AGENTS_DIRTY
    _AGENTS_DIRTY = True


def load_agents():
    """启动时恢复设备注册表。离线设备保留（标记为离线），上线后自动补升级。"""
    global _AGENTS_DIRTY
    d = load_json(AGENTS_PATH, None)
    if not isinstance(d, dict):
        return
    with LOCK:
        for aid, a in d.items():
            if not isinstance(a, dict):
                continue
            aid = str(aid or "")
            if not aid:
                continue
            # 保留上次心跳时间：设备若真的在线，重启后几秒内会自己心跳回来；
            # 确实离线的则保持离线状态，不会误报。
            a["last"] = float(a.get("last") or 0)
            AGENTS[aid] = a
    _AGENTS_DIRTY = False
    rlog("已恢复设备注册表：%d 台（含离线设备）" % len(AGENTS))

def agents_flush_loop():
    """设备注册表异步落盘（避免每次心跳都写盘）"""
    while True:
        time.sleep(5)
        try:
            with LOCK:
                dirty = _AGENTS_DIRTY
            if dirty:
                save_agents()
        except Exception:
            pass


TERMINAL_UPGRADE = ("done", "rolled_back", "failed", "unsupported")


def load_upgrades():
    """启动时恢复所有未完成批次，保证主控重启后离线设备上线仍能补发（含 token）"""
    global UPGRADES, UPGRADE_PENDING, SILENT
    data = load_json(UPGRADE_PATH, [])
    UPGRADES = data if isinstance(data, list) else []
    UPGRADE_PENDING.clear()
    SILENT = {"enabled": False, "version": "", "batchId": ""}
    rel = release_info()
    if not rel:
        return
    # 从旧到新遍历，后出现的批次覆盖先前的待下发指令
    for u in reversed(UPGRADES):
        if u.get("status") == "done":
            continue
        for r in u.get("rows", []):
            if r.get("status") in TERMINAL_UPGRADE:
                continue
            aid = str(r.get("aid") or "")
            if aid:
                UPGRADE_PENDING[aid] = {
                    "id": u.get("id", ""), "version": u.get("version", ""),
                    "size": rel.get("size", 0), "sha256": rel.get("sha256", ""),
                    "token": u.get("token") or u.get("id", ""),
                }
        # 恢复静默更新开关：批次还在进行中就继续保持静默
        if u.get("silent"):
            SILENT = {
                "enabled": True,
                "version": str(u.get("version") or ""),
                "batchId": str(u.get("id") or ""),
            }


def apply_upgrade_progress(aid: str, d: dict):
    """被控端或替换助手回报升级状态；严格匹配批次 id，终态不可被旧回报降级"""
    if not aid:
        return
    uid = str(d.get("id") or "")
    status = str(d.get("status") or "")
    if status not in ("pending", "downloading", "restarting") + TERMINAL_UPGRADE:
        return
    with LOCK:
        target = None
        for u in reversed(UPGRADES):
            if uid and u.get("id") != uid:
                continue
            if not uid and u.get("status") == "done":
                continue
            for r in u.get("rows", []):
                if r.get("aid") == aid:
                    target = (u, r)
                    break
            if target:
                break
        if not target:
            return
        u, r = target
        if r.get("status") in TERMINAL_UPGRADE and status not in TERMINAL_UPGRADE:
            return
        if status in TERMINAL_UPGRADE and r.get("status") in ("done",) and status != "done":
            return
        r["status"] = status
        if d.get("pct") is not None:
            r["pct"] = max(0, min(100, int(d.get("pct") or 0)))
        if status in ("done", "rolled_back"):
            r["pct"] = 100
        if d.get("msg") is not None:
            r["msg"] = str(d["msg"])[:300]
        if status == "done" and d.get("ver"):
            # 被控端回报的是它自身启动时读到的 VERSION，可能与发布包标称版本不同
            # （例如发布包标 v1.0.4，但 exe 内部写的是 v1.0.3）。
            # 以设备真实上报的版本为准，且只允许版本前进，绝不回退，
            # 否则会陷入「升完又变旧 → 再推一次」的循环。
            newver = str(d["ver"])[:16]
            r["to"] = newver
            prev = str(AGENTS.get(aid, {}).get("ver") or "")
            if ver_lt(newver, prev):
                newver = prev
            AGENTS.setdefault(aid, {})["ver"] = newver
        if status in TERMINAL_UPGRADE:
            UPGRADE_PENDING.pop(aid, None)
            close_batch_if_done(u)
        save_upgrades()


# ---------------------------------------------------------------- 静默更新
def silent_status() -> dict:
    """静默更新当前状态（供网页展示）"""
    rel = release_info()
    batch = None
    if SILENT.get("batchId"):
        for u in reversed(UPGRADES):
            if u.get("id") == SILENT["batchId"]:
                batch = u
                break
    rows = (batch or {}).get("rows", [])
    # 注意区分：done 只算真正升到目标版本的；rolled_back / failed 是失败，
    # 之前把 rolled_back 也算进 done，导致「成功 10/10」但设备其实全都回滚了。
    done = sum(1 for r in rows if r.get("status") == "done")
    failed = sum(1 for r in rows if r.get("status") in ("failed", "rolled_back", "unsupported"))
    pending = sum(1 for r in rows if r.get("status") not in TERMINAL_UPGRADE)
    return {
        "enabled": bool(SILENT.get("enabled")),
        "version": SILENT.get("version") or (rel or {}).get("version", ""),
        "batchId": SILENT.get("batchId", ""),
        "total": len(rows),
        "done": done,
        "failed": failed,
        "pending": pending,
        "rows": rows[-40:],
        # 批次完成时间：前端用它把已完成批次收成一行摘要，不再常驻大进度条
        "finished": float((batch or {}).get("finished") or 0),
        "batchStatus": (batch or {}).get("status", ""),
    }


def auto_check_status() -> dict:
    """自动检查更新状态（供网页展示）"""
    rel = release_info()
    last = float(AUTO_CHECK.get("last") or 0)
    return {
        "enabled": bool(AUTO_CHECK.get("enabled")),
        "autoSilent": bool(AUTO_CHECK.get("autoSilent", True)),
        "interval": int(AUTO_CHECK.get("interval") or 3600),
        "last": last,
        "lastText": time.strftime("%Y-%m-%d %H:%M", time.localtime(last)) if last else "",
        "lastVer": str(AUTO_CHECK.get("lastVer") or ""),
        "state": str(AUTO_CHECK.get("state") or ""),
        "msg": str(AUTO_CHECK.get("msg") or ""),
        "checking": bool(AUTO_CHECK.get("checking")),
        "currentVer": str((rel or {}).get("version") or (BUNDLED or {}).get("version") or VERSION),
        "repo": GITHUB_REPO,
    }


def start_silent_upgrade(version: str = "") -> dict:
    """开启静默更新：为所有已知设备创建升级批次。

    - 在线设备：下次心跳立刻收到升级指令并自动替换重启；
    - 离线设备：上线后自动补发（UPGRADE_PENDING 持久化在 upgrades.json）；
    - 主控端重启：load_upgrades() 会恢复批次，升级继续。

    全程无需用户在设备端做任何操作。
    """
    global SILENT, UPGRADE_PENDING
    rel = release_info()
    if not rel:
        return {"ok": False, "error": "尚未发布新版被控端 exe"}
    ver = str(version or rel.get("version") or "")[:16]
    if ver != str(rel.get("version") or ""):
        return {"ok": False, "error": "目标版本与已发布升级包不一致"}

    uid = "U" + time.strftime("%Y%m%d%H%M%S") + str(int(time.time() * 1000) % 1000).zfill(3)
    token = uuid.uuid4().hex[:12]
    now = time.time()
    with LOCK:
        rows = []
        skipped_old = 0
        for aid, a in AGENTS.items():
            aver = str(a.get("ver") or "")
            if not agent_can_upgrade(a):
                # 版本过旧的设备无法远程升级，先跳过，等它人工迁移到新版后再自动接上
                skipped_old += 1
                continue
            if aver and not ver_lt(aver, ver):
                # 已经是目标版本或更高，不用升
                continue
            rows.append({
                "aid": aid, "name": a.get("name") or aid, "from": aver,
                "to": ver, "status": "pending", "pct": 0, "msg": "", "at": now,
            })
        batch = {
            "id": uid, "at": time.strftime("%m-%d %H:%M:%S"), "version": ver,
            "scope": "静默更新（全部设备）", "status": "running", "token": token,
            "silent": True, "created": now, "rows": rows,
        }
        UPGRADES.insert(0, batch)
        del UPGRADES[20:]
        for r in rows:
            UPGRADE_PENDING[r["aid"]] = {
                "id": uid, "version": ver,
                "size": rel.get("size", 0), "sha256": rel.get("sha256", ""),
                "token": token,
            }
        SILENT = {"enabled": True, "version": ver, "batchId": uid}
        save_upgrades()
    rlog("开启静默更新：v%s，共 %d 台设备待升级（在线设备立即生效，离线设备上线后自动补）" % (
        ver, len(rows)))
    if skipped_old:
        rlog("另有 %d 台设备版本早于 v%s，为安全起见不自动升级；请在被控端未运行时手动用新版 exe 覆盖 LANPush-Agent.exe" % (
            skipped_old, MIN_UPGRADABLE_VER))
    return {"ok": True, "id": uid, "version": ver, "count": len(rows)}


def stop_silent_upgrade() -> dict:
    """关闭静默更新：停止给新设备下发，已有批次不再补发。"""
    global SILENT, UPGRADE_PENDING
    with LOCK:
        was = SILENT.get("enabled")
        SILENT = {"enabled": False, "version": "", "batchId": ""}
        for u in UPGRADES:
            if u.get("silent") and u.get("status") != "done":
                u["status"] = "done"
                u["finished"] = time.time()
                for r in u.get("rows", []):
                    if r.get("status") not in TERMINAL_UPGRADE:
                        UPGRADE_PENDING.pop(r.get("aid"), None)
                        r["status"] = "cancelled"
                        r["msg"] = "静默更新已关闭"
        save_upgrades()
    if was:
        rlog("已关闭静默更新")
    return {"ok": True}


def bundled_agent() -> tuple:
    """定位主控端自带的被控端升级包，返回 (路径, 版本号)；没有则返回 ("", "")。

    查找顺序：环境变量 LANPUSH_BUNDLED_AGENT（测试用）→
    PyInstaller 解包目录/agent、主控所在目录/agent 及其上级 /agent。
    """
    cands = []
    env = str(os.environ.get("LANPUSH_BUNDLED_AGENT") or "").strip()
    if env:
        cands.append(Path(env))
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.extend([BASE, BASE.parent, BASE.parent.parent])
    seen = set()
    for r in roots:
        try:
            key = str(r).lower()
        except Exception:
            continue
        if key in seen:
            continue
        seen.add(key)
        d = r / "agent"
        try:
            if d.is_dir():
                cands.extend(sorted(d.glob("LANPush-Agent-*.exe")))
        except Exception:
            pass
    for f in cands:
        fp = Path(f)
        m = BUNDLED_PATTERN.match(fp.name)
        try:
            if not m or not fp.is_file() or fp.stat().st_size < 100000:
                continue
        except Exception:
            continue
        return str(fp), m.group(1)
    return "", ""


def adopt_bundled_agent() -> None:
    """启动时把主控端自带的被控端升级包接入发布与静默更新。

    - 内置版本比已发布版本新（或尚未发布）→ 自动发布为当前升级包并开启静默更新；
    - 已发布同版本或更新的包（例如用户手动上传过更新版本）→ 不覆盖、不降级；
    - 用户手动关闭静默更新后，同一内置版本重启不会再次自动打开。
    """
    global RELEASE
    path, ver = bundled_agent()
    if not path or not ver:
        return
    BUNDLED["path"], BUNDLED["version"] = path, ver
    cur = str((RELEASE or {}).get("version") or "")
    if cur and not ver_lt(cur, ver):
        return
    try:
        tmp = DATA / ".bundled-agent.tmp"
        shutil.copy2(path, tmp)
        size = tmp.stat().st_size
        h = hashlib.sha256()
        with open(tmp, "rb") as fh:
            for chunk in iter(lambda: fh.read(CHUNK), b""):
                h.update(chunk)
        os.replace(tmp, RELEASE_EXE)
    except Exception as e:
        rlog("内置被控端自动发布失败：%s" % e, "error")
        return
    RELEASE = {
        "version": ver, "size": size, "sha256": h.hexdigest(),
        "uploadedAt": time.strftime("%Y-%m-%d %H:%M"),
        "notes": "主控内置被控端升级包（自动发布）", "bundled": True,
    }
    save_json(RELEASE_PATH, RELEASE)
    rlog("已自动发布主控内置被控端：v%s（%s）" % (ver, human(size)))
    res = start_silent_upgrade(ver)
    if res.get("ok"):
        rlog("已自动开启静默更新：目标 v%s，%d 台已知设备待升级（离线设备上线后自动补）" % (
            ver, res.get("count") or 0))


def close_batch_if_done(u: dict) -> bool:
    """批次内所有行都到终态 → 批次标记 done；调用方需持有 LOCK 并自行 save_upgrades"""
    if u.get("status") == "done":
        return False
    if all(x.get("status") in TERMINAL_UPGRADE for x in u.get("rows", [])):
        u["status"] = "done"
        u["finished"] = time.time()
        return True
    return False


def adopt_silent_agent(aid: str, agent_ver: str) -> bool:
    """新设备（或人工迁移完的旧设备）上线时，自动接进静默更新批次；
    已在本批次里、但上报版本已经达到目标版本的设备自动结案
    （例如用户手工把 exe 换成新版，批次行不能永远停在「待升级」）。

    返回 True 表示该设备已被纳入静默升级或已结案。
    """
    if not SILENT.get("enabled") or not SILENT.get("batchId"):
        return False
    rel = release_info()
    ver = SILENT.get("version") or (rel or {}).get("version", "")
    if not ver:
        return False
    aver = str(agent_ver or "")
    with LOCK:
        batch = None
        for u in UPGRADES:
            if u.get("id") == SILENT.get("batchId"):
                batch = u
                break
        if not batch or batch.get("status") == "done":
            # 批次已完成/丢失但静默仍开启：例如后来又有旧版本设备接入，
            # 重建同目标版本的新批次，把它和其他更旧的设备一起带上。
            if aver and ver_lt(aver, ver):
                res = start_silent_upgrade(ver)
                return bool(res.get("ok"))
            return False
        # 已在批次里：版本已经达到目标版本 → 自动结案（手动更新 / 升级后未回报）
        row = None
        for r in batch.get("rows", []):
            if r.get("aid") == aid:
                row = r
                break
        if row is not None:
            if (row.get("status") not in TERMINAL_UPGRADE and aver
                    and not ver_lt(aver, ver)):
                was_first = row.get("status") not in ("pending",)
                row["status"] = "done"
                row["pct"] = 100
                row["to"] = aver[:16]
                row["msg"] = "已是最新版本（自动结案）"
                UPGRADE_PENDING.pop(aid, None)
                close_batch_if_done(batch)
                save_upgrades()
                if row.get("from") != aver or was_first:
                    rlog("静默更新结案：%s 已是 v%s，无需再升级" % (
                        (AGENTS.get(aid) or {}).get("name") or aid, ver))
                return True
            return False
        if aver and not ver_lt(aver, ver):
            return False
        a = AGENTS.get(aid) or {}
        batch.setdefault("rows", []).append({
            "aid": aid, "name": a.get("name") or aid, "from": aver,
            "to": ver, "status": "pending", "pct": 0, "msg": "", "at": time.time(),
        })
        UPGRADE_PENDING[aid] = {
            "id": batch["id"], "version": ver,
            "size": rel.get("size", 0), "sha256": rel.get("sha256", ""),
            "token": batch.get("token") or batch.get("id", ""),
        }
        save_upgrades()
    rlog("静默更新：新设备已纳入 → %s（v%s → v%s）" % (
        a.get("name") or aid, aver, ver))
    return True


def settle_removed_agents(aids, msg: str = "设备已移除") -> None:
    """设备被移除后，把升级批次里它仍未终态的行收尾，避免进度永远卡住"""
    ids = set(str(x) for x in (aids or []) if x)
    if not ids:
        return
    changed = False
    with LOCK:
        for u in UPGRADES:
            if u.get("status") == "done":
                continue
            touched = False
            for r in u.get("rows", []):
                if r.get("aid") in ids and r.get("status") not in TERMINAL_UPGRADE:
                    r["status"] = "cancelled"
                    r["msg"] = msg
                    UPGRADE_PENDING.pop(r.get("aid"), None)
                    touched = True
            if touched:
                close_batch_if_done(u)
                changed = True
        if changed:
            save_upgrades()


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "LANPush/" + VERSION
    protocol_version = "HTTP/1.1"

    # ---------- 低层输出
    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except Exception:
                pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    # 统一网关会把 /app/lanpush/... 原样转发到 Unix Socket，这里裁掉前缀
    def _path(self) -> str:
        p = urllib.parse.urlsplit(self.path).path
        if GATEWAY_PREFIX and (p == GATEWAY_PREFIX or p.startswith(GATEWAY_PREFIX + "/")):
            p = p[len(GATEWAY_PREFIX):] or "/"
        return p

    def _query(self):
        q = urllib.parse.urlsplit(self.path).query
        return {k: v[0] for k, v in urllib.parse.parse_qs(q).items()}

    def _body(self, limit=8 * 1024 * 1024) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0:
            return {}
        if n > limit:
            # 必须把多余字节丢弃并关闭连接，否则 HTTP/1.1 keep-alive 会串包
            self.close_connection = True
            self.rfile.read(min(n, limit + 1024 * 1024))
            return {}
        raw = self.rfile.read(n)
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _gateway_user(self) -> bool:
        """fnOS 统一网关在转发时会注入当前登录用户身份头；直连 TCP 端口不会有"""
        return bool(self.headers.get("X-Trim-Userid"))

    def _mgmt_ok(self) -> bool:
        """管理接口放行规则（v1.2.0 起不再有访问令牌）：
        - 经统一网关进入 → 会话已由 fnOS 校验，登录态由平台保证
        - 直连 TCP 端口 → 视为可信内网访问
        """
        return True

    # ---------- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = self._path()
        try:
            if path in ("/", "/index.html"):
                return self._send(200, html_page(), "text/html; charset=utf-8")
            if path in ("/logo.png", "/favicon.ico"):
                try:
                    root = Path(getattr(sys, "_MEIPASS", BASE)) / "web"
                    p = root / "logo.png"
                    if not p.is_file():
                        p = BASE / "web" / "logo.png"
                    data = p.read_bytes()
                    ctype = "image/png" if path == "/logo.png" else "image/x-icon"
                    return self._send(200, data, ctype)
                except Exception:
                    return self._send(200, b"", "image/x-icon")
            if path == "/api/state":
                return self._json(state_payload())
            if path == "/api/ping":
                return self._json(discovery_info(self.client_address[0]))
            if path == "/api/download":
                return self.download()
            if path == "/api/upgrade/verify":
                return self.upgrade_verify()
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            return self._json({"error": str(e)}, 500)
        self._send(404, b"not found", "text/plain")

    # ---------- POST
    def do_POST(self):
        path = self._path()
        try:
            if path == "/api/upload":
                return self.upload()
            if path == "/api/release/upload":
                return self.upload_release()
            if path == "/api/upgrade":
                return self.start_upgrade()
            if path == "/api/upgrade/status":
                return self.upgrade_status()
            if path == "/api/upgrade/bootstrap":
                return self.make_bootstrap()
            if path == "/api/distribute":
                return self.distribute()
            if path == "/api/refresh":
                _DIR_CACHE.clear()
                return self._json({"repo": repo_list()})
            if path == "/api/clear_progress":
                n = clear_task_progress()
                return self._json({"ok": True, "removed": n})
            if path == "/api/clear_history":
                n = clear_history_records()
                return self._json({"ok": True, "removed": n})
            if path == "/api/forget":
                return self.forget_agent()
            if path == "/api/wake":
                return self.wake_agent()
            if path == "/api/wol/add":
                return self.wol_add()
            if path == "/api/wol/remove":
                return self.wol_remove()
            if path == "/api/wol/check":
                return self.wol_check()
            if path == "/api/power":
                return self.power_agent()
            if path == "/api/logs":
                return self.runtime_logs()
            if path == "/api/logs/clear":
                n = clear_runtime_log()
                return self._json({"ok": True, "removed": n})
            if path == "/api/silent":
                return self.silent_control()
            if path == "/api/autocheck":
                return self.auto_check_control()
            if path == "/api/autocheck/run":
                return self.auto_check_run()
            if path == "/api/open_repo":
                if NAS_MODE or sys.platform != "win32":
                    return self._json({"error": "请通过飞牛文件管理或 SMB 打开待分发目录", "repo": str(REPO)}, 400)
                try:
                    subprocess.Popen(["explorer", str(REPO)])
                except Exception:
                    pass
                return self._json({"ok": True, "repo": str(REPO)})
            if path == "/api/sync":
                return self.sync()
            if path == "/api/progress":
                return self.progress()
            if path == "/api/cancel":
                return self.cancel()
            if path == "/api/shutdown":
                if NAS_MODE:
                    return self._json({"error": "fnOS 应用请通过应用中心停止服务"}, 400)
                self._json({"ok": True})
                threading.Timer(0.4, lambda: os._exit(0)).start()
                return
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as e:
            return self._json({"error": str(e)}, 500)
        self._send(404, b"not found", "text/plain")

    # ---------- 接口实现
    def sync(self):
        """被控端心跳 + 领取任务"""
        d = self._body()
        aid = str(d.get("id") or "")[:120]
        if not aid:
            return self._json({"error": "missing id"}, 400)
        now = time.time()
        with LOCK:
            a = AGENTS.get(aid) or {}
            prev_ver = str(a.get("ver") or "")
            prev_last = float(a.get("last") or 0)
            new_ver = str(d.get("ver") or "")[:16]
            # 版本只进不退：被控端上报的是 exe 内部写死的 VERSION，
            # 若它低于已完成的升级目标（如发布包标 v1.0.4、exe 内写 v1.0.3），
            # 直接覆盖会让人误以为「还没升完」而反复重推。
            if ver_lt(new_ver, prev_ver):
                new_ver = prev_ver
            a.update(
                {
                    "id": aid,
                    "name": str(d.get("name") or aid)[:64],
                    "ip": self.client_address[0],
                    "last": now,
                    "saveDir": str(d.get("saveDir") or "")[:260],
                    "free": d.get("free") if isinstance(d.get("free"), (int, float)) else -1,
                    "diskTotal": int(d.get("diskTotal") or 0),
                    "diskUsed": int(d.get("diskUsed") or 0),
                    "diskOk": bool(d.get("diskOk")),
                    "diskDrive": str(d.get("diskDrive") or "")[:8],
                    "mac": str(d.get("mac") or "")[:32],
                    "macReal": str(d.get("macReal") or "")[:32],
                    "ips": [str(x)[:64] for x in (d.get("ips") or [])][:8],
                    "netmask": str(d.get("netmask") or "")[:32],
                    "ver": new_ver,
                    "cap": str(d.get("cap") or "")[:16],
                    "upgToken": str(d.get("upgToken") or "")[:80],
                    "autoStart": bool(d.get("autoStart")),
                    "mem": d.get("mem") or 0,
                }
            )
            AGENTS[aid] = a
            mark_agents_dirty()
            # MAC 权威复核：被控端回传从系统读到的真实地址（macReal）。
            # v1.3.0 及更早的被控端上报的是字节序颠倒的地址，
            # 魔术包发过去必然唤不醒机器 —— 这里用权威值直接纠正。
            mac_real = str(d.get("macReal") or "").strip()
            mac_rep = str(d.get("mac") or "").strip()
            if mac_real:
                # 已经拿到权威值，不必再每拍追问，避免被控端每 2 秒跑一次 ipconfig
                a["macVerified"] = True
                if mac_real != mac_rep:
                    a["mac"] = mac_real
                    rlog("MAC 地址已纠正：%s → %s（%s）" % (
                        mac_rep or "-", mac_real, a.get("name") or aid))
            # 设备首次上线 / 离线后重新上线时记一条运行日志
            if not prev_last:
                rlog("设备上线：%s（%s，v%s）" % (
                    a.get("name") or aid, a.get("ip") or "", new_ver))
            elif now - prev_last > AGENT_ONLINE_SECONDS:
                rlog("设备重新上线：%s（%s）" % (
                    a.get("name") or aid, a.get("ip") or ""))
            if prev_ver and prev_ver != new_ver:
                rlog("设备版本变化：%s v%s → v%s" % (a.get("name") or aid, prev_ver, new_ver))
            # 静默更新：新设备/人工迁移完的旧设备上线即自动纳入升级批次
            if SILENT.get("enabled"):
                adopt_silent_agent(aid, new_ver)
            u = UPGRADE_PENDING.get(aid)
            # 版本过旧（< v1.0.3）的被控端不解析 update 指令，指令发过去也是石沉大海。
            # 与其让它永远停在「等待中」，不如当场判定为不支持并给出人工迁移指引。
            if u and not agent_can_upgrade(a):
                mark_upgrade_unsupported(aid, u.get("id", ""), str(a.get("ver") or ""))
                u = None
            update = None
            already_done = False
            if u and u.get("id"):
                for batch in UPGRADES:
                    if batch.get("id") == u.get("id"):
                        already_done = any(
                            r.get("aid") == aid and r.get("status") in TERMINAL_UPGRADE
                            for r in batch.get("rows", [])
                        )
                        break
            if (u and not already_done and u.get("version")
                    and u.get("version") != a.get("ver") and release_info()):
                update = {
                    "id": u.get("id", ""),
                    "version": u["version"],
                    "size": int(u.get("size") or 0),
                    "sha256": u.get("sha256", ""),
                    "token": u.get("token") or u.get("id", ""),
                    "url": discovery_info(self.client_address[0])["url"] + "/api/download?release=1",
                }
            pending = []
            for tid in TASK_ORDER:
                t = TASKS.get(tid)
                if not t or t.get("cancel") or t.get("status") in ("done", "failed", "cancelled", "partial"):
                    continue
                st = t.get("agents", {}).get(aid)
                if not st or st.get("status") in ("done", "error"):
                    continue
                pending.append(
                    {
                        "id": tid,
                        "dir": t.get("dir", ""),
                        "overwrite": bool(t.get("overwrite")),
                        "skip_existing": bool(t.get("skipExisting")),
                        "files": [
                            {"i": i, "rel": f.get("rel") or f.get("name"), "size": f["size"], "mt": f.get("mt")}
                            for i, f in enumerate(t.get("files", []))
                        ],
                    }
                )
        if isinstance(d.get("upg"), dict):
            apply_upgrade_progress(aid, d["upg"])
        # 远程电源指令：主控端下发 → 被控端在下次心跳收到并执行
        power = ""
        with LOCK:
            cmd = POWER_CMDS.pop(aid, "")
        if cmd:
            power = cmd
        # 请求被控端复核 MAC（v1.4.0+ 支持，会回传 macReal 权威值）。
        # 只在该设备尚未给出权威值时要一次，拿到后停止追问；
        # 旧版被控端不支持该字段，忽略即可。
        mac_check = 0 if a.get("macVerified") else 1
        self._json({
            "ok": True, "tasks": pending, "update": update, "power": power,
            "macCheck": mac_check,
            "server": "http://%s:%d" % (ip_to(self.client_address[0]), ACTIVE_PORT),
        })

    def progress(self):
        d = self._body()
        tid, aid = str(d.get("tid") or ""), str(d.get("aid") or "")
        with LOCK:
            t = TASKS.get(tid)
            if not t or aid not in t.get("agents", {}):
                return self._json({"ok": False})
            cancelled = bool(t.get("cancel") or t.get("status") == "cancelled")
            st = t["agents"][aid]
            # 任务已取消：绝不接收旧被控端迟到的 done 回报把任务复活
            if cancelled:
                if d.get("status") == "error":
                    st["msg"] = "已被主控端取消"
                    st["updated"] = time.time()
                return self._json({"ok": True, "cancel": True})
            if d.get("status"):
                st["status"] = d["status"]
            if d.get("msg") is not None:
                st["msg"] = str(d["msg"])[:300]
            st["updated"] = time.time()
            acc = 0
            agent_name = (AGENTS.get(aid) or {}).get("name") or st.get("name") or aid
            for f in d.get("files") or []:
                nm = str(f.get("name"))
                fs = st["files"].setdefault(nm, {})
                fs["name"] = nm
                fs["done"] = int(f.get("done") or 0)
                fs["size"] = int(f.get("size") or 0)
                fs["st"] = str(f.get("st") or "pending")
                acc += fs["done"]
                if fs["st"] in ("done", "skipped", "error"):
                    record_history(tid, aid, agent_name, nm, fs["st"], fs["size"])
            st["done"] = acc
            task_recalc(t)
            cancelled = bool(t.get("cancel"))
        self._json({"ok": True, "cancel": cancelled})

    def distribute(self):
        d = self._body()
        agents = [str(x) for x in (d.get("agents") or [])]
        names = [safe_rel(str(x)) for x in (d.get("files") or [])]
        names = [n for n in names if n]
        target_dir = str(d.get("dir") or "").strip()
        overwrite = bool(d.get("overwrite"))
        skip_existing = bool(d.get("skipExisting"))
        if not agents:
            return self._json({"error": "请先勾选接收设备"}, 400)
        if not names:
            return self._json({"error": "请先选择要分发的文件或文件夹"}, 400)
        if overwrite and skip_existing:
            return self._json({"error": "「覆盖同名」与「已存在跳过」不能同时选择"}, 400)
        if "\x00" in target_dir or ".." in target_dir.replace("\\", "/").split("/"):
            return self._json({"error": "保存目录不能包含 .. 或非法字符"}, 400)
        files = []
        for nm in names:
            p = (REPO / nm)
            if not within_repo(p):
                return self._json({"error": "文件路径越界：%s" % nm}, 403)
            if p.is_dir():
                # 文件夹：展开成里面的所有文件，保留相对路径
                walked = walk_files(p)
                if not walked:
                    return self._json({"error": "文件夹是空的：%s" % nm}, 400)
                for rel, _full, size, mt in walked:
                    files.append({"rel": rel, "size": size, "mt": mt})
            elif p.is_file():
                info = p.stat()
                rel = rel_to_repo(p) or nm
                files.append({"rel": rel, "size": info.st_size, "mt": int(info.st_mtime)})
            else:
                return self._json({"error": "找不到：%s" % nm}, 400)
        if len(files) > MAX_TASK_FILES:
            return self._json({"error": "单次任务文件数超过上限 %d" % MAX_TASK_FILES}, 400)
        tid = next_tid()
        now = time.time()
        total_size = sum(f["size"] for f in files)
        with LOCK:
            known = [aid for aid in dict.fromkeys(agents) if aid in AGENTS]
            if not known:
                return self._json({"error": "所选设备均未连接过主控端，请等待被控端上线"}, 400)
            # 空间预检：接收目录所在盘剩余空间必须容得下全部文件。
            # 设备上报的 free 是「接收目录所在盘」的余量；
            # 若任务另指定了绝对路径目录，主控端无从得知那台机器该路径的余量，
            # 只能交给被控端自己复核（agent 侧已有同样的检查）。
            no_space = []
            for aid in known:
                a = AGENTS.get(aid) or {}
                free = a.get("free")
                if free is None or free < 0:
                    continue          # 探测失败，不拦
                if target_dir and os.path.isabs(target_dir):
                    continue          # 目标盘未知，交给被控端复核
                if free < total_size:
                    no_space.append(
                        "%s（%s 仅剩 %s，需 %s）" % (
                            a.get("name") or aid,
                            a.get("diskDrive") or "接收盘",
                            human(free), human(total_size)))
            if no_space:
                return self._json({
                    "error": "以下设备接收目录所在盘空间不足：%s" % "；".join(no_space)
                }, 400)
            online = {aid: a.get("name", aid) for aid, a in AGENTS.items()}
            task = {
                "id": tid,
                "created": now,
                "createdText": time.strftime("%m-%d %H:%M:%S"),
                "dir": target_dir,
                "overwrite": overwrite,
                "skipExisting": skip_existing,
                "files": files,
                "labels": names,
                "status": "running",
                "cancel": False,
                "total": sum(f["size"] for f in files),
                "agents": {
                    aid: {"status": "pending", "msg": "", "files": {}, "done": 0, "name": online.get(aid, aid)}
                    for aid in known
                },
            }
            TASKS[tid] = task
            TASK_ORDER.append(tid)
        rlog("发起分发：%d 个文件 → %d 台设备（%s）" % (
            len(files), len(known),
            "、".join((AGENTS.get(x) or {}).get("name") or x for x in known[:6])))
        self._json({"ok": True, "tid": tid})

    def cancel(self):
        d = self._body()
        tid = str(d.get("tid") or d.get("id") or "")
        with LOCK:
            t = TASKS.get(tid)
            if t and not t.get("cancel") and t.get("status") not in ("done", "failed", "partial"):
                t["cancel"] = True
                t["status"] = "cancelled"
                for st in t.get("agents", {}).values():
                    if st.get("status") in ("pending", "running"):
                        st["status"] = "error"
                        st["msg"] = "已被主控端取消"
        self._json({"ok": True})

    def forget_agent(self):
        """移除长期离线/已退役设备，避免幽灵设备永久拉低在线率"""
        d = self._body()
        aid = str(d.get("aid") or "")
        days = None
        if not aid and d.get("staleDays") is not None:
            try:
                days = max(1, int(d["staleDays"]))
            except Exception:
                return self._json({"error": "invalid staleDays"}, 400)
        with LOCK:
            if days is not None:
                cutoff = time.time() - days * 86400
                gone = [k for k, a in AGENTS.items() if not agent_online(a) and a.get("last", 0) < cutoff]
                for k in gone:
                    AGENTS.pop(k, None)
                    UPGRADE_PENDING.pop(k, None)
                    POWER_CMDS.pop(k, None)
                mark_agents_dirty()
                settle_removed_agents(gone)
                return self._json({"ok": True, "removed": len(gone), "ids": gone})
            if not aid or aid not in AGENTS:
                return self._json({"error": "未找到该设备"}, 404)
            AGENTS.pop(aid, None)
            mark_agents_dirty()
            UPGRADE_PENDING.pop(aid, None)
            POWER_CMDS.pop(aid, None)
            for t in TASKS.values():
                t.get("agents", {}).pop(aid, None)
            settle_removed_agents([aid])
        self._json({"ok": True, "removed": 1})

    def wake_agent(self):
        """远程开机：发送 Wake-on-LAN 魔术包

        支持三种调用：
        - {aid} 单台已装被控端的设备
        - {aids: [...]} 批量已装被控端的设备
        - {macs: [{mac, ip, name}]} 自定义设备（网络唤醒页手工录入的）
        """
        d = self._body()
        macs = d.get("macs")
        if isinstance(macs, list):
            results = []
            for m in macs[:50]:
                if not isinstance(m, dict):
                    continue
                nm = str(m.get("name") or "自定义设备")[:64]
                raw = re.sub(r"[^0-9A-Fa-f]", "", str(m.get("mac") or ""))
                if len(raw) != 12:
                    results.append({"name": nm, "ok": False, "error": "MAC 地址无效"})
                    continue
                res = send_magic_packet(raw, str(m.get("ip") or ""), "")
                if not res.get("ok"):
                    results.append({"name": nm, "ok": False, "error": "发送失败"})
                    continue
                rlog("网络唤醒：向自定义设备 %s（%s）发送魔术包" % (nm, raw))
                results.append({"name": nm, "ok": True})
            return self._json({
                "ok": True, "results": results, "count": len(results),
                "sent": sum(1 for r in results if r["ok"]),
            })
        aids = d.get("aids")
        if isinstance(aids, list):
            ids = [str(x) for x in aids if str(x or "").strip()]
            results = []
            for aid in ids:
                with LOCK:
                    a = AGENTS.get(aid)
                if not a:
                    results.append({"aid": aid, "ok": False, "error": "未找到该设备"})
                    continue
                nm = a.get("name") or aid
                mac = str(a.get("mac") or "")
                if not mac:
                    results.append({"aid": aid, "name": nm, "ok": False,
                                    "error": "未上报 MAC 地址"})
                    continue
                res = send_magic_packet(mac, str(a.get("ip") or ""), str(a.get("netmask") or ""))
                if not res.get("ok"):
                    results.append({"aid": aid, "name": nm, "ok": False,
                                    "error": "MAC 地址无效：%s" % mac})
                    continue
                rlog("远程开机：向 %s（%s）发送魔术包 → %s" % (
                    nm, mac, "、".join(res.get("dests") or [])))
                results.append({"aid": aid, "name": nm, "ok": True})
            return self._json({
                "ok": True, "results": results, "count": len(results),
                "sent": sum(1 for r in results if r["ok"]),
            })
        aid = str(d.get("aid") or "")
        with LOCK:
            a = AGENTS.get(aid)
        if not a:
            return self._json({"error": "未找到该设备"}, 404)
        mac = str(a.get("mac") or "")
        if not mac:
            return self._json({
                "error": "设备未上报 MAC 地址，无法发送魔术包。"
                         "请升级被控端到 v1.4.0 后重试。"
            }, 400)
        # 设备 IP 用于算子网广播地址与单播，缺失时退化为纯全局广播
        ip = str(a.get("ip") or "")
        mask = str(a.get("netmask") or "")
        res = send_magic_packet(mac, ip, mask)
        if not res.get("ok"):
            return self._json({
                "error": "MAC 地址无效：%s" % mac,
                "mac": mac,
            }, 400)
        dests = res.get("dests") or []
        rlog("远程开机：向 %s（%s）发送魔术包 → %s" % (
            a.get("name") or aid, mac, "、".join(dests)))
        self._json({
            "ok": True, "mac": mac, "ip": ip,
            "dests": dests,
        })

    def power_agent(self):
        """远程关机 / 重启：把指令排队，等设备下次心跳时下发（单台 aid，或批量 aids 列表）"""
        d = self._body()
        action = str(d.get("action") or "").strip().lower()
        if action not in ("shutdown", "restart"):
            return self._json({"error": "action 只能是 shutdown 或 restart"}, 400)
        label = "关机" if action == "shutdown" else "重启"
        aids = d.get("aids")
        if isinstance(aids, list):
            ids = [str(x) for x in aids if str(x or "").strip()]
            results, queued = [], []
            with LOCK:
                for aid in ids:
                    a = AGENTS.get(aid)
                    if not a:
                        results.append({"aid": aid, "ok": False, "error": "未找到该设备"})
                        continue
                    nm = a.get("name") or aid
                    if not agent_online(a):
                        results.append({"aid": aid, "name": nm, "ok": False,
                                        "error": "设备离线，无法下发指令"})
                        continue
                    POWER_CMDS[aid] = action
                    queued.append(nm)
                    results.append({"aid": aid, "name": nm, "ok": True})
            for nm in queued:
                rlog("下发远程%s：%s（等待设备心跳领取）" % (label, nm))
            return self._json({
                "ok": True, "action": action, "results": results,
                "count": len(results), "queued": len(queued),
            })
        aid = str(d.get("aid") or "")
        with LOCK:
            a = AGENTS.get(aid)
        if not a:
            return self._json({"error": "未找到该设备"}, 404)
        if not agent_online(a):
            return self._json({"error": "设备当前离线，无法下发指令"}, 400)
        with LOCK:
            POWER_CMDS[aid] = action
        rlog("下发远程%s：%s（等待设备心跳领取）" % (
            label, a.get("name") or aid))
        self._json({"ok": True, "action": action})

    def wol_add(self):
        """网络唤醒：手工添加自定义设备（名称 + MAC + 可选 IP）"""
        d = self._body()
        name = str(d.get("name") or "").strip()[:64] or "自定义设备"
        raw = re.sub(r"[^0-9A-Fa-f]", "", str(d.get("mac") or ""))
        if len(raw) != 12:
            return self._json({"error": "MAC 地址格式不正确，应为 6 组十六进制（如 14-DD-A9-E0-32-66）"}, 400)
        mac = "-".join(raw[i:i + 2].upper() for i in range(0, 12, 2))
        ip = str(d.get("ip") or "").strip()[:64]
        if ip and not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", ip):
            return self._json({"error": "IP 地址格式不正确（可留空）"}, 400)
        with LOCK:
            for x in WOL_CUSTOM:
                if x.get("mac") == mac:
                    return self._json({"error": "该 MAC 地址已存在：%s" % x.get("name")}, 400)
            WOL_CUSTOM.append({
                "id": "W%08x" % int(time.time() * 1000),
                "name": name, "mac": mac, "ip": ip, "addedAt": time.time(),
            })
        save_wol()
        rlog("网络唤醒：新增自定义设备 %s（%s）" % (name, mac))
        return self._json({"ok": True, "wol": [dict(x) for x in WOL_CUSTOM]})

    def wol_remove(self):
        """网络唤醒：删除自定义设备"""
        d = self._body()
        wid = str(d.get("id") or "")
        with LOCK:
            gone = next((x for x in WOL_CUSTOM if x.get("id") == wid), None)
            if gone:
                WOL_CUSTOM[:] = [x for x in WOL_CUSTOM if x.get("id") != wid]
        if not gone:
            return self._json({"error": "未找到该自定义设备"}, 404)
        save_wol()
        rlog("网络唤醒：移除自定义设备 %s（%s）" % (gone.get("name"), gone.get("mac")))
        return self._json({"ok": True, "wol": [dict(x) for x in WOL_CUSTOM]})

    def wol_check(self):
        """网络唤醒：ping 探测主机是否已被唤醒（发送魔术包后前端轮询用）"""
        d = self._body()
        up = ping_host(str(d.get("ip") or ""))
        return self._json({"ok": True, "up": bool(up)})

    def runtime_logs(self):
        """返回运行日志（内存优先，主控端刚重启时回落到落盘文件）"""
        d = self._body()
        try:
            limit = max(1, min(int(d.get("limit") or 300), RUNTIME_LOG_MAX))
        except Exception:
            limit = 300
        items = runtime_log_tail(limit)
        if not items:
            items = runtime_log_file_tail(limit)
        out = []
        for it in items:
            ts = it.get("time")
            out.append({
                "time": ts,
                "timeText": it.get("timeText") or (
                    time.strftime("%H:%M:%S", time.localtime(ts)) if ts else "--:--:--"),
                "level": it.get("level") or "info",
                "msg": it.get("msg") or "",
            })
        self._json({"ok": True, "logs": out})

    def silent_control(self):
        """静默更新控制：查询状态 / 开启 / 关闭"""
        d = self._body()
        act = str(d.get("action") or "").strip().lower()
        if act == "on":
            r = start_silent_upgrade(str(d.get("version") or ""))
            if not r.get("ok"):
                return self._json({"error": r.get("error") or "开启失败"}, 400)
            return self._json({"ok": True, "status": silent_status()})
        if act == "off":
            stop_silent_upgrade()
            return self._json({"ok": True, "status": silent_status()})
        self._json({"ok": True, "status": silent_status()})

    def auto_check_control(self):
        """自动检查更新设置：查询 / 开关 / 调整周期"""
        d = self._body()
        act = str(d.get("action") or "").strip().lower()
        if act == "on":
            AUTO_CHECK["enabled"] = True
        elif act == "off":
            AUTO_CHECK["enabled"] = False
        elif act == "silent":
            AUTO_CHECK["autoSilent"] = bool(d.get("value", True))
        if d.get("interval") is not None:
            try:
                iv = int(d.get("interval"))
                if iv >= 300:
                    AUTO_CHECK["interval"] = iv
            except Exception:
                pass
        save_auto_check()
        self._json({"ok": True, "status": auto_check_status()})

    def auto_check_run(self):
        """立即检查一次 GitHub 新版本（可带 force=1 忽略周期限制）"""
        force = str(self._query().get("force") or "") in ("1", "true", "yes")
        res = check_github_update(force=force)
        res["status"] = auto_check_status()
        self._json(res)

    def upload(self):
        name = safe_name(self._query().get("name", ""))
        if not name:
            return self._json({"error": "bad name"}, 400)
        try:
            total = int(self.headers.get("Content-Length") or 0)
        except Exception:
            total = 0
        if total <= 0 or total > MAX_UPLOAD_BYTES:
            self.close_connection = True
            return self._json({"error": "文件为空或超过大小上限 %s" % human(MAX_UPLOAD_BYTES)}, 400)
        with LOCK:
            stem, suf = Path(name).stem, Path(name).suffix
            k = 0
            target = REPO / name
            while target.exists():
                k += 1
                target = REPO / ("%s (%d)%s" % (stem, k, suf))
            tmp = REPO / (target.name + ".uploading")
        ctype = self.headers.get("Content-Type") or ""
        boundary = b""
        if "multipart/form-data" in ctype.lower():
            m = re.search(r"boundary=([^;]+)", ctype)
            if m:
                # 边界值大小写敏感，不能整体 lower()
                boundary = m.group(1).strip().strip('"').encode("utf-8", "replace")
        got = 0
        written = 0
        try:
            with open(tmp, "wb") as f:
                if boundary:
                    # multipart/form-data：跳过分段头部，只保存第一个文件分段的正文
                    endmark = b"\r\n--" + boundary
                    keep = len(endmark)
                    buf = b""
                    started = False
                    done = False
                    while True:
                        if not started:
                            sep = buf.find(b"\r\n\r\n")
                            if sep < 0:
                                if len(buf) > 262144:
                                    buf = b""
                                chunk = self.rfile.read(min(CHUNK, max(0, total - got)))
                                if not chunk:
                                    break
                                got += len(chunk)
                                buf += chunk
                                continue
                            buf = buf[sep + 4:]
                            started = True
                        idx = buf.find(endmark)
                        if idx >= 0:
                            f.write(buf[:idx])
                            written += idx
                            done = True
                            break
                        if len(buf) > keep:
                            f.write(buf[:-keep])
                            written += len(buf) - keep
                            buf = buf[-keep:]
                        if got >= total:
                            break
                        chunk = self.rfile.read(min(CHUNK, total - got))
                        if not chunk:
                            break
                        got += len(chunk)
                        buf += chunk
                    if not done and started and buf:
                        f.write(buf)
                        written += len(buf)
                else:
                    while got < total:
                        chunk = self.rfile.read(min(CHUNK, total - got))
                        if not chunk:
                            break
                        f.write(chunk)
                        written += len(chunk)
                        got += len(chunk)
                if written > 0:
                    f.flush()
                    os.fsync(f.fileno())
        except Exception:
            pass
        if written <= 0 or (not boundary and got != total):
            try:
                tmp.unlink()
            except Exception:
                pass
            return self._json({"error": "上传中断"}, 400)
        os.replace(tmp, target)
        _DIR_CACHE.clear()
        self._json({"ok": True, "name": target.name, "size": written, "repo": repo_list()})

    def upload_release(self):
        """发布新版 LANPush-Agent.exe，自动计算 SHA-256 供被控端校验（F19）"""
        global RELEASE
        q = self._query()
        try:
            total = int(self.headers.get("Content-Length") or 0)
        except Exception:
            total = 0
        if total <= 0 or total > 512 * 1024 * 1024:
            return self._json({"error": "升级包为空或超过 512 MB"}, 400)
        tmp = DATA / ".release.uploading"
        sha = hashlib.sha256()
        got = 0
        with open(tmp, "wb") as f:
            while got < total:
                chunk = self.rfile.read(min(CHUNK, total - got))
                if not chunk:
                    break
                f.write(chunk)
                sha.update(chunk)
                got += len(chunk)
            if got == total:
                f.flush()
                os.fsync(f.fileno())
        if got != total:
            try:
                tmp.unlink()
            except Exception:
                pass
            return self._json({"error": "上传中断"}, 400)
        ver = str(q.get("version") or "").strip()[:16]
        if not re.match(r"^\d+(\.\d+){1,3}$", ver):
            m = re.search(r"(\d+\.\d+(?:\.\d+){1,2})", str(q.get("filename") or ""))
            ver = m.group(1) if m else bump_patch(VERSION)
        os.replace(tmp, RELEASE_EXE)
        RELEASE = {
            "version": ver,
            "size": got,
            "sha256": sha.hexdigest(),
            "uploadedAt": time.strftime("%Y-%m-%d %H:%M"),
            "notes": str(q.get("notes") or "")[:300],
        }
        save_json(RELEASE_PATH, RELEASE)
        rlog("发布新版被控端：v%s（%s，SHA256 %s）" % (ver, human(got), sha.hexdigest()[:12]))
        # 上传时带 silent=1 → 发布即静默更新，所有设备自动替换
        if str(q.get("silent") or "").strip() in ("1", "true", "yes"):
            res = start_silent_upgrade(ver)
            if res.get("ok"):
                rlog("已开启静默更新：%d 台设备将自动替换到 v%s" % (res.get("count", 0), ver))
        self._json({"ok": True, "release": release_info()})

    def start_upgrade(self):
        """创建远程升级批次，写入心跳待下发队列（F19）"""
        d = self._body()
        rel = release_info()
        if not rel:
            return self._json({"error": "请先发布新版 LANPush-Agent.exe"}, 400)
        agents = [str(x) for x in (d.get("agents") or [])]
        if not agents:
            return self._json({"error": "请先选择要升级的设备"}, 400)
        ver = str(d.get("version") or rel["version"])[:16]
        if ver != rel["version"]:
            return self._json({"error": "目标版本与已发布升级包不一致"}, 400)
        scope = str(d.get("scope") or "手动选择")[:80]
        uid = "U" + time.strftime("%Y%m%d%H%M%S") + str(int(time.time() * 1000) % 1000).zfill(3)
        token = uuid.uuid4().hex[:12]
        old_ones = []
        with LOCK:
            rows = []
            for aid in agents:
                a = AGENTS.get(aid) or {}
                aver = str(a.get("ver") or "")
                # 版本过旧 → 无法远程升级，当场标注并给出人工迁移指引，
                # 而不是让任务永远停在「等待中 0%」。
                if not agent_can_upgrade(a):
                    old_ones.append({"aid": aid, "name": a.get("name", aid), "ver": aver})
                    rows.append({
                        "aid": aid, "name": a.get("name", aid), "from": aver,
                        "to": ver, "status": "unsupported", "pct": 0,
                        "msg": "被控端 v%s 早于 v%s，不支持远程升级，请用「升级引导包」人工替换一次" % (
                            aver or "未知", MIN_UPGRADABLE_VER),
                    })
                    continue
                rows.append({
                    "aid": aid, "name": a.get("name", aid), "from": aver,
                    "to": ver, "status": "pending", "pct": 0, "msg": "",
                })
                UPGRADE_PENDING[aid] = {
                    "id": uid, "version": ver, "size": rel["size"], "sha256": rel["sha256"],
                    "token": token,
                }
            UPGRADES.insert(0, {
                "id": uid, "at": time.strftime("%m-%d %H:%M"), "version": ver,
                "scope": scope, "status": "running", "token": token, "rows": rows,
            })
            del UPGRADES[20:]
            save_upgrades()
        rlog("创建升级批次：v%s → %d 台设备（%s）" % (
            ver, len(agents), scope))
        if old_ones:
            rlog("有 %d 台设备版本过旧，无法远程升级，需人工替换" % len(old_ones), "warn")
        self._json({"ok": True, "id": uid, "unsupported": old_ones})

    def upgrade_status(self):
        d = self._body()
        apply_upgrade_progress(str(d.get("aid") or ""), d)
        self._json({"ok": True})

    def make_bootstrap(self):
        """生成「升级引导包」：新版 exe + 一键替换脚本，放入待分发目录

        用途：v1.0.3 之前的被控端不认心跳里的 update 指令，无法被远程升级，
        必须人工换一次 exe。把引导包通过普通「新建分发」送到设备，
        双击脚本即可完成替换并重启，data/ 下的机器 ID 不丢失。
        """
        rel = release_info()
        if not rel:
            return self._json({"error": "请先发布新版 LANPush-Agent.exe"}, 400)
        ver = rel["version"]
        try:
            folder = REPO / ("升级引导包 v%s" % ver)
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copy2(RELEASE_EXE, folder / ("LANPush-Agent-%s.exe" % ver))
            script = folder / "升级被控端.bat"
            script.write_bytes(make_bootstrap_bat(ver).encode("gbk", errors="replace"))
        except Exception as e:
            return self._json({"error": "生成引导包失败：%s" % e}, 500)
        _DIR_CACHE.clear()
        self._json({"ok": True, "folder": folder.name, "repo": repo_list(),
                    "msg": "已生成「%s」，请在「新建分发」中把它发给旧版设备，双击 bat 即可升级" % folder.name})

    def upgrade_verify(self):
        """替换助手轮询：新版本是否已上报心跳（不修改设备状态）

        优先用 upgrade token 判定 —— 新版 exe 的内部 VERSION 可能与发布包标称版本
        不一致（例如标 v1.0.4、exe 内写 v1.0.3），此时按版本比对会永远失败并误回滚。
        token 写入被控端 data 目录，重启后仍保留，可准确证明「新的 exe 已跑起来」。
        """
        q = self._query()
        aid, ver = str(q.get("aid") or ""), str(q.get("ver") or "")
        token = str(q.get("token") or "")
        with LOCK:
            a = AGENTS.get(aid) or {}
            online = agent_online(a)
            cur = a.get("ver", "")
            got_token = str(a.get("upgToken") or "")
            ok = bool(online and ((token and got_token == token) or (ver and cur == ver)))
        self._json({"ok": ok, "ver": cur})

    def download(self):
        q = self._query()
        if q.get("release") == "1":
            if not release_info():
                return self._json({"error": "no release"}, 404)
            path = RELEASE_EXE
        else:
            tid, idx = q.get("task", ""), q.get("i", "")
            with LOCK:
                t = TASKS.get(tid)
                if not t:
                    return self._json({"error": "no task"}, 404)
                try:
                    f = t["files"][int(idx)]
                except Exception:
                    return self._json({"error": "no file"}, 404)
            rel = str(f.get("rel") or f.get("name") or "")
            if not rel or ".." in rel.replace("\\", "/").split("/"):
                return self._json({"error": "bad path"}, 400)
            path = (REPO / rel.replace("\\", "/")).resolve()
            try:
                path.relative_to(REPO.resolve())
            except Exception:
                return self._json({"error": "bad path"}, 403)
        if not path.is_file():
            return self._json({"error": "file missing"}, 404)
        size = path.stat().st_size
        start = 0
        m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
        if m:
            start = int(m.group(1))
            end = min(size - 1, int(m.group(2))) if m.group(2) else size - 1
        else:
            end = size - 1
        if start >= size or end < start:
            return self._send(416, b"", "text/plain", {"Content-Range": "bytes */%d" % size})
        length = end - start + 1
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if m:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(CHUNK, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True


def state_payload() -> dict:
    now = time.time()
    with LOCK:
        agents = []
        for a in AGENTS.values():
            agents.append(
                {
                    "id": a.get("id"),
                    "name": a.get("name"),
                    "ip": a.get("ip"),
                    "online": agent_online(a),
                    "saveDir": a.get("saveDir"),
                    "free": a.get("free"),
                    "freeText": human(a.get("free")) if (a.get("free") is not None and a.get("free") >= 0) else "无法获取",
                    "diskTotal": a.get("diskTotal") or 0,
                    "diskUsed": a.get("diskUsed") or 0,
                    "diskTotalText": human(a.get("diskTotal") or 0),
                    "diskOk": bool(a.get("diskOk")),
                    "diskDrive": a.get("diskDrive") or "",
                    "mac": a.get("mac") or "",
                    "ips": a.get("ips") or [],
                    "netmask": a.get("netmask") or "",
                    "ver": a.get("ver"),
                    "canUpgrade": agent_can_upgrade(a),
                "autoStart": bool(a.get("autoStart")),
                "mem": a.get("mem") or 0,
                    "cap": a.get("cap"),
                    "ago": int(now - a.get("last", now)),
                }
            )
        agents.sort(key=lambda x: (not x["online"], (x["name"] or "").lower()))
        tasks = []      # 本次运行的进度（重启即清空）
        for tid in reversed(TASK_ORDER):
            t = TASKS.get(tid)
            if t:
                tasks.append(t)
            if len(tasks) >= 30:
                break
        history = sorted(HISTORY, key=lambda r: r.get("time") or 0, reverse=True)
    ip = lan_ip()
    return {
        "app": APP_NAME,
        "version": VERSION,
        "host": {
            "ip": ip,
            "port": ACTIVE_PORT,
            "url": "http://%s:%d" % (ip, ACTIVE_PORT),
            "repo": str(REPO),
            "hostname": socket.gethostname(),
        },
        "agents": agents,
        "repo": repo_list(),
        "tasks": tasks,
        "history": history,
        "defaultDir": str(CFG.get("defaultDir") or ""),
        "stats": stats_payload(),
        "release": release_info(),
        "upgrades": list(UPGRADES[:20]),
        "silent": silent_status(),
        "bundledAgent": {"version": BUNDLED.get("version", "")},
        "autoCheck": auto_check_status(),
        "wol": [dict(x) for x in WOL_CUSTOM],
        "nasMode": NAS_MODE,
        # 鉴权模型：网关入口由 fnOS 登录态保护；直连端口视为可信内网
        "auth": "gateway" if GATEWAY_MODE else "none",
        "gatewayPrefix": GATEWAY_PREFIX if GATEWAY_MODE else "",
    }


def html_page() -> str:
    path = BASE / "web" / "index.html"
    if getattr(sys, "frozen", False):
        cand = Path(getattr(sys, "_MEIPASS", BASE)) / "web" / "index.html"
        if cand.is_file():
            path = cand
    try:
        page = path.read_text(encoding="utf-8")
        # 统一网关入口下修正相对静态资源；API 前缀与令牌由页面内 apiUrl() 处理
        if GATEWAY_MODE:
            prefix = GATEWAY_PREFIX.rstrip("/")
            page = page.replace('href="logo.png"', 'href="%s/logo.png"' % prefix)
            page = page.replace('src="logo.png"', 'src="%s/logo.png"' % prefix)
        return page
    except Exception as e:
        return "<h1>界面文件缺失</h1><pre>%s\n%s</pre>" % (path, e)


_HOST_MUTEX = None
_UNIX_LOCK_FH = None


def single_instance() -> bool:
    """Windows 命名互斥体 / Linux flock，防止重复运行产生多进程抢端口与 UDP 8098"""
    global _HOST_MUTEX, _UNIX_LOCK_FH
    if sys.platform != "win32":
        import fcntl
        try:
            fh = open(DATA / "host.lock", "w")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.write(str(os.getpid()))
            fh.flush()
            _UNIX_LOCK_FH = fh
            return True
        except Exception as e:
            # 锁文件写不了（目录权限问题）不能当成「已有实例」，否则服务永远起不来
            print("无法创建单实例锁（%s）：%s" % (DATA / "host.lock", e), file=sys.stderr)
            return True
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        for name in ("Global\\LANPushHostMutex_%d" % int(CFG.get("port") or 8080),
                     "Local\\LANPushHostMutex_%d" % int(CFG.get("port") or 8080)):
            ctypes.set_last_error(0)
            h = kernel32.CreateMutexW(None, False, name)
            err = ctypes.get_last_error()
            if not h:
                continue
            if err == 183:  # ERROR_ALREADY_EXISTS
                return False
            _HOST_MUTEX = h
            return True
        return True
    except Exception:
        return True


def ensure_firewall():
    """尽力为专用网络放行发现与控制台端口（非管理员时静默跳过）"""
    if sys.platform != "win32":
        return
    rules = [
        ("LANPush 主控端发现", "UDP", "8098,8099"),
        ("LANPush 主控端控制台", "TCP", "%d-%d" % (int(CFG.get("port") or 8080), int(CFG.get("port") or 8080) + 11)),
    ]
    for name, proto, ports in rules:
        try:
            subprocess.run(
                ["netsh", "advfirewall", "firewall", "add", "rule",
                 "name=" + name, "dir=in", "action=allow", "profile=private",
                 "protocol=" + proto, "localport=" + ports, "enable=yes"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=6,
            )
        except Exception:
            pass


if hasattr(socketserver, "UnixStreamServer"):
    class _UnixThreadingServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        allow_reuse_address = True
else:
    _UnixThreadingServer = None


def main():
    global ACTIVE_PORT, GATEWAY_MODE
    args = BOOT_ARGS
    if args.port:
        ACTIVE_PORT = args.port
        CFG["port"] = args.port
    socket_path = args.socket or (os.environ.get("LANPUSH_SOCKET") or "")
    if socket_path:
        GATEWAY_MODE = True

    if not single_instance():
        if NAS_MODE:
            print("已有主控实例在运行，退出。", file=sys.stderr)
            sys.exit(1)
        try:
            p = int((DATA / "active_port.txt").read_text(encoding="utf-8").strip())
        except Exception:
            p = int(CFG.get("port") or 8080)
        webbrowser.open("http://127.0.0.1:%d" % p)
        os._exit(0)
    ensure_firewall()
    load_history()
    load_upgrades()
    load_wol()
    load_auto_check()
    load_agents()
    threading.Thread(target=history_flush_loop, daemon=True).start()
    threading.Thread(target=auto_check_loop, daemon=True).start()
    threading.Thread(target=agents_flush_loop, daemon=True).start()
    atexit.register(lambda: _AGENTS_DIRTY and save_agents())
    atexit.register(lambda: _HISTORY_DIRTY and save_history())

    port = int(CFG.get("port") or 8080)
    httpd = None
    for attempt in range(12):
        try:
            httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            break
        except OSError:
            port += 1
    if httpd is None:
        err = "启动失败：端口 %d-%d 都被占用，请修改端口后重试。" % (port - 12, port - 1)
        if os.environ.get("TRIM_TEMP_LOGFILE"):
            with open(os.environ["TRIM_TEMP_LOGFILE"], "w", encoding="utf-8") as f:
                f.write(err)
        msgbox(err)
        return
    ACTIVE_PORT = port
    try:
        (DATA / "active_port.txt").write_text(str(port), encoding="utf-8")
    except Exception:
        pass
    httpd.daemon_threads = True
    unix_httpd = None
    if socket_path and _UnixThreadingServer is not None:
        sock_file = Path(socket_path)
        sock_file.parent.mkdir(parents=True, exist_ok=True)
        try:
            if sock_file.exists() or sock_file.is_symlink():
                sock_file.unlink()
            unix_httpd = _UnixThreadingServer(str(sock_file), Handler)
        except Exception as e:
            # 网关 Socket 起不来不致命：降级为仅 TCP 模式，控制台仍可从 http://<NAS_IP>:<port>/ 访问
            warn = "统一网关 Socket 不可用（%s），已降级为仅 TCP 模式：http://<NAS_IP>:%d/" % (e, port)
            print(warn, file=sys.stderr)
            if os.environ.get("TRIM_TEMP_LOGFILE"):
                try:
                    with open(os.environ["TRIM_TEMP_LOGFILE"], "w", encoding="utf-8") as f:
                        f.write(warn)
                except Exception:
                    pass
            unix_httpd = None
        threading.Thread(target=unix_httpd.serve_forever, daemon=True).start()
    threading.Thread(target=discovery_loop, daemon=True).start()
    threading.Thread(target=discovery_reply_loop, daemon=True).start()
    url = "http://127.0.0.1:%d" % port
    open_url = url
    if CFG.get("autoOpenBrowser", True) and not args.no_browser and not NAS_MODE:
        threading.Timer(0.8, lambda: webbrowser.open(open_url)).start()
    print("%s %s 已启动" % (APP_NAME, VERSION))
    print("本机访问：%s" % open_url)
    print("局域网访问：http://%s:%d" % (lan_ip(), port))
    if socket_path:
        print("统一网关 Socket：%s" % socket_path)
    print("文件仓库：%s" % REPO)

    rlog("%s %s 已启动" % (APP_NAME, VERSION))
    rlog("监听 http://%s:%d　文件仓库：%s" % (lan_ip(), port, REPO))
    if NAS_MODE:
        rlog("运行模式：飞牛 NAS（局域网直连，不鉴权）")
    else:
        rlog("运行模式：Windows 主控端")
    # 主控端自带的被控端升级包：内置版本更新时自动发布并开启静默更新
    adopt_bundled_agent()
    # 自动检查 GitHub 新版本（延迟启动，避免和内置包发布竞争；失败不影响主流程）
    def _deferred_auto_check():
        time.sleep(20)
        try:
            with LOCK:
                en = bool(AUTO_CHECK.get("enabled"))
            if en:
                check_github_update(force=True)
        except Exception:
            pass
    threading.Thread(target=_deferred_auto_check, daemon=True).start()

    def open_console():
        webbrowser.open(open_url)

    def open_repo():
        if NAS_MODE or sys.platform != "win32":
            return
        try:
            subprocess.Popen(["explorer", str(REPO)])
        except Exception:
            pass

    def do_exit():
        try:
            # shutdown 必须在 serve_forever 之外的线程调用，否则会死锁
            threading.Thread(target=httpd.shutdown, daemon=True).start()
            httpd.server_close()
        except Exception:
            pass
        if unix_httpd is not None:
            try:
                threading.Thread(target=unix_httpd.shutdown, daemon=True).start()
                unix_httpd.server_close()
            except Exception:
                pass
            try:
                Path(socket_path).unlink()
            except Exception:
                pass
        try:
            save_history()
        except Exception:
            pass
        try:
            (DATA / "active_port.txt").unlink()
        except Exception:
            pass
        stop_tray()
        time.sleep(0.35)
        os._exit(0)

    def res_path(rel):
        """兼容源码运行与 PyInstaller 打包后的资源路径（含 exe 同级目录）"""
        for root in (Path(getattr(sys, "_MEIPASS", BASE)), BASE, Path(sys.executable).resolve().parent):
            cand = root / rel
            if cand.is_file():
                return str(cand)
        return str(BASE / rel)

    items = [
        (1001, "打开控制台", open_console),
        (1002, "打开文件仓库", open_repo),
        (1003, None, None),
        (1004, "退出主控端", do_exit),
    ]

    # 托盘消息循环必须在主线程；服务放后台线程
    if tray_available():
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        run_tray(
            "LANPush 主控端", items,
            on_double_click=open_console, icon_id=IDI_INFORMATION,
            icon_path=res_path("icons/host.ico"),
            tip="已启动：http://%s:%d" % (lan_ip(), port),
        )
        do_exit()
    else:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            do_exit()


if __name__ == "__main__":
    main()
