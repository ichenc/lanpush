#!/usr/bin/env python3
"""同步源码与图标到 fnOS 应用包目录，并按版本号产出 .fpk。

用法：
    python fnos/build.py                # 只同步源码与图标
    python fnos/build.py --package      # 同步 + 打包（需要 fnpack 在 PATH 或用 --fnpack 指定）
    python fnos/build.py --package --fnpack /path/to/fnpack.exe

产物名固定为 lanpush-<版本>.fpk（版本取自 manifest），输出到 ../release/，
与 Windows 端两个 exe 放在一起；旧版本产物由 release_util 自动挪进 ../backup/。
"""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "fnos" / "lanpush"
APP = PKG / "app"
RELEASE = ROOT / "release"

sys.path.insert(0, str(ROOT))
import release_util  # noqa: E402


def pkg_version() -> str:
    for line in (PKG / "manifest").read_text(encoding="utf-8").splitlines():
        if line.startswith("version="):
            return line.split("=", 1)[1].strip()
    return "0.0.0"


def sync_source():
    """把源码同步到 app/ 与包根两处：fnOS 不同版本安装后的布局不一致，双份放置最稳。"""
    APP.mkdir(parents=True, exist_ok=True)
    for base in (APP, PKG):
        (base / "web").mkdir(parents=True, exist_ok=True)
        for name in ("host_main.py", "tray.py"):
            shutil.copy2(ROOT / name, base / name)
        for name in ("index.html", "logo.png"):
            shutil.copy2(ROOT / "web" / name, base / "web" / name)


def stage_agent(ver: str):
    """把 release/LANPush-Agent-<ver>.exe 放进包内 agent/：主控端启动后自动发布并静默升级。"""
    src = ROOT / "release" / ("LANPush-Agent-%s.exe" % ver)
    if not src.is_file():
        raise SystemExit("缺少 %s：请先运行 python build_win.py 打出被控端" % src)
    for base in (PKG, APP):
        d = base / "agent"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, d / src.name)
    print("已内置被控端升级包：%s（%.1f MB）" % (src.name, src.stat().st_size / 1048576))


def cleanup_agent():
    """打包完成后清掉源码目录里暂存的 agent exe，避免把大二进制留在 fnos 源码树里。"""
    for base in (PKG, APP):
        shutil.rmtree(base / "agent", ignore_errors=True)


def make_icons():
    from PIL import Image

    src = Image.open(ROOT / "web" / "logo.png").convert("RGBA")
    targets = [
        (PKG / "ICON.PNG", 64),
        (PKG / "ICON_256.PNG", 256),
        (APP / "ui" / "images" / "icon_64.png", 64),
        (APP / "ui" / "images" / "icon_256.png", 256),
    ]
    for path, size in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        img = src.resize((size, size), Image.Resampling.LANCZOS)
        # 统一网关/桌面图标要求 sRGB，转 RGB 并铺白底避免透明区域在深色背景下异常
        bg = Image.new("RGB", (size, size), (255, 255, 255))
        bg.paste(img, mask=img.split()[3])
        bg.save(path, format="PNG", optimize=True)


def find_fnpack(explicit: str = "") -> str:
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("fnpack")
    if found:
        return found
    # 常见位置：仓库内 tools/ 或用户工具目录
    for cand in (ROOT.parent / "tools" / "fnpack.exe", ROOT.parent / "tools" / "fnpack",
                 Path("/usr/local/bin/fnpack")):
        if cand.is_file():
            return str(cand)
    return ""


def package(fnpack: str = "") -> Path:
    ver = pkg_version()
    out_name = "lanpush-%s.fpk" % ver
    exe = find_fnpack(fnpack)
    if not exe:
        print("未找到 fnpack，跳过打包（安装 fnpack 后重试，或用 --fnpack 指定路径）", file=sys.stderr)
        return Path()
    for old in (ROOT / "fnos" / "lanpush.fpk", ROOT / "lanpush.fpk"):
        if old.is_file():
            old.unlink()
    # 旧版本 fpk 移进 backup/，release/ 只保留当前版本
    for src, dst in release_util.archive_stale(ver):
        print("旧产物已备份：%s → %s" % (src.name, dst))
    stage_agent(ver)
    try:
        cmd = [exe, "build", "--directory", str(PKG), "--nosign"]
        print("执行：%s" % " ".join(cmd))
        r = subprocess.run(cmd, cwd=str(ROOT / "fnos"), capture_output=True, text=True)
        tail = (r.stdout or "") + (r.stderr or "")
        for line in tail.strip().splitlines()[-4:]:
            print("  " + line)
        produced = ROOT / "fnos" / "lanpush.fpk"
        if r.returncode != 0 or not produced.is_file():
            print("打包失败（返回码 %s）" % r.returncode, file=sys.stderr)
            return Path()
    finally:
        cleanup_agent()
    RELEASE.mkdir(parents=True, exist_ok=True)
    final = RELEASE / out_name
    shutil.move(str(produced), str(final))
    release_util.copy_helpers()
    print("产物：%s（%.0f KB）" % (final, final.stat().st_size / 1024))
    release_util.summarize()
    return final


def main():
    ap = argparse.ArgumentParser(description="同步并打包 fnOS 应用")
    ap.add_argument("--package", action="store_true", help="打包出 .fpk")
    ap.add_argument("--fnpack", default="", help="fnpack 可执行文件路径")
    args = ap.parse_args()

    sync_source()
    make_icons()
    main_sh = PKG / "cmd" / "main"
    if os.name != "nt":
        os.chmod(main_sh, 0o755)
    print("fnOS 应用包已同步：%s（version=%s）" % (PKG, pkg_version()))
    if args.package:
        package(args.fnpack)
    else:
        print("下一步：python fnos/build.py --package")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("构建失败：%s" % e, file=sys.stderr)
        sys.exit(1)
