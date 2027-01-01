# LANPush

局域网一对多文件分发工具：一个主控端，一次操作，把文件或整个文件夹自动推到多台电脑的指定目录，无人值守、断点续传。

**主控端支持两种形态：Windows 免安装 exe，或飞牛 NAS 原生应用（FPK）。** 界面同为浏览器网页，被控端统一为 Windows 后台静默 exe，只主动连接主控端，**不需要开放防火墙、不需要配 IP**，局域网内自动发现。

| 形态 | 主控端运行位置 | 适合场景 | 被控端 |
|---|---|---|---|
| Windows exe | 任意 Windows 电脑，`release/LANPush-Host-<版本>.exe` 双击即用 | 临时分发、已有常开电脑 | `LANPush-Agent-<版本>.exe` |
| 飞牛 NAS FPK | 飞牛 NAS 应用中心安装，7×24 常驻 | 长期无人值守、文件仓库上 NAS、手机/任意终端访问 | `LANPush-Agent-<版本>.exe`（不变） |

## 特性

- **一屏分发工作台**：「新建分发」把待分发内容、接收设备、分发选项、实时进度排在一屏内，无需滚动即可开始分发；按 Apple HIG 设计，支持浅色 / 深色 / 自动外观与字号档
- **一对多群发**：勾选多台设备一次下发，每台独立进度条
- **零配置被控端**：三通道自动发现（收主控 UDP 广播 + 主动询问 + 本网段 HTTP `/api/ping` 扫描），不依赖主控自报 IP，多网卡 / 防火墙拦截广播 / AP 隔离环境也能连上；托盘可一键重新发现或直接设置主控地址
- **系统托盘**：两端常驻任务栏托盘，右键打开控制台 / 重新发现 / 设置主控地址 / 查看日志 / 退出，双击快捷操作；被控端防重复启动，双开不会出现两个托盘
- **在线率与最后在线**（F16）：主控制台显示在线率，设备列表展示在线/总数、最近心跳、低磁盘空间与长期离线提醒；支持按「全部 / 在线」筛选与名称/IP 搜索
- **被控端轻量常驻**：常驻内存约 30 MB、几乎不产生流量；托盘菜单可一键开启/关闭开机自启（写入当前用户启动项，无需管理员权限）
- **分发进度 / 历史分离**：进度只显示本次、关闭主控自动清空；历史按电脑名分组长期保存每台收过什么文件，支持搜索与导出 CSV
- **断点续传**：1MB 分块 + HTTP Range，断网 / 重启后从断点继续
- **文件夹整包分发**：保留子目录结构，空目录忽略
- **落盘可靠**：临时文件 + mtime 校验，传完校验大小，不会留下半个坏文件
- **三种同名策略**：覆盖 / 跳过 / 自动加序号，目标目录不存在自动创建
- **双形态主控**：Windows 双击 exe 即用；也可装成飞牛 NAS 原生应用（FPK），不开电脑也能 7×24 分发，文件仓库与历史、升级包直接落在 NAS 存储池
- **纯 Python 标准库**：主控端、被控端均无第三方依赖

## 快速开始

详见 [使用说明.md](使用说明.md)。主控端二选一即可，被控端部署方式相同。

### 方式 A：Windows 主控（exe）

1. 把 `release/LANPush-Host-<版本>.exe` 放到主控电脑，双击运行（首次弹防火墙时选「专用网络」并允许）。主控端与被控端均有单实例保护，重复双击只会打开已有控制台，不会多出托盘图标。
2. 打开页面顶部显示的地址（默认 `http://127.0.0.1:8080`），点「打开文件夹」，把要发的文件或文件夹放进弹出的 `待分发` 目录。侧边栏「仓库地址」指向 GitHub 仓库 `https://github.com/ichenc/lanpush`，点击打开项目页，右侧小图标可复制地址。

### 方式 B：飞牛 NAS 主控（FPK 原生应用）

1. 在飞牛 NAS「应用中心 → 安装 FPK」导入 `lanpush-<版本>.fpk`（如 `lanpush-1.4.2.fpk`，选择要存放的卷，如 `/vol1`）；也可用 `fnos-cli app install-fpk lanpush-1.4.2.fpk --volume-id <卷ID> --yes` 安装。
2. 安装后应用自动启动，在应用详情页打开控制台，或浏览器访问 `http://<NAS_IP>:8080`（以应用详情页显示的实际端口为准）。
3. 在 NAS「文件管理」或 SMB 中打开共享目录 `lanpush/repo`（安装时自动创建），直接放文件即可，网页点「刷新」即能看到；`data/` 下保存配置与分发历史，随 NAS 存储池持久保存。
4. 飞牛「设置 → 安全 / 防火墙」放行 **TCP 8080、UDP 8098/8099**：TCP 供网页与被控端下载，UDP 供被控端自动发现。
5. 界面与 Windows 主控完全一致。NAS 主控没有 Windows 托盘与「打开本地文件夹」按钮，改用 NAS 文件管理放文件即可。

