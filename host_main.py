# -*- coding: utf-8 -*-
"""
LANPush 主控端
- 提供网页控制台（默认 http://本机IP:8080）
- 管理被控端在线状态、文件仓库、分发任务
- 通过 HTTP Range 支持断点续传，UDP 广播供被控端自动发现
"""
import hashlib
import json
import os
import re
import shutil
import socket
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

VERSION = "1.0.3"
APP_NAME = "LANPush"
DISCOVERY_PORT = 8099      # 主控 -> 被控，广播
DISCOVERY_REPLY_PORT = 8098  # 被控 -> 主控，主动询问
CHUNK = 1024 * 1024
AGENT_ONLINE_SECONDS = 15
LOW_DISK_BYTES = 10 * 1024 * 1024 * 1024  # 被控端可用空间告警阈值

# 实际监听端口（可能被顺延），广播和接口一律用它
ACTIVE_PORT = 8080


# ---------------------------------------------------------------- 基础工具
def base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE = base_dir()
DATA = BASE / "data"
DATA.mkdir(exist_ok=True)
CONFIG_PATH = DATA / "host_config.json"
HISTORY_PATH = DATA / "history.json"   # 传输历史：按电脑分组展示，长期保留
HISTORY_LIMIT = 800                    # 最多保留的记录条数
RELEASE_PATH = DATA / "release.json"   # 已发布的新版被控端信息（版本 / SHA-256 / 大小）
RELEASE_EXE = DATA / "LANPush-Agent.exe"  # 新版被控端安装包
UPGRADE_PATH = DATA / "upgrades.json"  # 远程升级任务记录，长期保留

DEFAULT_CONFIG = {
    "port": 8080,
    "repo": str(BASE / "待分发"),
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
        os.replace(tmp, path)
    except Exception:
        pass


def msgbox(text: str, title: str = APP_NAME):
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x40)
    except Exception:
        print(text)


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


