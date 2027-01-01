#!/usr/bin/env python3
"""打包 Windows 端主控端与被控端，产物文件名带版本号。

用法：
    python build_win.py                # 打包并写入 release/
    python build_win.py --clean        # 打包前清掉旧的 dist/build 目录

产物（统一放在 release/，旧版本自动挪到 backup/）：
    release/LANPush-Host-<版本>.exe   内嵌同版本被控端升级包（--add-data agent/）
    release/LANPush-Agent-<版本>.exe
    release/lanpush-<版本>.fpk（由 fnos/build.py --package 产出到同一目录，同样内置被控端）

v1.4.2 起先打被控端，再把被控端 exe 内嵌进主控端：主控换版本后启动即自动发布
内置被控端并开启静默更新，所有设备自动跟随升级，无需再手工上传 agent exe。

版本号取自 host_main.py / agent_main.py 的 VERSION（两者必须一致）。
"""
import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
RELEASE = ROOT / "release"
ICONS = ROOT / "icons"

sys.path.insert(0, str(ROOT))
import release_util  # noqa: E402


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


def build(name: str, script: str, icon: str, extra_data=()) -> Path:
    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile", "--noconsole",
        "--name", name,
        "--icon", str(ICONS / icon),
        "--add-data", "web;web",
        "--add-data", "icons;icons",
    ]
    for src, dest in extra_data:
        cmd += ["--add-data", "%s;%s" % (src, dest)]
    cmd += ["--hidden-import", "tray", script]
    print("执行：%s" % " ".join(cmd))
    r = subprocess.run(cmd, cwd=str(ROOT))
    if r.returncode != 0:
        raise SystemExit("打包失败：%s" % script)
    return ROOT / "dist" / ("%s.exe" % name)


def static_check():
    """打包前做未定义变量检查：v1.4.0 曾被 resp 先用后定义坑过一次，绝不能再犯。"""
    try:
        import pyflakes  # noqa: F401
    except Exception:
        print("未安装 pyflakes，跳过静态检查")
        return
    r = subprocess.run(
        [sys.executable, "-m", "pyflakes", "host_main.py", "agent_main.py",
         "tray.py", "release_util.py"],
        cwd=str(ROOT), capture_output=True, text=True,
    )
    bad = [ln for ln in (r.stdout or "").splitlines() if "undefined name" in ln]
    if bad:
        raise SystemExit("静态检查失败（存在未定义变量）：\n" + "\n".join(bad))
    print("静态检查通过：无未定义变量")


def main():
    ap = argparse.ArgumentParser(description="打包 Windows 端（产物名带版本号）")
    ap.add_argument("--clean", action="store_true", help="打包前清理 dist/build")
    args = ap.parse_args()

    ver = read_version()
    print("版本：%s" % ver)
    static_check()

    if args.clean:
        for d in ("dist", "build"):
            shutil.rmtree(ROOT / d, ignore_errors=True)
        for spec in ROOT.glob("*.spec"):
            spec.unlink()

    # 旧版本产物移进 backup/，release/ 只保留当前版本
    moved = release_util.archive_stale(ver)
    for src, dst in moved:
        print("旧产物已备份：%s → %s" % (src.name, dst))
    RELEASE.mkdir(parents=True, exist_ok=True)
    outputs = []
    # 1) 先打被控端
    agent_name = "LANPush-Agent-%s" % ver
    agent_target = RELEASE / ("%s.exe" % agent_name)
    exe = build(agent_name, "agent_main.py", "agent.ico")
    shutil.copy2(exe, agent_target)
    outputs.append(agent_target)
    print("产物：%s（%.1f MB）" % (agent_target, agent_target.stat().st_size / 1048576))

    # 2) 再打主控端，把刚打好的被控端 exe 内嵌进去（解包后位于 _MEIPASS/agent/）
    host_name = "LANPush-Host-%s" % ver
    host_target = RELEASE / ("%s.exe" % host_name)
    exe = build(host_name, "host_main.py", "host.ico",
                extra_data=[(agent_target, "agent")])
    shutil.copy2(exe, host_target)
    outputs.insert(0, host_target)
    print("产物：%s（%.1f MB，已内嵌 %s）" % (
        host_target, host_target.stat().st_size / 1048576, agent_target.name))

    # 清理构建中间产物
    shutil.rmtree(ROOT / "dist", ignore_errors=True)
    shutil.rmtree(ROOT / "build", ignore_errors=True)
    for spec in ROOT.glob("*.spec"):
        spec.unlink()

    helpers = release_util.copy_helpers()
    print("\n全部完成：")
    for o in outputs:
        print("  %s" % o)
    for h in helpers:
        print("  %s（帮手脚本）" % h)


if __name__ == "__main__":
    main()