### 被控端（两种主控通用）

1. 把 `release/` 里的 `LANPush-Agent-<版本>.exe` 和 `安装_开机自动运行.bat` 拷到每台被控电脑（建议 `C:\LANPush` 这样的无空格路径），双击安装脚本。
2. 设备自动出现在网页列表 → 勾文件、勾设备 → 点「开始分发」（`⌘/Ctrl + Enter` 也可直接分发）。同网段自动发现；跨网段或 AP 隔离时，右键被控端托盘「设置主控地址」填 `http://<主控IP>:8080`（Windows 主控填电脑 IP，NAS 主控填 NAS IP）。
3. 后续升级被控端：换新版主控端即可。主控端已内置同版本被控端升级包，启动后自动发布并开启静默更新：在线设备立即替换重启，离线设备上线后自动补升，无需逐台拷盘，也无需手工上传被控端。

> Windows 主控与飞牛 NAS 主控各自维护独立的 `data/`，同一局域网内建议只启用其中一个，避免设备心跳在两个主控间来回切换。

## 版本更新与静默更新（v1.4.2 起：主控自带被控端升级包）

主控端 exe / FPK 里**内置了同版本的 `LANPush-Agent-<版本>.exe`**，升级只需替换主控端本身：

1. 用新版源码打包：`python build_win.py` 再 `python fnos/build.py --package`。产物都在 `release/`：主控 exe（约 18 MB，内嵌被控端）与被控端 exe（约 9.4 MB 独立备份）以及 fpk（约 9.6 MB，同样内置）。
2. 主控端（Windows exe 或 NAS 上的 fpk）换新版启动后自动完成三件事：
   - 把内置被控端发布为当前升级包（`data/LANPush-Agent.exe` + `release.json`，标记为自动发布）；
   - 自动开启静默更新，建立「目标版本 = 主控版本」的升级批次；
   - **在线设备** 2 秒内心跳即收到升级指令：断点续传下载 + SHA256 校验 → 替换重启 → 回执新版本心跳 → 标记完成；
   - **离线设备** 不丢单，开机上线后第一次心跳自动纳入批次并升级；
   - 批次完成后新接入的旧版本设备会**自动重建批次**继续带上；
   - 主控重启后静默开关与批次从 `data/upgrades.json` 恢复；传输中的设备等当前文件传完再升级，不打断分发。
3. 网页侧栏「运行日志」下方新增「**版本更新**」页：
   - 显示当前主控端版本、主控内置被控端版本、已发布版本、升级包大小与发布时间、静默更新状态；
   - 升级时显示总进度百分比与**每台设备**的实时状态（等待设备上线 / 下载中 xx% / 替换重启中 / 已完成 / 失败 + 原因）；
   - 侧栏「版本更新」旁出现闪烁的进度角标（如 `3/20`）、页内徽标显示「正在更新 3/20」，切到别的页面也能看到升级在进行；完成后角标显示「最新」；
   - 页面右上角只保留「开启 / 关闭静默更新」开关与「刷新」；原手动上传新版被控端的入口已移除（主控已自带同版本被控端，换主控即自动升级）。接口 `/api/release/upload` 仍保留作兼容，手动上传的更新版本不会被内置包降级。
4. 用户手动关闭静默更新后，同一内置版本重启不会再自动打开；要强制重新推送点「开启静默更新」即可。
5. 被控端替换方式：下载到新文件名（如 `LANPush-Agent-1.4.3.exe`），不覆盖正在运行的旧 exe；写纯 ASCII 的 PowerShell 替换脚本，等旧进程退出后启动新文件并向主控回执新版本心跳，确认成功才删除旧 exe（保留 `.bak`），失败自动回滚重启旧版。
6. `data/` 目录不在替换范围内，**机器 ID 与接收目录配置保持不变**，设备仍是同一台；开机自启路径由新版启动时自动修正。

前提与限制：
- 被控端必须是 v1.4.0 及以上版本自带自动替换能力；**从 v1.3.0 及更早版本升级，需要手工替换一次**（先托盘退出被控端 → 拷贝新 exe → 运行，或重跑 `安装_开机自动运行.bat`）。
- 被控端需要能写入自身所在目录、PowerShell 可用、未被安全软件拦截自替换脚本。
- 接口层仍保留 `/api/upgrade*` 供旧被控端与外部脚本兼容；界面统一走「版本更新」页。

## 目录结构