def discovery_info() -> dict:
    return {
        "service": "lanpush",
        "name": socket.gethostname(),
        "url": "http://%s:%d" % (lan_ip(), ACTIVE_PORT),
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
        payload = discovery_payload()
        targets = [(b, DISCOVERY_PORT) for b in local_broadcasts()]
        for tgt in targets:
            try:
                sock.sendto(payload, tgt)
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
        reply = json.dumps(
            {
                "service": "lanpush",
                "name": socket.gethostname(),
                "url": "http://%s:%d" % (src, ACTIVE_PORT),
                "port": ACTIVE_PORT,
                "ver": VERSION,
            }
        ).encode("utf-8")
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


# ---------------------------------------------------------------- 状态
CFG = dict(DEFAULT_CONFIG)
CFG.update(load_json(CONFIG_PATH, {}))
# 文件仓库固定在程序所在目录（exe 旁）的"待分发"。
# 旧版本把绝对路径缓存进配置，程序移动/重新解压后会指向旧的"待分发"，
# 导致文件放到了新位置却读不到。这里始终以当前 exe 目录为准并写回纠正。
CFG["repo"] = str(BASE / "待分发")
REPO = Path(CFG["repo"])
REPO.mkdir(parents=True, exist_ok=True)
save_json(CONFIG_PATH, CFG)

LOCK = threading.RLock()
AGENTS = {}       # id -> {name, ip, last, saveDir, free}
TASKS = {}        # tid -> task —— 仅本次运行有效，不落盘（重启主控即清空）
TASK_ORDER = []
HISTORY = []      # 传输历史记录，落盘到 history.json，长期保留
HISTORY_INDEX = {}  # (tid, aid, file) -> 记录，避免心跳重复上报产生重复条目
RELEASE = load_json(RELEASE_PATH, None)  # dict or None：{version, size, sha256, uploadedAt, notes}
UPGRADES = load_json(UPGRADE_PATH, [])   # 远程升级任务记录（最新在前）
UPGRADE_PENDING = {}  # aid -> 待下发升级指令，心跳时随 /api/sync 返回


def hist_key(r):
    return (str(r.get("tid") or ""), str(r.get("aid") or ""), str(r.get("file") or ""))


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
    with LOCK:
        items = list(HISTORY[-HISTORY_LIMIT:])
    save_json(HISTORY_PATH, items)


def record_history(tid, aid, name, file, status, size):
    """被控端每报出一个文件的最终状态时记一条；同一文件状态没变化则不重复写。"""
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
    save_history()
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
            try:
                rel = full.relative_to(REPO).as_posix()
            except Exception:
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
MIN_UPGRADABLE_VER = "1.0.3"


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
        "set /p DIR=请输入本机 LANPush-Agent.exe 所在目录（直接回车 = 本目录）: ",
        'if "%DIR%"=="" set "DIR=%~dp0"',
        'set "EXE=%DIR%\\LANPush-Agent.exe"',
        'if not exist "%EXE%" (',
        "  echo  [!] 找不到 %EXE%，请检查目录后重试。",
        "  pause & exit /b 1",
        ")",
        "echo.",
        "echo  即将停止正在运行的被控端...",
        "taskkill /f /im LANPush-Agent.exe >nul 2>&1",
        "timeout /t 2 /nobreak >nul",
        'if exist "%EXE%.bak" del /f /q "%EXE%.bak"',
        'move /y "%EXE%" "%EXE%.bak" >nul',
        'copy /y "%~dp0LANPush-Agent.exe" "%EXE%" >nul',
        "if errorlevel 1 (",
        "  echo  [!] 替换失败，正在回滚...",
        '  move /y "%EXE%.bak" "%EXE%" >nul 2>&1',
        "  pause & exit /b 1",
        ")",
        "echo.",
        "echo  [OK] 已升级到 v%s，正在重启被控端..." % ver,
        "echo  旧版本已备份为 LANPush-Agent.exe.bak（机器 ID 仍在 data 目录，不会变）",
        'start "" "%EXE%"',
        "timeout /t 3 /nobreak >nul",
        'del /f /q "%~dp0LANPush-Agent.exe" >nul 2>&1',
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
            if all(x.get("status") in ("done", "rolled_back", "failed", "unsupported")
                   for x in u.get("rows", [])):
                u["status"] = "done"
                u["finished"] = time.time()
            save_upgrades()
            return


def task_recalc(t: dict):
    """根据各被控端回报刷新整体进度与状态"""
    files_total = sum(f.get("size", 0) for f in t.get("files", []))
    done_cnt = 0
    err_cnt = 0
    for aid, st in t.get("agents", {}).items():
        if st.get("status") == "done":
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
    elif t.get("cancel"):
        t["status"] = "cancelled"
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
    low_disk = sum(1 for a in agents if 0 < (a.get("free") or 0) < LOW_DISK_BYTES)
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


def save_upgrades():
    save_json(UPGRADE_PATH, UPGRADES[-20:])


def load_upgrades():
    """启动时恢复未完成的升级指令，保证主控重启后离线设备上线仍能补发"""
    global UPGRADES, UPGRADE_PENDING
    data = load_json(UPGRADE_PATH, [])
    UPGRADES = data if isinstance(data, list) else []
    UPGRADE_PENDING.clear()
    rel = release_info()
    for u in reversed(UPGRADES):
        if u.get("status") != "running" or not rel:
            continue
        for r in u.get("rows", []):
            if r.get("status") in ("done", "rolled_back", "failed", "unsupported"):
                continue
            aid = str(r.get("aid") or "")
            if aid:
                UPGRADE_PENDING[aid] = {
                    "id": u.get("id", ""), "version": u.get("version", ""),
                    "size": rel.get("size", 0), "sha256": rel.get("sha256", ""),
                }
        break  # 只恢复最近一次进行中的升级批次


def apply_upgrade_progress(aid: str, d: dict):
    """被控端或替换助手回报升级状态"""
    if not aid:
        return
    uid = str(d.get("id") or "")
    status = str(d.get("status") or "")
    if status not in ("pending", "downloading", "restarting", "done", "rolled_back", "failed", "unsupported"):
        return
    with LOCK:
        target = None
        for u in reversed(UPGRADES):
            if uid and u.get("id") != uid:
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
        if status in ("done", "rolled_back", "failed", "unsupported"):
            UPGRADE_PENDING.pop(aid, None)
            if all(x.get("status") in ("done", "rolled_back", "failed", "unsupported")
                   for x in u.get("rows", [])):
                u["status"] = "done"
                u["finished"] = time.time()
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

    def _body(self, limit=8 * 1024 * 1024) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except Exception:
            n = 0
        if n <= 0:
            return {}
        n = min(n, limit)
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _query(self):
        q = urllib.parse.urlsplit(self.path).query
        return {k: v[0] for k, v in urllib.parse.parse_qs(q).items()}

    # ---------- GET
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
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
                return self._json(discovery_info())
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
        path = urllib.parse.urlsplit(self.path).path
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
            if path == "/api/open_repo":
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
                    "free": d.get("free") or 0,
                    "ver": new_ver,
                    "cap": str(d.get("cap") or "")[:16],
                    "upgToken": str(d.get("upgToken") or "")[:80],
                }
            )
            AGENTS[aid] = a
            u = UPGRADE_PENDING.get(aid)
            # 版本过旧（< v1.0.3）的被控端不解析 update 指令，指令发过去也是石沉大海。
            # 与其让它永远停在「等待中」，不如当场判定为不支持并给出人工迁移指引。
            if u and not agent_can_upgrade(a):
                mark_upgrade_unsupported(aid, u.get("id", ""), str(a.get("ver") or ""))
                u = None
            update = None
            if u and u.get("version") and u.get("version") != a.get("ver") and release_info():
                update = {
                    "id": u.get("id", ""),
                    "version": u["version"],
                    "size": int(u.get("size") or 0),
                    "sha256": u.get("sha256", ""),
                    "token": u.get("token", ""),
                    "url": "http://%s:%d/api/download?release=1" % (ip_to(self.client_address[0]), ACTIVE_PORT),
                }
            pending = []
            for tid in TASK_ORDER:
                t = TASKS.get(tid)
                if not t or t.get("status") in ("done", "failed", "cancelled"):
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
        self._json({
            "ok": True, "tasks": pending, "update": update,
            "server": "http://%s:%d" % (ip_to(self.client_address[0]), ACTIVE_PORT),
        })

    def progress(self):
        d = self._body()
        tid, aid = str(d.get("tid") or ""), str(d.get("aid") or "")
        with LOCK:
            t = TASKS.get(tid)
            if not t:
                return self._json({"ok": False})
            st = t.setdefault("agents", {}).setdefault(aid, {"files": {}})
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
                if fs["st"] in ("done", "error"):
                    record_history(tid, aid, agent_name, nm, fs["st"], fs["size"])
            st["done"] = acc
            task_recalc(t)
        self._json({"ok": True, "cancel": bool(TASKS.get(tid, {}).get("cancel"))})

    def distribute(self):
        d = self._body()
        agents = [str(x) for x in (d.get("agents") or [])]
        names = [safe_name(str(x)) for x in (d.get("files") or [])]
        target_dir = str(d.get("dir") or "").strip()
        if not agents:
            return self._json({"error": "请先勾选接收设备"}, 400)
        if not names:
            return self._json({"error": "请先选择要分发的文件或文件夹"}, 400)
        files = []
        for nm in names:
            p = REPO / nm
            if p.is_dir():
                # 文件夹：展开成里面的所有文件，保留相对路径
                walked = walk_files(p)
                if not walked:
                    return self._json({"error": "文件夹是空的：%s" % nm}, 400)
                for rel, _full, size, mt in walked:
                    files.append({"rel": rel, "size": size, "mt": mt})
            elif p.is_file():
                info = p.stat()
                files.append({"rel": nm, "size": info.st_size, "mt": int(info.st_mtime)})
            else:
                return self._json({"error": "找不到：%s" % nm}, 400)
        tid = next_tid()
        now = time.time()
        with LOCK:
            online = {aid: a.get("name", aid) for aid, a in AGENTS.items()}
            task = {
                "id": tid,
                "created": now,
                "createdText": time.strftime("%m-%d %H:%M:%S"),
                "dir": target_dir,
                "overwrite": bool(d.get("overwrite")),
                "skipExisting": bool(d.get("skipExisting")),
                "files": files,
                "labels": names,
                "status": "running",
                "cancel": False,
                "total": sum(f["size"] for f in files),
                "agents": {
                    aid: {"status": "pending", "msg": "", "files": {}, "done": 0, "name": online.get(aid, aid)}
                    for aid in agents
                },
            }
            TASKS[tid] = task
            TASK_ORDER.append(tid)
        self._json({"ok": True, "tid": tid})

    def cancel(self):
        d = self._body()
        tid = str(d.get("tid") or "")
        with LOCK:
            t = TASKS.get(tid)
            if t and t.get("status") not in ("done", "failed"):
                t["cancel"] = True
                t["status"] = "cancelled"
                for st in t.get("agents", {}).values():
                    if st.get("status") in ("pending", "running"):
                        st["status"] = "error"
                        st["msg"] = "已被主控端取消"
        self._json({"ok": True})

    def upload(self):
        name = safe_name(self._query().get("name", ""))
        if not name:
            return self._json({"error": "bad name"}, 400)
        try:
            total = int(self.headers.get("Content-Length") or 0)
        except Exception:
            total = 0
        target = REPO / name
        stem, suf = target.stem, target.suffix
        k = 1
        while target.exists():
            k += 1
            target = REPO / ("%s (%d)%s" % (stem, k, suf))
        tmp = REPO / (target.name + ".uploading")
        got = 0
        with open(tmp, "wb") as f:
            while got < total:
                chunk = self.rfile.read(min(CHUNK, total - got))
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
        if got != total:
            try:
                tmp.unlink()
            except Exception:
                pass
            return self._json({"error": "上传中断"}, 400)
        os.replace(tmp, target)
        self._json({"ok": True, "name": target.name, "size": got, "repo": repo_list()})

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
                "scope": scope, "status": "running", "rows": rows,
            })
            del UPGRADES[20:]
            save_upgrades()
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
            shutil.copy2(RELEASE_EXE, folder / "LANPush-Agent.exe")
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
        m = re.match(r"bytes=(\d+)-", self.headers.get("Range") or "")
        if m:
            start = int(m.group(1))
        if start >= size:
            return self._send(416, b"", "text/plain", {"Content-Range": "bytes */%d" % size})
        length = size - start
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if m:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, size - 1, size))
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
                    "freeText": human(a.get("free") or 0),
                    "ver": a.get("ver"),
                    "canUpgrade": agent_can_upgrade(a),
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
        "upgrades": UPGRADES[:20],
    }


