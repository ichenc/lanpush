# -*- coding: utf-8 -*-
"""
LANPush 被控端
- 启动后自动发现主控端（同一局域网 UDP 广播），无需手工填 IP
- 轮询任务，按 Range 断点续传下载到指定目录
- 传输进度实时回报主控端，失败自动重试
"""
import concurrent.futures
import hashlib
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from tray import tray_available, run_tray, stop_tray, IDI_APPLICATION, IDI_WARNING

VERSION = "1.4.5"
APP_NAME = "LANPush 被控端"
AGENT_EXE_NAME = "LANPush-Agent.exe"   # 设备上的固定落地名（不带版本号，升级不换路径）
DISCOVERY_PORT = 8099        # 主控 -> 被控，广播
DISCOVERY_REPLY_PORT = 8098  # 被控 -> 主控，主动询问
CHUNK = 1024 * 1024
IDLE_INTERVAL = 2.0
MAX_RETRY = 5

# 托盘相关状态，供菜单展示
STATUS = {"base": "", "last_ok": 0.0, "device": "", "running": True,
          "mac": "", "ips": [], "powerAck": "", "macAt": 0.0}
CFG_LIVE = {"saveDir": "", "server": "", "name": "", "id": ""}  # 内存中的实时配置（托盘改动立即生效）
# 正在传输的任务数：>0 时推迟升级，避免升级重启打断传输
BUSY = {"tasks": 0}
PENDING_UPDATE = {}    # 因传输中而推迟的升级指令，传输结束后执行
# 主控端要求复核 MAC 时置 True：下一拍心跳重新读取系统真实 MAC 并以 macReal 上报。
# 不能在同一次请求里读 resp.macCheck（resp 还没返回），那会 NameError 导致永远连不上主控。
MAC_RECHECK = {"pending": False}
FORCE_DISCOVER = False  # 托盘「重新寻找主控端」触发立即重新发现
MANUAL_SERVER = ""      # 托盘「设置主控地址」即时生效的主控 URL
# 远程升级状态（F19）：后台线程执行下载/替换，心跳线程照常上报进度
UPDATE_LOCK = threading.Lock()
UPDATE_STATE = {}
UPDATE_DONE_IDS = set()
# 资源占用统计：用于判断「占用不大」时再询问开机自启
NET_STATS = {"down": 0, "up": 0}


# ---------------------------------------------------------------- 开机自启
AUTOSTART_NAME = "LANPushAgent"
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 询问阈值：内存 < 150MB、CPU < 8%、累计流量 < 20MB 才认为「占用不大」
AUTOSTART_MEM_MB = 150.0
AUTOSTART_CPU_PCT = 8.0
AUTOSTART_NET_MB = 20.0


def autostart_enabled() -> bool:
    """当前用户是否已设置开机自启"""
    if sys.platform != "win32":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_READ) as k:
            winreg.QueryValueEx(k, AUTOSTART_NAME)
        return True
    except Exception:
        return False


def autostart_command() -> str:
    exe = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(sys.argv[0]).resolve()
    return '"%s"' % exe