```
release/                 当前版本全部产物统一放这里（直接用这个）
  LANPush-Host-<版本>.exe    主控端，双击运行（约 18 MB，已内嵌同版本被控端升级包）
  LANPush-Agent-<版本>.exe   被控端，后台静默运行（首次部署 / 手动升级用）
  lanpush-<版本>.fpk         飞牛 NAS 原生应用包（约 9.6 MB，同样内置被控端升级包）
  安装_开机自动运行.bat     被控端首次部署用
  卸载_取消自动运行.bat
  允许通过防火墙.bat     被控端搜不到主控端时，右键「以管理员身份运行」放行端口
  查看日志.bat
backup/                  旧版本产物备份（换版本时自动挪进来，方便回退）
bin/                     bat 帮手脚本源文件（构建时复制到 release/）
fnos/                    飞牛 NAS FPK 原生应用构建目录（产出 lanpush-<版本>.fpk 到 release/）
host_main.py             主控端源码（Python 3，同时支持 Windows 与 Linux/飞牛 NAS）
agent_main.py            被控端源码（Python 3，Windows）
tray.py                  系统托盘模块（纯 ctypes，无第三方依赖，仅 Windows 启用）
web/index.html           网页控制台源码
使用说明.md              完整部署与常见问题
data/                    运行时生成（主控与被控端各自目录）
  host_config.json / agent_config.json
  history.json           分发历史
  release.json / LANPush-Agent.exe   历史版本信息（网页端升级模块已下线，保留兼容）
  upgrades.json          历史升级记录
  .update/               被控端下载的新版 exe 与替换助手
```

## 从源码运行 / 自己打包

需要 Python 3，无需 pip 安装任何依赖。

```bat
:: 主控端
python host_main.py

:: 被控端
python agent_main.py --server http://主控端IP:8080 --dir D:\LAN接收

:: 打包成 exe（需 pip install pyinstaller）
::   --icon 决定资源管理器里显示的 exe 图标，必须加，否则两台电脑上会看到 PyInstaller 默认图标
::   --add-data 内嵌 icons 供托盘代码读取，两者用途不同，缺一不可
pyinstaller --onefile --noconsole --name LANPush-Host --icon "icons\host.ico" --add-data "web;web" --add-data "icons;icons" --hidden-import tray host_main.py
pyinstaller --onefile --noconsole --name LANPush-Agent --icon "icons\agent.ico" --add-data "icons;icons" --hidden-import tray agent_main.py
```

Windows 端用 `python build_win.py` 打包，产物名自动带版本号（`LANPush-Host-<版本>.exe` / `LANPush-Agent-<版本>.exe`）；飞牛端用 `python fnos/build.py --package`，产物为 `lanpush-<版本>.fpk`。主控 web 资源改动后，**必须重新打包并重建 FPK** 才会生效。

### 在飞牛 NAS 上运行 / 构建 FPK

主控端在 Linux（飞牛 NAS）下会自动跳过 Windows 托盘、防火墙和文件管理器相关逻辑，其余 HTTP 服务、三通道发现、分发与统计逻辑与 Windows 版完全一致。可用环境变量指定持久目录：

| 变量 | 含义 | 默认值 |
|---|---|---|
| `LANPUSH_DATA` / `TRIM_PKGVAR` | 配置、历史、升级包目录 | `<程序目录>/data` |
| `LANPUSH_REPO` / `TRIM_DATA_SHARE_PATHS` | 待分发文件仓库 | `<程序目录>/待分发` |
| `LANPUSH_PORT` / `TRIM_SERVICE_PORT` | 独立 TCP 监听端口（供被控端发现与下载） | `8080`（被占用自动顺延） |
| `LANPUSH_GATEWAY` / `LANPUSH_SOCKET` | 统一网关模式与 Unix Socket 路径（v1.3.0 的 fnOS 包已不再使用） | 关闭 |

直接运行：`LANPUSH_DATA=/vol1/1000/lanpush/data LANPUSH_REPO=/vol1/1000/lanpush/待分发 python3 host_main.py`

构建飞牛原生应用：`python fnos/build.py --package` 同步源码与图标并打包，产物名固定为 `lanpush-<版本>.fpk`（如 `lanpush-1.4.2.fpk`，上架需签名）。在飞牛应用中心「安装 FPK」导入，或用 `fnos-cli app install-fpk lanpush-1.4.2.fpk --volume-id <卷ID> --yes`。FPK 只保留一个直连入口：控制台在局域网内用浏览器打开 `http://<NAS_IP>:8080/`；同一 TCP 端口也供 Windows 被控端自动发现与下载。共享目录 `lanpush/repo` 可直接通过文件管理 / SMB 放文件。

## 端口与配置

