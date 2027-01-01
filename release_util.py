#!/usr/bin/env python3
"""发布产物统一管理。

约定（用户 2027-01-02 要求）：
- 当前版本的 3 个产物（主控 exe、被控 exe、fnOS fpk）统一放在 release/ 一起；
- 旧版本不留在 release/ 里，统一挪进 backup/ 备份，方便回退；
- bin/ 只当 bat 帮手脚本的源目录，release/ 里放一份副本（bat 按同目录找 exe）。
"""
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RELEASE = ROOT / "release"
BACKUP = ROOT / "backup"
SOURCE_DIRS = (RELEASE, ROOT / "bin", ROOT / "fnos")
PATTERNS = ("LANPush-Host-*.exe", "LANPush-Agent-*.exe", "lanpush-*.fpk")
HELPER_DIR = ROOT / "bin"
HELPER_EXTS = (".bat",)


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


def copy_helpers() -> list:
    """把 bin/ 下的 bat 帮手脚本复制一份到 release/（与被控端 exe 同目录才能用）。"""
    RELEASE.mkdir(parents=True, exist_ok=True)
    out = []
    if not HELPER_DIR.is_dir():
        return out
    for ext in HELPER_EXTS:
        for f in sorted(HELPER_DIR.glob("*" + ext)):
            if not f.is_file():
                continue
            dst = RELEASE / f.name
            try:
                shutil.copy2(f, dst)
                out.append(dst)
            except Exception as e:
                print("复制帮手脚本失败：%s（%s）" % (f, e))
    return out


def summarize() -> None:
    if not RELEASE.is_dir():
        return
    print("\nrelease/ 目录：")
    for f in sorted(RELEASE.iterdir()):
        if f.is_file():
            print("  %s（%.1f KB）" % (f.name, f.stat().st_size / 1024))
