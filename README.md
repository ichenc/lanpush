# LANPush

局域网一对多文件分发工具：一个主控端，一次操作，把文件或整个文件夹自动推到多台电脑的指定目录，无人值守、断点续传。

**主控端支持两种形态：Windows 免安装 exe，或飞牛 NAS 原生应用（FPK）。** 界面同为浏览器网页，被控端统一为 Windows 后台静默 exe，只主动连接主控端，**不需要开放防火墙、不需要配 IP**，局域网内自动发现。

| 形态 | 主控端运行位置 | 适合场景 | 被控端 |
|---|---|---|---|
| Windows exe | 任意 Windows 电脑，`bin/LANPush-Host-<版本>.exe` 双击即用 | 临时分发、已有常开电脑 | `LANPush-Agent-<版本>.exe` |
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

1. 把 `bin/LANPush-Host-<版本>.exe` 放到主控电脑，双击运行（首次弹防火墙时选「专用网络」并允许）。主控端与被控端均有单实例保护，重复双击只会打开已有控制台，不会多出托盘图标。
2. 打开页面顶部显示的地址（默认 `http://127.0.0.1:8080`），点「打开文件夹」，把要发的文件或文件夹放进弹出的 `待分发` 目录。侧边栏「仓库地址」指向 GitHub 仓库 `https://github.com/ichenc/lanpush`，点击打开项目页，右侧小图标可复制地址。

### 方式 B：飞牛 NAS 主控（FPK 原生应用）

1. 在飞牛 NAS「应用中心 → 安装 FPK」导入 `lanpush-<版本>.fpk`（如 `lanpush-1.2.0.fpk`，选择要存放的卷，如 `/vol1`）；也可用 `fnos-cli app install-fpk lanpush-1.2.0.fpk --volume-id <卷ID> --yes` 安装。
2. 安装后应用自动启动，在应用详情页打开控制台，或浏览器访问 `http://<NAS_IP>:8080`（以应用详情页显示的实际端口为准）。
3. 在 NAS「文件管理」或 SMB 中打开共享目录 `lanpush/repo`（安装时自动创建），直接放文件即可，网页点「刷新」即能看到；`data/` 下保存配置与分发历史，随 NAS 存储池持久保存。
4. 飞牛「设置 → 安全 / 防火墙」放行 **TCP 8080、UDP 8098/8099**：TCP 供网页与被控端下载，UDP 供被控端自动发现。
5. 界面与 Windows 主控完全一致。NAS 主控没有 Windows 托盘与「打开本地文件夹」按钮，改用 NAS 文件管理放文件即可。

### 被控端（两种主控通用）

1. 把 `bin/` 里的 `LANPush-Agent-<版本>.exe` 和 `安装_开机自动运行.bat` 拷到每台被控电脑（建议 `C:\LANPush` 这样的无空格路径），双击安装脚本。
2. 设备自动出现在网页列表 → 勾文件、勾设备 → 点「开始分发」（`⌘/Ctrl + Enter` 也可直接分发）。同网段自动发现；跨网段或 AP 隔离时，右键被控端托盘「设置主控地址」填 `http://<主控IP>:8080`（Windows 主控填电脑 IP，NAS 主控填 NAS IP）。
3. 后续要批量升级被控端：在「版本与升级」上传新版 exe，选择升级范围和灰度比例后推送，无需逐台拷盘。

> Windows 主控与飞牛 NAS 主控各自维护独立的 `data/`，同一局域网内建议只启用其中一个，避免设备心跳在两个主控间来回切换。

## 被控端升级方式（手动）

v1.1.0 起，网页端的「版本与升级」模块已下线，不再提供在线灰度推送。升级被控端改为最朴素可靠的方式：