def repair_autostart_path() -> bool:
    """自愈：exe 文件名带版本号后，升级换名会让注册表里的自启路径指向旧文件。

    每次启动时检查：若已开启自启、但注册表记录的路径不是当前 exe，
    就把它改成当前 exe 路径，避免升级后开机自启失效。
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    try:
        import winreg

        cur = autostart_command()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
        if str(val or "").strip() == cur:
            return False
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, cur)
        log("开机自启路径已更新为：%s" % cur)
        return True
    except FileNotFoundError:
        return False
    except Exception as e:
        log("开机自启路径检查失败：%s" % e)
        return False


def set_autostart(enable: bool) -> bool:
    """写入 / 移除当前用户的开机启动项（不需要管理员权限）"""
    if sys.platform != "win32":
        return False
    if not getattr(sys, "frozen", False):
        log("源码模式下无法设置开机自启，请使用打包后的 LANPush-Agent.exe")
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, autostart_command())
                log("已设置开机自启：%s" % autostart_command())
            else:
                try:
                    winreg.DeleteValue(k, AUTOSTART_NAME)
                    log("已取消开机自启")
                except FileNotFoundError:
                    pass
        return True
    except Exception as e:
        log("设置开机自启失败：%s" % e)
        return False


def process_memory_mb() -> float:
    """当前进程工作集内存（MB）"""
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        cnt = PMC()
        cnt.cb = ctypes.sizeof(cnt)
        psapi = ctypes.WinDLL("psapi")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(PMC), ctypes.c_uint32]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
        h = kernel32.GetCurrentProcess()
        if psapi.GetProcessMemoryInfo(h, ctypes.byref(cnt), cnt.cb):
            return float(cnt.WorkingSetSize) / 1048576.0
    except Exception:
        pass
    return 0.0


_CPU_SAMPLE = {"t": 0.0, "k": 0, "u": 0}


def process_cpu_percent() -> float:
    """进程 CPU 占用百分比（两次采样差值）"""
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        kern, usr = wintypes.FILETIME(), wintypes.FILETIME()
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.GetProcessTimes.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.FILETIME),
                                             ctypes.POINTER(wintypes.FILETIME), ctypes.POINTER(wintypes.FILETIME)]
        kernel32.GetProcessTimes.restype = wintypes.BOOL
        h = kernel32.GetCurrentProcess()
        if not kernel32.GetProcessTimes(h, ctypes.byref(kern), ctypes.byref(usr)):
            return 0.0

        def val(ft):
            return (ft.dwHighDateTime << 32) | ft.dwLowDateTime

        now = time.time()
        k, u = val(kern), val(usr)
        prev_t, prev_k, prev_u = _CPU_SAMPLE["t"], _CPU_SAMPLE["k"], _CPU_SAMPLE["u"]
        _CPU_SAMPLE.update({"t": now, "k": k, "u": u})
        if not prev_t:
            return 0.0
        dt = now - prev_t
        if dt <= 0:
            return 0.0
        used = ((k - prev_k) + (u - prev_u)) / 1e7
        return max(0.0, min(100.0, used / dt * 100.0))
    except Exception:
        return 0.0


# ---------------------------------------------------------------- 基础
def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE = base_dir()
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
CONFIG_PATH = DATA / "agent_config.json"
LOG_PATH = DATA / "agent.log"
UPGRADE_TOKEN_PATH = DATA / "upgrade_token.txt"  # 替换成功后写入，重启后上报给主控端

LOG_LOCK = threading.Lock()


def log(msg: str):
    line = time.strftime("%m-%d %H:%M:%S") + "  " + msg
    with LOG_LOCK:
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2 * 1024 * 1024:
                try:
                    LOG_PATH.replace(LOG_PATH.with_suffix(".old.log"))
                except Exception:
                    pass
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def disk_of(path: str) -> str:
    """取路径所在盘符，例如 D:\\LAN接收 -> D:"""
    try:
        drive = os.path.splitdrive(os.path.abspath(path))[0]
        return drive.upper() or ""
    except Exception:
        return ""


def volume_info(path: str) -> dict:
    """采集磁盘信息。

    返回 {free, total, used, ok}：
    - ok=False 表示探测失败（磁盘不存在、权限不足、被拔出）
    - 调用方用 free=-1 表示失败，避免与「真的是 0 字节」混淆
    """
    info = {"free": -1, "total": 0, "used": 0, "ok": False, "drive": disk_of(path)}
    try:
        import shutil

        usage = shutil.disk_usage(path)
        info["free"] = int(usage.free)
        info["total"] = int(usage.total)
        info["used"] = int(usage.total - usage.free)
        info["ok"] = True
    except Exception:
        pass
    return info


# 选盘门槛：系统保留 / OEM 恢复分区往往只有几百 MB，绝不能选
MIN_VOLUME_TOTAL = 20 * 1024 * 1024 * 1024   # 候选盘总容量至少 20 GB
MIN_VOLUME_FREE = 2 * 1024 * 1024 * 1024     # 候选盘剩余空间至少 2 GB


def default_save_dir() -> str:
    """挑一个真正可写、且容量足够的接收目录。

    v1.3.0 起不再盲目选 D:\\ / E:\\：
    很多机器的 D: 是「系统保留」分区（总容量仅几百 MB），
    选它会导致设备只剩余几百 KB 可用空间，分发必然失败。
    这里要求候选盘总容量 >= 20 GB 且剩余 >= 2 GB，
    并在合格候选里优先选剩余空间最大的那个。
    都不合格时回退到 exe 同级的「接收」目录。
    """
    # 优先用用户目录下的「桌面\被控\接收」，与日常使用习惯一致，
    # 也避免往系统盘根目录（C:\LAN接收）里塞文件。
    home = os.path.join(os.path.expanduser("~"), "Desktop", "被控", "接收")
    try:
        os.makedirs(home, exist_ok=True)
        t = os.path.join(home, ".write_test")
        with open(t, "wb") as f:
            f.write(b"1")
        os.remove(t)
        vol = volume_info(home)
        if vol["ok"] and vol["total"] >= MIN_VOLUME_TOTAL and vol["free"] >= MIN_VOLUME_FREE:
            return home
    except Exception:
        pass

    best = None          # (剩余空间, 目录)
    for d in ("D:\\", "E:\\", "F:\\"):
        if not os.path.isdir(d):
            continue
        vol = volume_info(d)
        if not vol["ok"]:
            continue
        if vol["total"] < MIN_VOLUME_TOTAL or vol["free"] < MIN_VOLUME_FREE:
            continue
        cand = os.path.join(d, "LAN接收")
        try:
            os.makedirs(cand, exist_ok=True)
            t = os.path.join(cand, ".write_test")
            with open(t, "wb") as f:
                f.write(b"1")
            os.remove(t)
        except Exception:
            continue
        if best is None or vol["free"] > best[0]:
            best = (vol["free"], cand)
    if best:
        return best[1]
    fallback = BASE / "接收"
    try:
        fallback.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return str(fallback)


def local_ips() -> list:
    """列出本机 IPv4 地址（尽量完整，用于局域网排查）"""
    out = []
    try:
        host = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in host or []:
            if ip and ip not in out:
                out.append(ip)
    except Exception:
        pass
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and ip not in out:
                out.insert(0, ip)
        finally:
            s.close()
    except Exception:
        pass
    return out[:8]


def local_netmask(ip: str) -> str:
    """取本机所在网段的子网掩码（用于主控端计算子网广播地址，实现远程开机）。

    主控端在别的机器上，只能靠被控端自己上报掩码；
    拿不到时退回 255.255.255.255（等价于全局广播）。
    """
    ip = str(ip or "")
    if not ip:
        return "255.255.255.255"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            local = s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        local = ip

    # Windows：解析 ipconfig /all，取本机 IPv4 所在行下方的掩码
    if sys.platform == "win32":
        try:
            out = subprocess.run(
                ["ipconfig", "/all"], capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout or b""
            if isinstance(out, bytes):
                text = out.decode("utf-8", "ignore")
                if local not in text:
                    text = out.decode("gbk", "ignore")
            else:
                text = str(out)
            if local in text:
                lines = text.splitlines()
                for i, line in enumerate(lines):
                    if local not in line:
                        continue
                    for j in range(i + 1, min(i + 6, len(lines))):
                        nxt = lines[j]
                        if ":" not in nxt:
                            break
                        val = nxt.split(":", 1)[-1].strip()
                        val = re.split(r"[(（]", val)[0].strip()
                        if re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", val):
                            parts = val.split(".")
                            if all(0 <= int(x) <= 255 for x in parts):
                                return val
        except Exception:
            pass
        return "255.255.255.255"

    # Linux/macOS：走 ip route
    try:
        out = subprocess.run(["ip", "-4", "route", "get", local],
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


def _ipconfig_macs() -> list:
    """从 ipconfig /all 解析出所有网卡的物理地址（按出现顺序）。

    返回形如 ["40-16-7E-AB-66-78", ...]。
    刻意不用「物理地址 / Physical Address」这类关键词——中文系统里
    ipconfig 是 GBK 编码，按关键词匹配容易踩到本地化差异；
    这里改用「冒号后是 MAC 格式」这一与语言无关的特征。
    """
    out = []
    try:
        raw = subprocess.run(
            ["ipconfig", "/all"], capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout or b""
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", "ignore")
            if "�" in text or not any(c.isascii() and c.isalpha() for c in text):
                text = raw.decode("gbk", "ignore")
        else:
            text = str(raw)
        pat = re.compile(r"^([0-9A-Fa-f]{2}(?:[-:][0-9A-Fa-f]{2}){5})\s*$")
        for line in text.splitlines():
            if ":" not in line:
                continue
            # 只取「冒号后整段就是 MAC」的行；
            # 用正则搜索整行会误匹配 DHCPv6 DUID（00-01-00-01-...）这类非网卡地址
            val = line.split(":", 1)[-1].strip()
            m = pat.match(val)
            if not m:
                continue
            hexs = re.split(r"[-:]", m.group(1))
            mac = "-".join(h.upper() for h in hexs)
            if mac not in out:
                out.append(mac)
    except Exception:
        pass
    return out


def local_mac(force: bool = False) -> str:
    """取本机主网卡 MAC（大写带分隔符，如 40-16-7E-AB-66-78）。

    v1.4.0 修正一个致命 bug：
    之前用 uuid.getnode() 再按 i=0..5 从低位取字节拼装，
    得到的是**字节序颠倒**的地址（真实 40-16-7E-AB-66-78 被报成 78-66-AB-7E-16-40）。
    MAC 写反会让 Wake-on-LAN 魔术包发到不存在的网卡 —— 远程开机永远无效，
    而走 IP 心跳的远程关机不受影响，正好表现为「关机能用、开机不行」。

    现在优先解析 ipconfig /all 取真实物理网卡地址（与系统显示一致），
    并跳过虚拟网卡（随机地址：首字节 bit1 置 1）。
    结果缓存 60 秒，避免每次心跳都跑 ipconfig。
    """
    if not force:
        cached = STATUS.get("mac", "")
        if cached and (time.time() - STATUS.get("macAt", 0)) < 60:
            return cached
    macs = _ipconfig_macs()
    # 过滤虚拟/随机网卡：本地管理位（首字节 bit1）置 1 的是随机生成地址
    real = []
    for m in macs:
        try:
            first = int(m.split("-")[0], 16)
        except Exception:
            continue
        if first & 0x02:
            continue
        real.append(m)
    result = ""
    if real:
        result = real[0]
    else:
        # 兜底：uuid.getnode()，注意字节序要用大端
        try:
            node = uuid.getnode()
            if node and not (node >> 40) & 0x01:
                b = [(node >> (8 * (5 - i))) & 0xFF for i in range(6)]
                result = "-".join("%02X" % x for x in b)
        except Exception:
            pass
        if not result and macs:
            result = macs[0]
    if result:
        STATUS["mac"] = result
        STATUS["macAt"] = time.time()
    return result


def default_id() -> str:
    try:
        hostname = socket.gethostname()
    except Exception:
        hostname = "PC"
    # 用真实 MAC 的后 3 字节做设备 ID 后缀（与网卡地址一致，便于人工识别设备）
    mac = local_mac()
    tail = mac.replace("-", "")[-6:] if mac else format(uuid.getnode(), "x")[-6:]
    raw = hostname + "-" + tail
    return raw


def current_hostname() -> str:
    """读取系统当前计算机名（改用机器名后以此为准）"""
    try:
        return (socket.gethostname() or "").strip()
    except Exception:
        return ""


def load_config() -> dict:
    cfg = {"server": "", "saveDir": "", "id": "", "name": ""}
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg.update(json.load(f) or {})
    except Exception:
        pass
    if not cfg.get("id"):
        cfg["id"] = default_id()
    # 克隆自愈：整盘克隆 / 直接拷贝运行目录会把别人的设备 ID 带过来，
    # 两台电脑共用一个 ID 时在主控端互相顶掉（列表里只剩一台、来回变名）。
    # ID 后缀嵌的就是本机 MAC 后 6 位 —— 与当前真实 MAC 对不上就重新生成。
    try:
        _tail = (local_mac() or "").replace("-", "")[-6:]
    except Exception:
        _tail = ""
    if _tail and cfg.get("id"):
        m = re.match(r"^(.*)-([0-9A-Za-z]{6})$", str(cfg["id"]))
        if m and m.group(2).upper() != _tail.upper():
            oldid = cfg["id"]
            _host = current_hostname() or m.group(1) or "PC"
            cfg["id"] = "%s-%s" % (_host, _tail)
            log("设备 ID %s 与本机 MAC 不符（多为克隆残留），已重置为 %s" % (oldid, cfg["id"]))
    # 关键修复：机器名每次启动都以系统当前值为准，
    # 否则改完电脑名后配置文件里仍是旧的 DESKTOP-xxx。
    osname = current_hostname()
    if osname and not cfg.get("nameLocked"):
        cfg["name"] = osname
    if not cfg.get("name"):
        cfg["name"] = osname or "PC"
    if not cfg.get("saveDir"):
        cfg["saveDir"] = default_save_dir()
    else:
        # 自愈：旧版本可能把接收目录选到了「系统保留」这类几百 MB 的小分区
        # （表现为设备只剩几百 KB 可用空间，分发必然失败），
        # 或者直接落在盘根目录（如 C:\LAN接收）。
        # 这两种情况都自动改到一个够用且好找的目录；
        # 用户手工设过的大容量目录不受影响。
        cur = str(cfg["saveDir"])
        vol = volume_info(cur)
        small = bool(vol["ok"] and vol["total"] < MIN_VOLUME_TOTAL)
        at_root = os.path.dirname(os.path.abspath(cur)) == os.path.abspath(disk_of(cur) + os.sep)
        if small or at_root:
            newdir = default_save_dir()
            if os.path.abspath(newdir) != os.path.abspath(cur):
                why = "所在盘容量仅 %s" % human(vol["total"]) if small else "直接位于盘根目录"
                log("接收目录 %s %s，已自动改到 %s" % (cur, why, newdir))
                cfg["saveDir"] = newdir
    cfg.pop("token", None)  # v1.2.0 起不再使用访问令牌，清理历史配置
    save_config(cfg)
    return cfg


def save_config(cfg: dict):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def read_upgrade_token() -> str:
    """读取上次升级成功写入的 token（重启后仍在），用于向主控端证明新版已生效"""
    try:
        return UPGRADE_TOKEN_PATH.read_text(encoding="utf-8").strip()[:80]
    except Exception:
        return ""


def write_upgrade_token(token: str):
    try:
        UPGRADE_TOKEN_PATH.write_text(str(token or "")[:80], encoding="utf-8")
    except Exception:
        pass


_MUTEX_HANDLE = None  # 持有句柄，避免被 GC 释放导致互斥失效


def single_instance() -> bool:
    """命名互斥体，防止重复运行。必须在创建托盘之前调用。"""
    global _MUTEX_HANDLE
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        # Global 需特权，普通用户改到 Local；两种都试，命中已存在即判定重复
        for name in ("Global\\LANPushAgentMutex", "Local\\LANPushAgentMutex"):
            ctypes.set_last_error(0)
            h = kernel32.CreateMutexW(None, False, name)
            err = ctypes.get_last_error()
            if not h:
                continue  # 创建失败（如无 Global 权限），试下一个
            if err == 183:  # ERROR_ALREADY_EXISTS
                return False
            _MUTEX_HANDLE = h
            return True
        return True  # 都建不了就放行，避免误杀
    except Exception:
        return True


def release_single_instance():
    """主动释放单实例互斥体。

    升级交接的关键一步：旧进程必须先交出互斥体再拉起新版，
    否则新版启动时拿不到锁会干净退出（code=0），旧进程 3 秒健康检查
    就会把它误判为「启动失败」而回滚 —— v1.4.4→1.4.5 九台设备集体
    回滚失联的根因。释放后本进程继续运行（不再防重复实例），新版
    立即可获取锁。
    """
    global _MUTEX_HANDLE
    try:
        if _MUTEX_HANDLE:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle(_MUTEX_HANDLE)
    except Exception:
        pass
    _MUTEX_HANDLE = None


def ensure_firewall():
    """尽力为专用网络放行发现端口（非管理员时静默跳过；需要时右键以管理员身份运行本程序一次）"""
    if sys.platform != "win32":
        return
    try:
        subprocess.run(
            ["netsh", "advfirewall", "firewall", "add", "rule",
             "name=LANPush 被控端发现", "dir=in", "action=allow", "profile=private",
             "protocol=UDP", "localport=8099", "enable=yes"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=6,
        )
    except Exception:
        pass


# ---------------------------------------------------------------- HTTP
def post_json(url: str, obj: dict, timeout: float = 15.0) -> dict:
    data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    NET_STATS["up"] += len(data) + len(raw)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return {}


def _local_ips():
    """本机有效 IPv4（排除回环与链路本地，兼容多网卡 / 虚拟网卡）"""
    ips = set()
    for t in ("8.8.8.8", "10.255.255.255"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((t, 9))
            ip = s.getsockname()[0]
            if ip and not ip.startswith(("127.", "169.254.", "0.")):
                ips.add(ip)
        except Exception:
            pass
        finally:
            try:
                s.close()
            except Exception:
                pass
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = item[4][0]
            if ip and not ip.startswith(("127.", "169.254.", "0.")):
                ips.add(ip)
    except Exception:
        pass
    return sorted(ips)


def _local_broadcasts():
    """本机各网卡的广播地址（多网卡时每个网段都试着喊一声）"""
    out = {"255.255.255.255"}
    for ip in _local_ips():
        parts = ip.split(".")
        if len(parts) == 4:
            out.add(".".join(parts[:3]) + ".255")
    return sorted(out)


def _parse_server(info, addr):
    """用数据来源 IP 构造地址 —— 不信任包里自报的 url（多网卡/虚拟网卡会错）"""
    port = int(info.get("port") or 0)
    if not port:
        m = re.search(r":(\d+)(?:/|$)", str(info.get("url") or ""))
        port = int(m.group(1)) if m else 8080
    ip = addr[0] if addr and addr[0] else ""
    if not ip or ip.startswith("0."):
        return None
    return "http://%s:%d" % (ip, port)


def _probe_ping(ip: str, port: int, timeout: float = 0.25):
    """探测单个候选主控的 /api/ping"""
    url = "http://%s:%d/api/ping" % (ip, port)
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "LANPush-Agent"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            info = json.loads(r.read(2048).decode("utf-8"))
        if info.get("service") != "lanpush":
            return None
        return {"server": "http://%s:%d" % (ip, port), "name": info.get("name", ""),
                "port": int(info.get("port") or port), "token": str(info.get("token") or "")}
    except Exception:
        return None


def _scan_subnet(ports, deadline: float):
    """通道 3：并发扫描本网段 /api/ping，绕开 UDP 广播被防火墙/AP 隔离的环境"""
    tasks = []
    seen = set()
    for ip in _local_ips():
        prefix = ".".join(ip.split(".")[:3])
        for host in range(1, 255):
            addr = "%s.%d" % (prefix, host)
            for port in ports:
                key = (addr, port)
                if key not in seen:
                    seen.add(key)
                    tasks.append(key)
    if not tasks:
        return None
    local = set(_local_ips())
    first = [t for t in tasks if t[0] in local]
    rest = [t for t in tasks if t[0] not in local]
    random.shuffle(rest)
    tasks = first + rest
    log("UDP 未发现主控，改用 HTTP 扫描本网段（端口 %s，共 %d 个目标）…" %
        ("/".join(str(p) for p in ports), len(tasks)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        batch = []
        for addr, port in tasks:
            if time.time() > deadline:
                return None
            batch.append(pool.submit(_probe_ping, addr, port))
            if len(batch) < 64:
                continue
            for fut in batch:
                try:
                    r = fut.result()
                except Exception:
                    r = None
                if r:
                    return r
                if time.time() > deadline:
                    return None
            batch = []
        for fut in batch:
            try:
                r = fut.result()
            except Exception:
                r = None
            if r:
                return r
    return None


def discover(timeout: float = 8.0, hint_port: int = 0):
    """
    三通道发现（任一命中即返回）：
    1) 监听主控端在 8099 的 UDP 广播
    2) 主动向各网段 8098 发 hello，主控端单播回复
    3) 并发扫描本机所属子网的 HTTP /api/ping（不依赖 UDP）
    只用「数据来源 IP / 探测目标 IP」构造地址，避免多网卡时自报错误 IP。
    """
    start = time.time()
    udp_end = start + min(timeout, 4.0)
    log("正在局域网内寻找主控端…（本机 IP：%s，广播目标：%s）" %
        (", ".join(_local_ips()) or "无", ", ".join(_local_broadcasts())))

    listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("", DISCOVERY_PORT))
        listener.settimeout(0.4)
    except Exception as e:
        log("监听发现端口 %d 失败（%s），改用主动询问与子网扫描" % (DISCOVERY_PORT, e))
        listener = None

    hello = json.dumps({"service": "lanpush", "hello": 1, "name": socket.gethostname()}).encode("utf-8")
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sender.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    except Exception:
        pass

    last_hello = 0.0
    found = None
    while time.time() < udp_end and not found:
        if time.time() - last_hello >= 1.5:
            for b in _local_broadcasts():
                try:
                    sender.sendto(hello, (b, DISCOVERY_REPLY_PORT))
                except Exception:
                    pass
            last_hello = time.time()

        if listener is None:
            time.sleep(0.3)
            continue
        try:
            data, addr = listener.recvfrom(4096)
        except socket.timeout:
            continue
        except Exception:
            break
        try:
            info = json.loads(data.decode("utf-8"))
        except Exception:
            continue
        if info.get("service") != "lanpush":
            continue
        if not hint_port:
            try:
                hint_port = int(info.get("port") or 0)
            except Exception:
                pass
        server = _parse_server(info, addr)
        if server:
            found = server
            log("找到主控端：%s（%s）" % (found, info.get("name", "")))
            break

    try:
        sender.close()
    except Exception:
        pass
    if listener is not None:
        listener.close()
    if found:
        return found

    ports = [hint_port, 8080] if hint_port and hint_port != 8080 else [8080]
    r = _scan_subnet(ports, time.time() + max(2.5, timeout - (time.time() - start)))
    if r:
        log("通过 HTTP 扫描找到主控端：%s（%s）" % (r["server"], r["name"]))
        return r["server"]
    log("没有找到主控端（UDP 广播 + 主动询问 + 子网扫描均已尝试）")
    log("排查建议：确认主控端已启动且两端在同一网段；右键以管理员身份运行本程序一次以放行防火墙，或在托盘「设置主控地址」直接填写主控地址。")
    return None


# ---------------------------------------------------------------- 进度回报
class Reporter:
    def __init__(self, base, aid, tid, files, on_cancel=None):
        self.base = base.rstrip("/")
        self.aid = aid
        self.tid = tid
        self.files = files  # name -> {done,size,st}
        self.last = 0.0
        self.status = "running"
        self.msg = ""
        self.cancelled = False
        self.on_cancel = on_cancel

    def touch(self, name, done=None, size=None, st=None):
        f = self.files.setdefault(name, {"done": 0, "size": 0, "st": "pending"})
        if done is not None:
            f["done"] = int(done)
        if size is not None:
            f["size"] = int(size)
        if st:
            f["st"] = st

    def flush(self, force=False, status=None, msg=None):
        now = time.time()
        if status:
            self.status = status
            force = True
        if msg is not None:
            self.msg = msg
        if not force and now - self.last < 1.0:
            return
        self.last = now
        payload = {
            "tid": self.tid,
            "aid": self.aid,
            "status": self.status,
            "msg": self.msg,
            "files": [dict(name=k, **v) for k, v in self.files.items()],
        }
        try:
            r = post_json(self.base + "/api/progress", payload, timeout=10)
            if isinstance(r, dict) and r.get("cancel") and not self.cancelled:
                self.cancelled = True
                log("主控端已取消任务 %s，立即停止下载" % self.tid)
                if self.on_cancel:
                    self.on_cancel()
            return r
        except Exception:
            return None


# ---------------------------------------------------------------- 下载
def unique_path(p: Path) -> Path:
    """同名时自动加序号：file (1).txt、file (2).txt……"""
    stem, suf, i = p.stem, p.suffix, 1
    while True:
        cand = p.with_name("%s (%d)%s" % (stem, i, suf))
        if not cand.exists():
            return cand
        i += 1


def safe_final_path(dest: Path, rel: str) -> Path:
    """校验相对路径不越出接收目录（防 ../、绝对路径、盘符、NUL）"""
    norm = str(rel or "").replace("\\", "/")
    if not norm or "\x00" in norm or norm.startswith("/") or re.match(r"^[A-Za-z]:", norm):
        raise IOError("非法文件路径：%s" % rel)
    parts = [p for p in norm.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise IOError("文件路径越界：%s" % rel)
    root = dest.resolve()
    final = root.joinpath(*parts).resolve()
    try:
        final.relative_to(root)
    except Exception:
        raise IOError("文件路径越界：%s" % rel)
    return final


def tmp_name(rel: str) -> str:
    """把 相对路径 压成一个安全的临时文件名（避免深目录/超长路径）"""
    flat = rel.replace("\\", "/").replace("/", "@@")
    if len(flat) > 90:
        h = hashlib.md5(rel.encode("utf-8")).hexdigest()[:16]
        flat = h + os.path.splitext(rel)[1][:12]
    return flat


def fetch_file(base, task, f, dest: Path, rep: Reporter, cancel_flag):
    rel = str(f.get("rel") or f.get("name") or "")
    size, mt = int(f["size"]), f.get("mt")
    final = safe_final_path(dest, rel)
    try:
        final.parent.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        raise IOError("无法创建子目录：%s" % e)
    tmpdir = dest / ".lanpush_tmp"
    tmpdir.mkdir(parents=True, exist_ok=True)
    base_name = tmp_name(rel)
    part = tmpdir / (base_name + ".part")
    meta = tmpdir / (base_name + ".meta")

    # 换过文件就重头来
    if part.exists():
        try:
            old = json.loads(meta.read_text(encoding="utf-8"))
            if str(old.get("mt")) != str(mt) or int(old.get("size", -1)) != size:
                part.unlink()
                meta.unlink(missing_ok=True)
        except Exception:
            pass
    if not part.exists():
        try:
            meta.write_text(json.dumps({"rel": rel, "mt": mt, "size": size}), encoding="utf-8")
        except Exception:
            pass

    start = part.stat().st_size if part.exists() else 0
    if start > size:
        start = 0
        try:
            part.unlink()
        except Exception:
            pass
    rep.touch(rel, done=start, size=size, st="running")
    rep.flush(force=True)

    url = "%s/api/download?task=%s&i=%d" % (base.rstrip("/"), urllib.parse.quote(task["id"]), f["i"])
    attempt = 0
    while True:
        if cancel_flag():
            raise InterruptedError("任务已取消")
        try:
            headers = {"Range": "bytes=%d-" % start} if start > 0 else {}
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=60) as resp:
                mode = "ab"
                if start > 0 and resp.status == 200:
                    start, mode = 0, "wb"   # 服务端不支持续传
                with open(part, mode) as fh:
                    while True:
                        if cancel_flag():
                            raise InterruptedError("任务已取消")
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        start += len(chunk)
                        NET_STATS["down"] += len(chunk)
                        rep.touch(rel, done=start, size=size)
                        rep.flush()
            break
        except InterruptedError:
            raise
        except Exception as e:
            attempt += 1
            if attempt >= MAX_RETRY:
                raise IOError("下载失败（重试 %d 次）：%s" % (attempt, e))
            log("  %s 中断，%d 秒后从 %s 处续传…" % (rel, min(2 * attempt, 10), human(start)))
            time.sleep(min(2 * attempt, 10))
            start = part.stat().st_size if part.exists() else 0
            rep.touch(rel, done=start, size=size)
            rep.flush(force=True)

    got = part.stat().st_size if part.exists() else 0
    if got != size:
        raise IOError("文件大小不一致（%s / %s）" % (human(got), human(size)))
    return part


def human(n) -> str:
    try:
        n = float(n)
    except Exception:
        return "-"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "-"


def place_file(part: Path, final: Path, overwrite: bool, skip_existing: bool) -> str:
    if final.exists() and skip_existing:
        try:
            part.unlink()
        except Exception:
            pass
        return "skipped"
    if final.exists() and not overwrite:
        final = unique_path(final)
    try:
        if final.exists():
            final.unlink()
    except Exception:
        pass
    os.replace(part, final)
    return "saved"


def handle_power(action: str) -> None:
    """处理主控端下发的远程电源指令。

    - shutdown：立即关机（Windows 走 shutdown /s /t 0）
    - restart：重启
    指令由主控端在心跳应答里下发，同一条指令只执行一次。
    """
    act = str(action or "").strip().lower()
    if act not in ("shutdown", "restart"):
        return
    if sys.platform != "win32":
        log("远程电源指令 %s 仅支持 Windows" % act)
        return
    cmd = ["shutdown", "/s", "/t", "0"] if act == "shutdown" else ["shutdown", "/r", "/t", "0"]
    log("执行远程%s：%s" % ("关机" if act == "shutdown" else "重启", " ".join(cmd)))
    try:
        subprocess.Popen(cmd, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        log("远程%s失败：%s" % (act, e))


def run_task(base, aid, task, cfg) -> None:
    tid = task["id"]
    dest = Path(task.get("dir") or CFG_LIVE.get("saveDir") or cfg["saveDir"])
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        log("无法创建目录 %s：%s" % (dest, e))
        r = Reporter(base, aid, tid, {})
        r.flush(force=True, status="error", msg="无法创建目录：%s" % str(e)[:80])
        return

    files = task.get("files", [])
    cancelled = {"v": False}

    # 落盘前预检：接收目录所在盘剩余空间必须容得下本次全部文件。
    # 少了这一步，D 盘只剩几百 KB 时会传到一半失败，用户只看到「传输失败」。
    need = sum(int(f.get("size") or 0) for f in files)
    if need > 0:
        vol = volume_info(str(dest))
        if vol["ok"] and vol["free"] < need:
            msg = "接收目录空间不足：需要 %s，%s 仅剩 %s" % (
                human(need), vol["drive"] or "目标盘", human(vol["free"]))
            log(msg)
            r = Reporter(base, aid, tid, {})
            r.flush(force=True, status="error", msg=msg)
            return
    rep = Reporter(
        base, aid, tid,
        {str(f.get("rel") or f.get("name")): {"done": 0, "size": f["size"], "st": "pending"} for f in files},
        on_cancel=lambda: cancelled.__setitem__("v", True),
    )
    log("收到任务 %s：%d 个文件 → %s" % (tid, len(files), dest))
    r = rep.flush(force=True, status="running")
    if r and r.get("cancel"):
        log("任务 %s 在开始前已被主控端取消" % tid)
        return
    # 错开 0~1.5 秒，避免 20 台同时猛冲主控端磁盘
    time.sleep(random.uniform(0, 1.5))
    if cancelled["v"] or rep.cancelled:
        log("任务 %s 已取消，跳过下载" % tid)
        return

    cancel_flag = lambda: cancelled["v"] or rep.cancelled
    for f in files:
        if cancel_flag():
            break
        rel = str(f.get("rel") or f.get("name"))
        try:
            part = fetch_file(base, task, f, dest, rep, cancel_flag)
            final = safe_final_path(dest, rel)
            res = place_file(part, final, bool(task.get("overwrite")), bool(task.get("skip_existing")))
            try:
                (dest / ".lanpush_tmp" / (tmp_name(rel) + ".meta")).unlink(missing_ok=True)
            except Exception:
                pass
            rep.touch(rel, done=f["size"], size=f["size"], st="done" if res == "saved" else "skipped")
            rep.flush(force=True)
            log("  %s %s（%s）" % ("跳过" if res == "skipped" else "完成", rel, human(f["size"])))
        except InterruptedError:
            cancelled["v"] = True
            rep.touch(rel, st="error")
            rep.flush(force=True, status="error", msg="已被主控端取消")
            log("任务 %s 已被取消" % tid)
            return
        except Exception as e:
            rep.touch(rel, st="error")
            rep.flush(force=True, status="error", msg=str(e)[:200])
            log("  %s 失败：%s" % (rel, e))
            return

    # 清掉空临时目录与残留元数据
    try:
        tmp = dest / ".lanpush_tmp"
        if tmp.is_dir():
            for m in tmp.glob("*.meta"):
                if not m.with_name(m.name[:-5] + ".part").exists():
                    try:
                        m.unlink()
                    except Exception:
                        pass
            if not any(tmp.iterdir()):
                tmp.rmdir()
    except Exception:
        pass
    rep.flush(force=True, status="done")
    log("任务 %s 全部完成" % tid)


# ---------------------------------------------------------------- 远程升级（F19）
def report_update_status(base, aid, uid, status, pct=0, msg="", ver=""):
    try:
        post_json(base.rstrip("/") + "/api/upgrade/status", {
            "aid": aid, "id": uid, "status": status,
            "pct": pct, "msg": msg, "ver": ver,
        }, timeout=8)
    except Exception as e:
        log("上报升级状态失败：%s" % e)


def download_release(base, u):
    """断点续传下载新版 exe，并校验大小与 SHA-256"""
    total = int(u.get("size") or 0)
    expected = str(u.get("sha256") or "").lower()
    folder = DATA / ".update"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / "LANPush-Agent-new.exe"
    start = target.stat().st_size if target.exists() else 0
    if total and start > total:
        start = 0
        try:
            target.unlink()
        except Exception:
            pass
    url = str(u.get("url") or "").strip()
    # 注意：这里必须是 and 而不是 or。
    # 写成 or 时，http:// 开头的 URL 会因「不是 https://」而被误判为相对路径，
    # 拼成 http://host:8080/http://host:8080/api/download... 导致 404。
    if not (url.startswith("http://") or url.startswith("https://")):
        if not url.startswith("/"):
            url = "/" + url
        url = base.rstrip("/") + url
    url = url
    log("开始下载新版被控端：v%s（%s）" % (u.get("version", "?"), human(total)))
    attempt = 0
    while True:
        # 本地文件已完整（上次下载成功但后续步骤失败），无需再请求，
        # 否则 Range 请求会得到 416 Range Not Satisfiable 而被误判为下载失败。
        if total and target.exists() and target.stat().st_size == total:
            log("  本地已存在完整升级包（%s），跳过下载" % human(total))
            break
        try:
            headers = {"Range": "bytes=%d-" % start} if start > 0 else {}
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=90) as resp:
                mode = "ab"
                if start > 0 and resp.status == 200:
                    start, mode = 0, "wb"
                with open(target, mode) as fh:
                    while True:
                        chunk = resp.read(CHUNK)
                        if not chunk:
                            break
                        fh.write(chunk)
                        start += len(chunk)
                        NET_STATS["down"] += len(chunk)
                        if total:
                            with UPDATE_LOCK:
                                if UPDATE_STATE.get("id") == u.get("id"):
                                    UPDATE_STATE["pct"] = min(95, int(start / total * 100))
            break
        except urllib.error.HTTPError as e:
            # 416：请求区间超出文件大小，说明本地文件其实已经完整
            if e.code == 416 and target.exists() and (not total or target.stat().st_size >= total):
                log("  服务器返回 416，本地升级包已完整，视为下载完成")
                break
            attempt += 1
            if attempt >= MAX_RETRY:
                raise IOError("升级包下载失败（重试 %d 次）：%s；请求地址 %s" % (attempt, e, url))
            log("  升级包下载中断，%d 秒后续传…（%s）" % (min(2 * attempt, 10), url))
            time.sleep(min(2 * attempt, 10))
            start = target.stat().st_size if target.exists() else 0
        except Exception as e:
            attempt += 1
            if attempt >= MAX_RETRY:
                raise IOError("升级包下载失败（重试 %d 次）：%s；请求地址 %s" % (attempt, e, url))
            log("  升级包下载中断，%d 秒后续传…（%s）" % (min(2 * attempt, 10), url))
            time.sleep(min(2 * attempt, 10))
            start = target.stat().st_size if target.exists() else 0
    got = target.stat().st_size if target.exists() else 0
    if total and got != total:
        raise IOError("升级包大小不一致（%s / %s）" % (human(got), human(total)))
    if expected:
        sha = hashlib.sha256()
        with open(target, "rb") as fh:
            while True:
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                sha.update(chunk)
        if sha.hexdigest().lower() != expected:
            try:
                target.unlink()
            except Exception:
                pass
            raise IOError("升级包 SHA-256 校验失败")
    log("升级包校验通过（%s）" % human(got))
    return target


def write_replace_helper(base, aid, uid, ver, exe_path: Path, backup_dir: Path) -> Path:
    """生成升级看门狗（纯 ASCII，无黑框）。

    v1.4.5 起新版 exe 改由旧 Python 进程直接启动（干净环境 + 健康检查），
    不再经过 PowerShell。本脚本只做两件事：
      1) 等新版本心跳校验（最多 90 秒）：
         成功 → 删除 .update/prev.exe 备份并清理同目录历史残留；
         失败 → 终止新进程、把 prev.exe 放回原路径重启旧版（自动回滚）。
    """
    folder = backup_dir
    folder.mkdir(parents=True, exist_ok=True)
    helper = folder / "watchdog.ps1"
    script = r'''param([int]$OldPid,[string]$Exe,[string]$BackupDir,[string]$Base,[string]$Aid,[string]$Uid,[string]$TargetVer,[string]$Token)
$ErrorActionPreference = 'Stop'
$Base = $Base.TrimEnd('/')
# PyInstaller onefile vars must never leak into any exe we start (see agent docs)
try { Remove-Item Env:_MEIPASS2 -ErrorAction SilentlyContinue } catch {}
try { Get-ChildItem Env: -ErrorAction SilentlyContinue | Where-Object { $_.Name -like '_PYI*' -or $_.Name -like '_MEI*' } | Remove-Item -ErrorAction SilentlyContinue } catch {}
function Report($status, $msg, $ver) {
  try {
    $body = @{ aid=$Aid; id=$Uid; status=$status; msg=$msg; ver=$ver } | ConvertTo-Json -Compress
    Invoke-RestMethod -Uri ($Base + '/api/upgrade/status') -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 5 | Out-Null
  } catch {}
}
$Prev = Join-Path $BackupDir 'prev.exe'
function StopAtPath($p) {
  try {
    Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $p } | Stop-Process -Force -ErrorAction SilentlyContinue
  } catch {}
}
function MoveWithRetry($from, $to) {
  for ($i=0; $i -lt 60; $i++) {
    try {
      if (Test-Path -LiteralPath $to) { Remove-Item -LiteralPath $to -Force -ErrorAction SilentlyContinue }
      Move-Item -LiteralPath $from -Destination $to -Force -ErrorAction Stop
      return $true
    } catch { Start-Sleep -Milliseconds 500 }
  }
  return $false
}
# 1) let the old process exit (max 30s; it exits right after starting the new one)
for ($i=0; $i -lt 60; $i++) {
  if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) { break }
  Start-Sleep -Milliseconds 500
}
# 2) wait for the new version heartbeat (max 90s)
$ok = $false
for ($i=0; $i -lt 90; $i++) {
  Start-Sleep -Seconds 1
  try {
    $v = [uri]::EscapeDataString($Aid)
    $t = [uri]::EscapeDataString($TargetVer)
    $k = [uri]::EscapeDataString($Token)
    $r = Invoke-RestMethod -Uri ($Base + '/api/upgrade/verify?aid=' + $v + '&ver=' + $t + '&token=' + $k) -Method Get -TimeoutSec 3
    if ($r.ok) { $ok = $true; break }
  } catch {}
}
if ($ok) {
  try { Remove-Item -LiteralPath $Prev -Force -ErrorAction SilentlyContinue } catch {}
  try {
    $dir = Split-Path -Parent $Exe
    Get-ChildItem -LiteralPath $dir -Filter 'LANPush-Agent-*.exe*' -File -ErrorAction SilentlyContinue | ForEach-Object {
      try { Remove-Item -LiteralPath $_.FullName -Force -ErrorAction SilentlyContinue } catch {}
    }
  } catch {}
  Report 'done' '' $TargetVer
} else {
  # rollback: kill the (silent) new exe first, then restore prev and start the old version
  StopAtPath $Exe
  Start-Sleep -Milliseconds 600
  if (Test-Path -LiteralPath $Prev) {
    if (MoveWithRetry $Prev $Exe) {
      try { Start-Process -FilePath $Exe -ArgumentList @('--server', $Base) -ErrorAction Stop } catch {}
    }
  } elseif (Test-Path -LiteralPath $Exe) {
    try { Start-Process -FilePath $Exe -ArgumentList @('--server', $Base) -ErrorAction Stop } catch {}
  }
  Report 'rolled_back' 'no new-version heartbeat within 90s' ''
}
'''
    # 脚本必须是纯 ASCII：PowerShell 5.1 读 UTF-8 无 BOM 脚本会乱码。
    try:
        script.encode("ascii")
    except UnicodeEncodeError:
        script = script.encode("ascii", "ignore").decode("ascii")
    helper.write_text(script, encoding="ascii")
    return helper


def _clean_build_env() -> dict:
    """去掉 PyInstaller onefile 注入的环境变量（_MEIPASS2 / _PYI*）。

    带着它们去启动另一个 PyInstaller exe，会让新进程误判自己是引导子进程、
    直接使用旧进程的临时解压目录（已删除）而瞬间退出 —— v1.4.4 静默更新
    大面积回滚的根因。凡是「被控端再去拉起 exe」的地方都必须用干净环境。
    """
    env = dict(os.environ)
    for k in [x for x in env if x == "_MEIPASS2" or x.startswith("_PYI") or x.startswith("_MEI")]:
        env.pop(k, None)
    return env


def apply_update(base, aid, u):
    uid = str(u.get("id") or "")
    ver = str(u.get("version") or "")
    try:
        if ver == VERSION:
            UPDATE_DONE_IDS.add(uid)
            with UPDATE_LOCK:
                UPDATE_STATE.clear()
            report_update_status(base, aid, uid, "done", 100, "", ver)
            return
        new = download_release(base, u)
        if not getattr(sys, "frozen", False):
            msg = "源码模式不支持 exe 自替换，请改用打包后的 LANPush-Agent.exe"
            log("升级跳过：" + msg)
            UPDATE_DONE_IDS.add(uid)
            with UPDATE_LOCK:
                UPDATE_STATE.clear()
            report_update_status(base, aid, uid, "failed", 100, msg)
            return
        exe = Path(sys.executable).resolve()
        # 固定落地名：设备上的被控端永远叫 LANPush-Agent.exe，升级不换路径。
        target_exe = exe.with_name(AGENT_EXE_NAME)
        upd = DATA / ".update"
        upd.mkdir(parents=True, exist_ok=True)
        prev = upd / "prev.exe"
        with UPDATE_LOCK:
            UPDATE_STATE["status"] = "restarting"
            UPDATE_STATE["pct"] = 100
            UPDATE_STATE["msg"] = "替换文件并重启"
        # 预先落盘 token：重启后的新进程会读出来上报，
        # 主控端据此确认「确实换成了新 exe」，而不是靠版本号字符串比对。
        write_upgrade_token(str(u.get("token") or uid))
        flags = 0x00000200 | 0x08000000  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        env = _clean_build_env()
        env["LANPUSH_HEAL_WAIT"] = "1"  # 新进程暂时拿不到互斥体（本进程还没退）会重试 10 秒
        # 1) 旧 exe 挪到 data/.update/prev.exe（正在运行的 exe 允许同卷改名）
        for _ in range(20):
            try:
                if prev.exists():
                    prev.unlink()
                os.replace(str(exe), str(prev))
                break
            except OSError:
                time.sleep(0.5)
        else:
            raise OSError("旧版 exe 被占用（多为杀毒软件锁定），本次放弃升级")
        # 2) 新版落到固定路径
        try:
            os.replace(str(new), str(target_exe))
        except OSError:
            shutil.copy2(str(new), str(target_exe))
            try:
                new.unlink()
            except Exception:
                pass
        # 3) 先交出单实例互斥体，再以干净环境启动新版（不经过 PowerShell，
        #    规避 v1.4.4 实测的「助手链路启动即死」问题）。
        #    不先释放的话，新版拿不到锁会在引导阶段干净退出（code=0），
        #    下面的健康检查必然误判 → 回滚风暴。
        release_single_instance()
        log("准备以 v%s 重启（%s）" % (ver, target_exe.name))
        proc = subprocess.Popen(
            [str(target_exe), "--server", base],
            creationflags=flags, close_fds=True, env=env,
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # 4) 3 秒健康检查（此时互斥体已交出，新版退必是真失败）：
        #    新版没起来就立即原地回滚，绝不让设备没有被控端
        time.sleep(3)
        if proc.poll() is not None:
            log("新版进程 3 秒内退出（疑似被杀毒拦截），自动回滚旧版")
            try:
                target_exe.unlink()
            except Exception:
                pass
            try:
                os.replace(str(prev), str(target_exe))
            except OSError:
                shutil.copy2(str(prev), str(target_exe))
            # 本进程（旧版）仍在运行，只是把 exe 文件恢复回固定路径即可；
            # 重新拿回互斥体，继续防重复实例。不能再 Popen 一份旧版，
            # 否则会产生双实例。
            if not single_instance():
                time.sleep(0.5)
                single_instance()
            with UPDATE_LOCK:
                UPDATE_STATE.clear()
            report_update_status(base, aid, uid, "failed", 100, "新版启动即退出，已回滚旧版")
            UPDATE_DONE_IDS.add(uid)
            return  # 本进程（旧版）继续运行
        # 5) 拉起看门狗：等新版本心跳校验，成功清备份，失败回滚
        helper = write_replace_helper(base, aid, uid, ver, target_exe, upd)
        try:
            subprocess.Popen(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(helper),
                 str(os.getpid()), str(target_exe), str(upd),
                 base, aid, uid, ver, str(u.get("token") or uid)],
                creationflags=flags, close_fds=True,
                env=_clean_build_env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception as e:
            log("拉起升级看门狗失败：%s（升级继续；如需还原请用 data/.update/prev.exe）" % e)
        time.sleep(0.3)
        os._exit(0)
    except Exception as e:
        msg = str(e)[:200]
        log("升级失败：%s" % msg)
        UPDATE_DONE_IDS.add(uid)
        with UPDATE_LOCK:
            UPDATE_STATE.clear()
        report_update_status(base, aid, uid, "failed", 100, msg)


# ---------------------------------------------------------------- 主循环
def main():
    global FORCE_DISCOVER, MANUAL_SERVER
    cfg = load_config()
    args = sys.argv[1:]
    for i, a in enumerate(args):
        if a == "--server" and i + 1 < len(args):
            cfg["server"] = args[i + 1]
        elif a == "--dir" and i + 1 < len(args):
            cfg["saveDir"] = args[i + 1]
    if cfg.get("server"):
        u = urllib.parse.urlparse(cfg["server"])
        if u.query:
            cfg["server"] = "%s://%s" % (u.scheme or "http", u.netloc)
    save_config(cfg)

    aid = cfg["id"]
    STATUS["device"] = cfg["name"]
    STATUS["mac"] = local_mac()
    STATUS["ips"] = local_ips()
    STATUS["netmask"] = local_netmask(STATUS["ips"][0] if STATUS["ips"] else "")
    CFG_LIVE.update({"saveDir": cfg["saveDir"], "server": cfg.get("server") or "",
                     "name": cfg["name"], "id": aid})
    log("%s %s 启动，机器名 %s" % (APP_NAME, VERSION, cfg["name"]))
    log("接收目录：%s" % cfg["saveDir"])
    if STATUS["mac"]:
        log("本机 MAC：%s　IP：%s" % (STATUS["mac"], "、".join(STATUS["ips"]) or "-"))
    repair_autostart_path()
    cleanup_legacy_agent_files()

    base = cfg.get("server") or ""
    fail_streak = 0

    while STATUS["running"]:
        if MANUAL_SERVER:
            base = MANUAL_SERVER
            MANUAL_SERVER = ""
            fail_streak = 0
            FORCE_DISCOVER = False
            cfg["server"] = base
            save_config(cfg)
            log("使用手动设置的主控地址：%s" % base)
        elif FORCE_DISCOVER:
            FORCE_DISCOVER = False
            base = ""
            fail_streak = 3
        if not base or fail_streak >= 2:
            found = discover(8)
            if found:
                base = found
                cfg["server"] = base
                save_config(cfg)
                fail_streak = 0
            elif not base:
                log("仍未找到主控端，10 秒后重试。也可以确认主控端是否已启动。")
                for _ in range(10):
                    if not STATUS["running"]:
                        return
                    time.sleep(1)
                continue

        try:
            # 每次心跳都校准一次机器名：运行中改名也能立刻反映到主控端
            osname = current_hostname()
            if osname and not cfg.get("nameLocked") and cfg.get("name") != osname:
                cfg["name"] = osname
                STATUS["device"] = osname
                save_config(cfg)
            # 接收目录以内存中的实时配置为准（托盘改目录后下一次心跳立即生效）
            save_dir = CFG_LIVE.get("saveDir") or cfg["saveDir"]
            vol = volume_info(save_dir)
            with UPDATE_LOCK:
                upg = dict(UPDATE_STATE) if UPDATE_STATE else None
            # 上一拍主控端要求复核 MAC：这一拍重读权威值（只读一次，不每拍跑 ipconfig）
            mac_real = ""
            if MAC_RECHECK.get("pending"):
                MAC_RECHECK["pending"] = False
                mac_real = local_mac(force=True)
                if mac_real:
                    STATUS["mac"] = mac_real
            resp = post_json(
                base.rstrip("/") + "/api/sync",
                {"id": aid, "name": cfg["name"], "saveDir": save_dir,
                 "free": vol["free"], "diskTotal": vol["total"], "diskUsed": vol["used"],
                 "diskOk": vol["ok"], "diskDrive": vol["drive"],
                 "mac": STATUS.get("mac", ""), "ips": STATUS.get("ips", []),
                 "netmask": STATUS.get("netmask", ""),
                 "macReal": mac_real,
                 "ver": VERSION, "upg": upg, "cap": "upg", "upgToken": read_upgrade_token(),
                 "autoStart": autostart_enabled(), "mem": round(process_memory_mb(), 1)},
                timeout=15,
            )
            if resp.get("macCheck"):
                MAC_RECHECK["pending"] = True
            server_url = resp.get("server") or base
            if server_url and server_url != base:
                base = server_url
                cfg["server"] = base
                save_config(cfg)
            fail_streak = 0
            STATUS["base"] = base
            STATUS["last_ok"] = time.time()
            tasks = resp.get("tasks") or []
            power = str(resp.get("power") or "")
            if power and power != STATUS.get("powerAck", ""):
                STATUS["powerAck"] = power
                log("收到远程指令：%s" % power)
                handle_power(power)
            upd = resp.get("update")
            if isinstance(upd, dict) and upd.get("id") and upd["id"] not in UPDATE_DONE_IDS:
                with UPDATE_LOCK:
                    needs_start = UPDATE_STATE.get("id") != upd["id"]
                    if needs_start:
                        UPDATE_STATE.clear()
                        UPDATE_STATE.update({
                            "id": upd["id"], "status": "downloading", "pct": 0,
                            "msg": "", "ver": upd.get("version", ""),
                        })
                if needs_start:
                    log("收到远程升级指令：v%s" % upd.get("version", "?"))
                    if BUSY["tasks"] > 0:
                        # 正在传输中：先记下来，等任务跑完再升级，
                        # 否则替换重启会打断传输，导致文件传到一半。
                        PENDING_UPDATE.update({"id": upd.get("id", ""),
                                               "version": upd.get("version", ""),
                                               "url": upd.get("url", ""),
                                               "size": upd.get("size", 0),
                                               "sha256": upd.get("sha256", ""),
                                               "token": upd.get("token", "")})
                        log("当前正在传输文件，升级已推迟到传输结束后执行")
                    else:
                        threading.Thread(target=apply_update, args=(server_url or base, aid, upd), daemon=True).start()
        except Exception as e:
            fail_streak += 1
            log("连接主控端失败（第 %d 次）：%s" % (fail_streak, e))
            if fail_streak >= 2:
                log("尝试重新发现主控端…")
            for _ in range(min(2 * fail_streak, 8)):
                if not STATUS["running"]:
                    return
                time.sleep(1)
            continue

        if not tasks:
            # 空闲时也检查推迟的升级（任务可能已完成或被取消）
            if PENDING_UPDATE and BUSY["tasks"] == 0:
                pend = dict(PENDING_UPDATE)
                PENDING_UPDATE.clear()
                log("传输已结束，开始执行推迟的升级：v%s" % pend.get("version", "?"))
                threading.Thread(target=apply_update, args=(base, aid, pend), daemon=True).start()
                return
            for _ in range(int(IDLE_INTERVAL)):
                if not STATUS["running"]:
                    return
                time.sleep(1)
            continue

        base = server_url or base
        for t in tasks:
            if not STATUS["running"]:
                return
            BUSY["tasks"] += 1
            try:
                run_task(base, aid, t, cfg)
            except Exception as e:
                log("任务异常：%s" % e)
            finally:
                BUSY["tasks"] = max(0, BUSY["tasks"] - 1)
        # 传输全部结束，执行之前推迟的升级
        if PENDING_UPDATE and BUSY["tasks"] == 0:
            pend = dict(PENDING_UPDATE)
            PENDING_UPDATE.clear()
            log("传输已结束，开始执行推迟的升级：v%s" % pend.get("version", "?"))
            threading.Thread(target=apply_update, args=(base, aid, pend), daemon=True).start()
            return
        time.sleep(0.5)


def _status_line():
    if STATUS["last_ok"] and time.time() - STATUS["last_ok"] < 20:
        return "已连接主控：%s" % STATUS["base"]
    return "未连接主控，正在寻找…"


def input_box(prompt: str, title: str = "LANPush", default: str = "") -> str:
    """Windows 原生输入弹窗（PowerShell + VisualBasic，无需额外依赖）"""
    if sys.platform != "win32":
        return ""
    ps = ("Add-Type -AssemblyName Microsoft.VisualBasic; "
          "[Microsoft.VisualBasic.Interaction]::InputBox("
          "$env:LP_PROMPT, $env:LP_TITLE, $env:LP_DEFAULT)")
    env = dict(os.environ, LP_PROMPT=str(prompt), LP_TITLE=str(title), LP_DEFAULT=str(default))
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Sta", "-Command", ps],
            env=env, capture_output=True, timeout=120,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return r.stdout.decode("utf-8", "replace").strip()
    except Exception:
        return ""


def _tray_main():
    global FORCE_DISCOVER, MANUAL_SERVER

    def show_log():
        try:
            os.startfile(str(LOG_PATH))
        except Exception:
            try:
                subprocess.Popen(["notepad", str(LOG_PATH)])
            except Exception:
                pass

    def rediscover():
        global FORCE_DISCOVER
        try:
            cfg = load_config()
            cfg["server"] = ""
            save_config(cfg)
        except Exception:
            pass
        FORCE_DISCOVER = True
        log("手动触发重新发现主控端")

    def set_server():
        global MANUAL_SERVER
        try:
            cur = load_config().get("server") or ""
        except Exception:
            cur = ""
        val = input_box("请输入主控端地址，例如 http://192.168.1.6:8080", "设置主控地址", cur)
        if not val:
            return
        val = val.strip().rstrip("/")
        if val and not val.lower().startswith(("http://", "https://")):
            val = "http://" + val
        u = urllib.parse.urlparse(val)
        hostpart = u.netloc or u.path.strip("/")
        if not hostpart:
            return
        if ":" not in hostpart:
            hostpart += ":8080"
        val = "%s://%s" % (u.scheme or "http", hostpart)
        MANUAL_SERVER = val
        log("已手动设置主控地址：%s" % val)

    def do_exit():
        STATUS["running"] = False
        log("用户从托盘退出")
        # stop_tray 会同步删除托盘图标（否则图标会残留到鼠标划过通知区才消失），
        # 再给消息循环一点时间走完 WM_CLOSE → WM_DESTROY 清理。
        stop_tray()
        time.sleep(0.35)
        # 不能等主循环优雅退出（可能在长 sleep），直接结束
        os._exit(0)

    def toggle_autostart():
        """托盘菜单：开机自启开关"""
        if autostart_enabled():
            set_autostart(False)
            msgbox("已取消开机自启。\n可随时在托盘菜单里重新开启。", APP_NAME)
        else:
            if set_autostart(True):
                msgbox("已设置为开机自动启动。", APP_NAME)
            else:
                msgbox("设置开机自启失败，请检查系统权限。", APP_NAME)

    def set_save_dir():
        """托盘菜单：设置接收目录（写配置后立即生效）"""
        try:
            cur = load_config().get("saveDir") or ""
        except Exception:
            cur = ""
        val = input_box(
            "请输入接收目录的完整路径，例如 C:\\Users\\Administrator\\Desktop\\被控\\接收",
            "设置接收目录", cur)
        if not val:
            return
        val = val.strip().strip('"')
        if not val:
            return
        try:
            p = Path(val)
            p.mkdir(parents=True, exist_ok=True)
            t = p / ".write_test"
            with open(t, "wb") as f:
                f.write(b"1")
            t.unlink(missing_ok=True)
        except Exception as e:
            msgbox("无法使用该目录：%s" % str(e)[:120], APP_NAME)
            return
        cfg = load_config()
        cfg["saveDir"] = str(p)
        save_config(cfg)
        # 同步更新内存中的配置，让下一次心跳立即上报新目录（不必重启被控端）
        global CFG_LIVE
        CFG_LIVE["saveDir"] = str(p)
        vol = volume_info(str(p))
        space = ("%s / 共 %s" % (human(vol["free"]), human(vol["total"]))) if vol["ok"] else "无法获取"
        log("接收目录已改为：%s（可用 %s）" % (p, space))
        msgbox("接收目录已改为：\n%s\n\n可用空间：%s" % (p, space), APP_NAME)

    def show_status():
        mem = process_memory_mb()
        cpu = process_cpu_percent()
        net = (NET_STATS["down"] + NET_STATS["up"]) / 1048576.0
        cfg = load_config()
        sd = CFG_LIVE.get("saveDir") or cfg.get("saveDir") or ""
        vol = volume_info(sd)
        if vol["ok"]:
            space = "%s 可用 / 共 %s（%s）" % (
                human(vol["free"]), human(vol["total"]), vol["drive"] or "-")
        else:
            space = "无法获取"
        msgbox(
            "%s\n\n%s\n版本：%s\n内存：%.0f MB\nCPU：%.1f%%\n累计流量：%.2f MB\n开机自启：%s\n"
            "接收目录：%s\n可用空间：%s\nMAC：%s\nIP：%s"
            % (APP_NAME, _status_line(), VERSION, mem, cpu, net,
               "已开启" if autostart_enabled() else "未开启",
               sd or "-", space, STATUS.get("mac") or "-",
               "、".join(STATUS.get("ips") or []) or "-"),
            APP_NAME,
        )

    def autostart_label():
        """托盘菜单文字随开机自启状态实时变化"""
        return "关闭开机自启" if autostart_enabled() else "开启开机自启"

    items = [
        (1001, "查看状态", show_status),
        (1002, "重新寻找主控端", rediscover),
        (1006, "设置主控地址", set_server),
        (1008, "设置接收目录", set_save_dir),
        (1003, "查看运行日志", show_log),
        (1007, autostart_label, toggle_autostart),
        (1004, None, None),
        (1005, "退出被控端", do_exit),
    ]
    icon_path = ""
    for root in (Path(getattr(sys, "_MEIPASS", BASE)), BASE, Path(sys.executable).resolve().parent):
        cand = root / "icons" / "agent.ico"
        if cand.is_file():
            icon_path = str(cand)
            break
    run_tray(
        "LANPush 被控端", items,
        on_double_click=show_log, icon_id=IDI_APPLICATION,
        icon_path=icon_path,
    )


def msgbox(text, title="LANPush"):
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, str(text), str(title), 0x40)
    except Exception:
        log(str(text))


def migrate_to_fixed_name() -> bool:
    """旧版升级助手（≤ v1.4.2）升级后落下的是带版本号的新文件名
    （如 LANPush-Agent-1.4.3.exe）。v1.4.3 起启动时把自身迁回固定名
    LANPush-Agent.exe：复制自身 → 启动固定名新进程 → 当前进程退出。
    返回 True 表示已完成交接，调用方应立即退出。
    """
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return False
    try:
        exe = Path(sys.executable).resolve()
        if exe.name.lower() == AGENT_EXE_NAME.lower():
            return False
        target = exe.with_name(AGENT_EXE_NAME)
        for _ in range(3):
            try:
                if target.exists():
                    target.unlink()
                shutil.copy2(exe, target)
                break
            except Exception:
                time.sleep(0.3)
        else:
            return False
        env = _clean_build_env()
        env["LANPUSH_HEAL_WAIT"] = "1"  # 新进程若拿不到单实例互斥体会稍等重试
        # 此时旧进程还没获取互斥体（迁移在 single_instance 之前），新进程可直接启动
        subprocess.Popen([str(target)] + sys.argv[1:], env=env, close_fds=True)
        time.sleep(0.25)
        return True
    except Exception:
        return False


def cleanup_legacy_agent_files():
    """固定名运行时，后台重试清理同目录下旧版本号 exe 与 .bak 残留（旧版助手留下的）。"""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    try:
        exe = Path(sys.executable).resolve()
        if exe.name.lower() != AGENT_EXE_NAME.lower():
            return
        folder = exe.parent
    except Exception:
        return

    def work():
        upd = DATA / ".update"
        for _ in range(30):
            left = []
            try:
                items = list(folder.glob("LANPush-Agent-*.exe*"))
            except Exception:
                items = []
            for p in items:
                try:
                    if p.is_file():
                        p.unlink()
                except Exception:
                    left.append(p)
            # 顺带清掉旧助手可能留在 data/.update 里的下载临时文件与回滚备份
            for name in ("LANPush-Agent-new.exe",):
                q = upd / name
                try:
                    if q.is_file():
                        q.unlink()
                except Exception:
                    left.append(q)
            if not left:
                return
            time.sleep(0.4)

    threading.Thread(target=work, daemon=True).start()


if __name__ == "__main__":
    # v1.4.3：旧版助手可能已把新版落成带版本号的文件（LANPush-Agent-1.4.3.exe），
    # 先迁移回固定名 LANPush-Agent.exe（必须在创建托盘 / 获取互斥体之前）
    if migrate_to_fixed_name():
        os._exit(0)
    # 必须在创建托盘之前检查：否则重复实例的托盘线程已起来，return 无法结束进程
    ok = single_instance()
    if not ok and os.environ.get("LANPUSH_HEAL_WAIT") == "1":
        # 由旧名迁移拉起的新进程：旧进程可能还没完全退出释放互斥体，稍等重试
        for _ in range(40):
            time.sleep(0.25)
            if single_instance():
                ok = True
                break
    if not ok:
        try:
            log("已经有一个被控端在运行，本次退出（未创建第二个托盘）")
        except Exception:
            pass
        os._exit(0)
    ensure_firewall()
    if tray_available():
        threading.Thread(target=_tray_main, daemon=False).start()
    while STATUS["running"]:
        try:
            main()
            break
        except KeyboardInterrupt:
            log("已手动停止")
            break
        except Exception as e:
            log("运行异常，5 秒后自动重启：%s" % e)
            for _ in range(5):
                if not STATUS["running"]:
                    break
                time.sleep(1)
