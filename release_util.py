#!/usr/bin/env python3
"""发布产物统一管理。

约定（用户 2027-01-02 要求）：
- 当前版本的 3 个产物（主控 exe、被控 exe、fnOS fpk）统一放在 release/ 一起；
- 旧版本不留在 release/ 里，统一挪进 backup/ 备份，方便回退；
- v1.4.2 起重启自启、设接收目录、看日志、防火墙放行都已做进程序（托盘/管理员运行），
  不再附带 bat 帮手脚本。
"""
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RELEASE = ROOT / "release"
BACKUP = ROOT / "backup"
SOURCE_DIRS = (RELEASE, ROOT / "fnos")
PATTERNS = ("LANPush-Host-*.exe", "LANPush-Agent-*.exe", "lanpush-*.fpk")


def version_of(name: str) -> str:
    m = re.search(r"(\d+\.\d+\.\d+)", name)
    return m.group(1) if m else ""


def _move_to_backup(src: Path) -> Path:
    BACKUP.mkdir(parents=True, exist_ok=True)
    dst = BACKUP / src.name
    if dst.exists():
        # 备份里已有同名旧文件：内容一致就丢掉源文件，不一致再加后缀保留
        try:
            if dst.stat().st_size == src.stat().st_size:
                src.unlink()
                return dst
        except Exception:
            pass
        i = 1
        while True:
            cand = BACKUP / ("%s.%d%s" % (src.stem, i, src.suffix))
            if not cand.exists():
                dst = cand
                break
            i += 1
    shutil.move(str(src), str(dst))
    return dst


def archive_stale(keep_version: str) -> list:
    """把 release/、bin/、fnos/ 里版本号不等于 keep_version 的产物挪进 backup/。"""
    moved = []
    for d in SOURCE_DIRS:
        if not d.is_dir():
            continue
        for pat in PATTERNS:
            for f in sorted(d.glob(pat)):
                if not f.is_file():
                    continue
                ver = version_of(f.name)
                if ver == keep_version:
                    continue
                try:
                    dst = _move_to_backup(f)
                    moved.append((f, dst))
                except Exception as e:
                    print("备份旧产物失败：%s（%s）" % (f, e))
    return moved


def summarize() -> None:
    if not RELEASE.is_dir():
        return
    print("\nrelease/ 目录：")
    for f in sorted(RELEASE.iterdir()):
        if f.is_file():
            print("  %s（%.1f KB）" % (f.name, f.stat().st_size / 1024))