1. 用新版源码打包（`python build_win.py`），产物为 `bin/LANPush-Agent-<版本>.exe`。
2. 把新版 exe 放到被控端电脑，用普通「文件分发」把它推过去（这正是本工具的主功能）。
3. 被控端无法覆盖正在运行的自身 exe，因此先在托盘菜单点「退出被控端」，再覆盖 exe，然后重新运行（或重新安装开机自启）。
4. `data/` 目录不在替换范围内，**机器 ID 与接收目录配置保持不变**，设备仍是同一台。
5. exe 文件名带版本号，升级后新文件与旧文件同名不同名都可能存在：删掉旧版本文件后重新运行新版即可；被控端每次启动会自动把开机自启注册表项修正为当前 exe 路径，不会因为改名而失效。

> 历史说明：主控端接口层仍保留 `/api/upgrade*` 相关实现以便兼容旧被控端与外部脚本，但界面已不再暴露入口。

## 目录结构

```
bin/                     免安装 exe 与被控端安装脚本（直接用这个）
  LANPush-Host-<版本>.exe    主控端，双击运行
  LANPush-Agent-<版本>.exe   被控端，后台静默运行
  安装_开机自动运行.bat
  卸载_取消自动运行.bat
  允许通过防火墙.bat     被控端搜不到主控端时，右键「以管理员身份运行」放行端口
  查看日志.bat
fnos/                    飞牛 NAS FPK 原生应用构建目录（产出 lanpush-<版本>.fpk）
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
| `LANPUSH_GATEWAY` / `LANPUSH_SOCKET` | 统一网关模式与 Unix Socket 路径 | 关闭 |

直接运行：`LANPUSH_DATA=/vol1/1000/lanpush/data LANPUSH_REPO=/vol1/1000/lanpush/待分发 python3 host_main.py`

构建飞牛原生应用：`python fnos/build.py --package` 同步源码与图标并打包，产物名固定为 `lanpush-<版本>.fpk`（如 `lanpush-1.2.0.fpk`，上架需签名）。在飞牛应用中心「安装 FPK」导入，或用 `fnos-cli app install-fpk lanpush-1.2.0.fpk --volume-id <卷ID> --yes`。FPK 通过统一网关 `/app/lanpush` 提供控制台（Unix Socket `app.sock`），同时保留 TCP 端口供 Windows 被控端自动发现与下载；共享目录 `lanpush/repo` 可直接通过文件管理 / SMB 放文件。

## 端口与配置

- 主控端默认 8080，被占用自动顺延；网页顶部显示实际地址。
- 主控端 `data/host_config.json` 可改 `port`、仓库路径；被控端 `data/agent_config.json` 可手工指定主控端 `server`、`saveDir`。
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

## 安全

数据全程只在局域网内，不连外网。v1.2.0 起不再使用访问令牌，鉴权模型简化为两条：

- **飞牛 NAS 网关入口**：由 fnOS 自身的 NAS 登录态保护（网关校验会话后才转发到应用），未登录的会话打不开控制台。
- **直连 TCP 端口**：`http://<NAS_IP>:8080` 与 Windows 主控端一样，**不做鉴权**，任何能访问该端口的设备都能下发文件。请只在可信内网使用，并用防火墙把 8080 限制到指定网段；Windows 端可用 `bin/允许通过防火墙.bat` 放行规则并限定为「专用网络」。
- 被控端通道（心跳/进度/下载）同样不鉴权，以兼容旧版 exe。

exe 未做数字签名，首次运行 Windows SmartScreen 可能提示，选「更多信息 → 仍要运行」。若被控端搜不到主控端，按以下顺序排查：① 双击被控端托盘「查看运行日志」看 `data/agent.log` 中本机 IP、广播目标及三通道结果；② 右键被控端托盘「设置主控地址」填入主控网页实际地址（如 `http://192.168.1.6:8080`），可立即绕过自动发现；③ 右键以管理员身份运行 `bin/允许通过防火墙.bat` 放行专用网络的 UDP 8098/8099 与 TCP 8080-8091；④ 确认两端在同一局域网（无线 AP 隔离、访客网络、不同 VLAN 会阻断广播与子网扫描）。请只使用官方发布的 exe，勿从不可信来源获取。

## 许可

见 [LICENSE](LICENSE)。
