#!/usr/bin/env python3
"""打包 Windows 端主控端与被控端，产物文件名带版本号。

用法：
    python build_win.py                # 打包并写入 bin/
    python build_win.py --clean        # 打包前清掉旧的 dist/build 目录

产物：
    bin/LANPush-Host-<版本>.exe
    bin/LANPush-Agent-<版本>.exe

版本号取自 host_main.py / agent_main.py 的 VERSION（两者必须一致）。
"""
import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BIN = ROOT / "bin"
ICONS = ROOT / "icons"


def read_version() -> str:
    """从 host_main.py 读取 VERSION，并校验与 agent_main.py 一致"""
    def grab(name: str) -> str:
        text = (ROOT / name).read_text(encoding="utf-8")
        m = re.search(r'^VERSION\s*=\s*"([^"]+)"', text, re.M)
        return m.group(1) if m else ""
    host = grab("host_main.py")
    agent = grab("agent_main.py")
    if not host:
        raise SystemExit("在 host_main.py 里找不到 VERSION")
    if host != agent:
        raise SystemExit("版本号不一致：host_main.py=%s agent_main.py=%s" % (host, agent))
    return host


def build(name: str, script: str, icon: str) -> Path:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--noconsole",
        "--name", name,
        "--icon", str(ICONS / icon),
        "--add-data", "web;web",
        "--add-data", "icons;icons",
        "--hidden-import", "tray",
        script,
    ]
    print("执行：%s" % " ".join(cmd))
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        raise SystemExit("打包失败：%s" % script)
    return ROOT / "dist" / ("%s.exe" % name)


def main():
    ap = argparse.ArgumentParser(description="打包 Windows 端（产物名带版本号）")
    ap.add_argument("--clean", action="store_true", help="打包前清理 dist/build")
    args = ap.parse_args()

    ver = read_version()
    print("版本：%s" % ver)

    if args.clean:
        for d in ("dist", "build"):
            shutil.rmtree(ROOT / d, ignore_errors=True)
        for spec in ROOT.glob("*.spec"):
            spec.unlink()

    BIN.mkdir(parents=True, exist_ok=True)
    outputs = []
    for base, script, icon in (
        ("LANPush-Host", "host_main.py", "host.ico"),
        ("LANPush-Agent", "agent_main.py", "agent.ico"),
    ):
        name = "%s-%s" % (base, ver)
        exe = build(name, script, icon)
        target = BIN / ("%s.exe" % name)
        shutil.copy2(exe, target)
        outputs.append(target)
        print("产物：%s（%.1f MB）" % (target, target.stat().st_size / 1048576))

    # 清理构建中间产物
    shutil.rmtree(ROOT / "dist", ignore_errors=True)
    shutil.rmtree(ROOT / "build", ignore_errors=True)
    for spec in ROOT.glob("*.spec"):
        spec.unlink()

    print("\n全部完成：")
    for o in outputs:
        print("  %s" % o)


if __name__ == "__main__":
    main()