def html_page() -> str:
    path = BASE / "web" / "index.html"
    if getattr(sys, "frozen", False):
        cand = Path(getattr(sys, "_MEIPASS", BASE)) / "web" / "index.html"
        if cand.is_file():
            path = cand
    try:
        return path.read_text(encoding="utf-8")
    except Exception as e:
        return "<h1>界面文件缺失</h1><pre>%s\n%s</pre>" % (path, e)


_HOST_MUTEX = None


def single_instance() -> bool:
    """命名互斥体，防止重复运行产生多个托盘图标"""
    global _HOST_MUTEX
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        for name in ("Global\\LANPushHostMutex", "Local\\LANPushHostMutex"):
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


def main():
    global ACTIVE_PORT
    if not single_instance():
        # 已有主控在运行：直接打开它的控制台，不重复创建托盘
        try:
            p = int((DATA / "active_port.txt").read_text(encoding="utf-8").strip())
        except Exception:
            p = int(CFG.get("port") or 8080)
        webbrowser.open("http://127.0.0.1:%d" % p)
        os._exit(0)
    ensure_firewall()
    load_history()
    load_upgrades()
    port = int(CFG.get("port") or 8080)
    for attempt in range(12):
        try:
            httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
            break
        except OSError:
            port += 1
    else:
        msgbox("没有可用端口（8080-8091 都被占用），程序退出。")
        return
    ACTIVE_PORT = port
    try:
        (DATA / "active_port.txt").write_text(str(port), encoding="utf-8")
    except Exception:
        pass
    httpd.daemon_threads = True
    threading.Thread(target=discovery_loop, daemon=True).start()
    threading.Thread(target=discovery_reply_loop, daemon=True).start()
    url = "http://127.0.0.1:%d" % port
    if CFG.get("autoOpenBrowser", True):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    print("%s %s 已启动" % (APP_NAME, VERSION))
    print("本机访问：%s" % url)
    print("局域网访问：http://%s:%d" % (lan_ip(), port))
    print("文件仓库：%s" % REPO)

    def open_console():
        webbrowser.open(url)

    def open_repo():
        try:
            subprocess.Popen(["explorer", str(REPO)])
        except Exception:
            pass

    def do_exit():
        try:
            httpd.shutdown()
        except Exception:
            pass
        try:
            (DATA / "active_port.txt").unlink()
        except Exception:
            pass
        stop_tray()
        time.sleep(0.15)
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


if __name__ == "__main__":
    main()