- 主控端默认 8080，被占用自动顺延；网页顶部显示实际地址。
- 主控端 `data/host_config.json` 可改 `port`、仓库路径；被控端 `data/agent_config.json` 可手工指定主控端 `server`、`saveDir`。
- 被控端首次启动会自动挑一个**容量足够**的盘作为接收目录（要求该盘总容量 ≥ 20 GB 且剩余 ≥ 2 GB，避开「系统保留」这类几百 MB 的小分区）；想改位置用托盘菜单「设置接收目录」。
- 远程开机参考开源项目 UpSnap（seriousm4x/UpSnap）的做法：一次同时发往子网广播、单播与全局广播，端口 9 与 7 各一份，共 6 个目的地——只发全局广播在很多路由器上会被丢弃。
- 静默更新：主控端内置同版本被控端升级包，启动即自动发布并开启静默更新，所有被控端在下次心跳自动下载替换重启，离线电脑上线后自动补升，全程无需人工干预；侧栏「版本更新」页实时显示每台设备升级进度与百分比；传输中的设备会等当前文件传完再升级，避免打断。
- 飞牛 NAS 需放行 TCP 8080、UDP 8098/8099；端口若改，被控端发现的广播包会携带实际端口，无需改被控端。
- 跨网段无法自动发现时，右键被控端托盘「设置主控地址」直接填 `http://主控IP:8080`（Windows 主控填电脑 IP，NAS 主控填 NAS IP；立即生效并写入 `data/agent_config.json`）；也可用启动参数 `--server http://主控IP:8080` 或手工改该配置文件的 `server` 字段。

## 主要 HTTP 接口

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/state` | 设备、在线统计 `stats`、仓库、任务、历史、升级包 `release` 与记录 `upgrades` |
| GET | `/api/ping` | 主控发现应答（供被控端子网扫描确认服务与端口） |
| POST | `/api/sync` | 被控端心跳、领取任务与 `update` 升级指令、回报 `upg` 进度 |
| POST | `/api/distribute` / `/api/progress` / `/api/cancel` | 创建分发任务、回报进度、取消任务 |
| POST | `/api/upload` / `/api/refresh` / `/api/open_repo` | 上传仓库文件、刷新仓库、打开仓库目录 |
| GET | `/api/download` | 按 Range 下载任务文件（`?task=&i=`）或升级包（`?release=1`） |
| POST | `/api/release/upload` | 发布新版被控端 exe，自动计算 SHA-256 |
| POST | `/api/upgrade` | 创建远程升级批次（接口保留，网页界面已下线） |
| POST | `/api/upgrade/status` | 被控端或替换助手回报升级状态（接口保留） |
| GET | `/api/upgrade/verify` | 替换助手轮询新版本心跳（接口保留） |
| POST | `/api/upgrade/bootstrap` | 生成「升级引导包」（接口保留） |
| POST | `/api/clear_progress` / `/api/clear_history` / `/api/forget` / `/api/shutdown` | 清空进度、清空历史、移除离线设备、退出主控 |
| POST | `/api/wake` | 远程开机：向设备 MAC 发送 Wake-on-LAN 魔术包（`{aid}`），同时发往子网广播与单播共 6 个目的地 |
| POST | `/api/logs` / `/api/logs/clear` | 读取 / 清空主控端运行日志 |
| POST | `/api/silent` | 静默更新控制：`{action: on/off}`，开启后所有设备自动替换新版 |
| POST | `/api/power` | 远程关机 / 重启：下发指令，被控端下次心跳时执行（`{aid, action}`） |

## 安全

数据全程只在局域网内，不连外网。v1.2.0 起不再使用访问令牌，v1.3.0 起飞牛包也收敛为单一入口，鉴权模型简化为一条：

- **直连 TCP 端口**：`http://<NAS_IP>:8080` 与 Windows 主控端一样，**不做鉴权**，任何能访问该端口的设备都能下发文件。请只在可信内网使用，并用防火墙把 8080 限制到指定网段；Windows 端可用 `release/允许通过防火墙.bat` 放行规则并限定为「专用网络」。
- 被控端通道（心跳/进度/下载）同样不鉴权，以兼容旧版 exe。

exe 未做数字签名，首次运行 Windows SmartScreen 可能提示，选「更多信息 → 仍要运行」。若被控端搜不到主控端，按以下顺序排查：① 双击被控端托盘「查看运行日志」看 `data/agent.log` 中本机 IP、广播目标及三通道结果；② 右键被控端托盘「设置主控地址」填入主控网页实际地址（如 `http://192.168.1.6:8080`），可立即绕过自动发现；③ 右键以管理员身份运行 `release/允许通过防火墙.bat` 放行专用网络的 UDP 8098/8099 与 TCP 8080-8091；④ 确认两端在同一局域网（无线 AP 隔离、访客网络、不同 VLAN 会阻断广播与子网扫描）。请只使用官方发布的 exe，勿从不可信来源获取。

## 许可

见 [LICENSE](LICENSE)。
