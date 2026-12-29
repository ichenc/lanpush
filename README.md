# LANPush

局域网一对多文件分发工具：一个主控端，一次操作，把文件或整个文件夹自动推到多台电脑的指定目录，无人值守、断点续传。

**主控端支持两种形态：Windows 免安装 exe，或飞牛 NAS 原生应用（FPK）。** 界面同为浏览器网页，被控端统一为 Windows 后台静默 exe，只主动连接主控端，**不需要开放防火墙、不需要配 IP**，局域网内自动发现。

| 形态 | 主控端运行位置 | 适合场景 | 被控端 |
|---|---|---|---|
| Windows exe | 任意 Windows 电脑，`bin/LANPush-Host.exe` 双击即用 | 临时分发、已有常开电脑 | `LANPush-Agent.exe` |
| 飞牛 NAS FPK | 飞牛 NAS 应用中心安装，7×24 常驻 | 长期无人值守、文件仓库上 NAS、手机/任意终端访问 | `LANPush-Agent.exe`（不变） |

## 特性

- **一屏分发工作台**：「新建分发」把待分发内容、接收设备、分发选项、实时进度排在一屏内，无需滚动即可开始分发；按 Apple HIG 设计，支持浅色 / 深色 / 自动外观与字号档
- **一对多群发**：勾选多台设备一次下发，每台独立进度条
- **零配置被控端**：三通道自动发现（收主控 UDP 广播 + 主动询问 + 本网段 HTTP `/api/ping` 扫描），不依赖主控自报 IP，多网卡 / 防火墙拦截广播 / AP 隔离环境也能连上；托盘可一键重新发现或直接设置主控地址
- **系统托盘**：两端常驻任务栏托盘，右键打开控制台 / 重新发现 / 设置主控地址 / 查看日志 / 退出，双击快捷操作；被控端防重复启动，双开不会出现两个托盘
- **在线率与最后在线**（F16）：主控制台显示在线率，设备清单展示在线/总数、最近心跳、低磁盘空间与长期离线提醒；设备列表支持按「全部 / 在线 / 待升级」筛选与名称/IP 搜索
- **远程升级被控端**（F19）：主控端上传新版 `LANPush-Agent.exe` 后自动计算 SHA-256，支持仅待升级 / 全部 / 手动勾选与 20% / 50% / 全量灰度推送；离线设备上线后自动补发，失败自动回滚旧版；低于 v1.0.3 的旧被控端会被标记为「版本过低」并可一键生成「升级引导包」人工迁移一次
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

1. 把 `bin/LANPush-Host.exe` 放到主控电脑，双击运行（首次弹防火墙时选「专用网络」并允许）。主控端与被控端均有单实例保护，重复双击只会打开已有控制台，不会多出托盘图标。
2. 打开页面顶部显示的地址（默认 `http://127.0.0.1:8080`），点「打开文件夹」，把要发的文件或文件夹放进弹出的 `待分发` 目录。侧边栏「仓库地址」指向 GitHub 仓库 `https://github.com/ichenc/lanpush`，点击打开项目页，右侧小图标可复制地址。

### 方式 B：飞牛 NAS 主控（FPK 原生应用）

1. 在飞牛 NAS「应用中心 → 安装 FPK」导入 `LANPush.fpk`（选择要存放的卷，如 `/vol1`）；也可用 `fnos-cli app install-fpk LANPush.fpk --volume-id <卷ID> --yes` 安装。
2. 安装后应用自动启动，在应用详情页打开控制台，或浏览器访问 `http://<NAS_IP>:8080`（以应用详情页显示的实际端口为准）。
3. 在 NAS「文件管理」或 SMB 中打开应用数据目录下的 `待分发` 文件夹，直接放文件即可，网页会自动刷新列表；`data/` 下保存配置、分发历史与远程升级包，随 NAS 存储池持久保存。
4. 飞牛「设置 → 安全 / 防火墙」放行 **TCP 8080、UDP 8098/8099**：TCP 供网页与被控端下载，UDP 供被控端自动发现。
5. 界面与 Windows 主控完全一致。NAS 主控没有 Windows 托盘与「打开本地文件夹」按钮，改用 NAS 文件管理放文件即可。

### 被控端（两种主控通用）

1. 把 `bin/` 里的 `LANPush-Agent.exe` 和 `安装_开机自动运行.bat` 拷到每台被控电脑（建议 `C:\LANPush` 这样的无空格路径），双击安装脚本。
2. 设备自动出现在网页列表 → 勾文件、勾设备 → 点「开始分发」（`⌘/Ctrl + Enter` 也可直接分发）。同网段自动发现；跨网段或 AP 隔离时，右键被控端托盘「设置主控地址」填 `http://<主控IP>:8080`（Windows 主控填电脑 IP，NAS 主控填 NAS IP）。
3. 后续要批量升级被控端：在「版本与升级」上传新版 exe，选择升级范围和灰度比例后推送，无需逐台拷盘。

> Windows 主控与飞牛 NAS 主控各自维护独立的 `data/`，同一局域网内建议只启用其中一个，避免设备心跳在两个主控间来回切换。

## 远程升级被控端（F19）

1. 用新版源码重新打包 `LANPush-Agent.exe`（版本号见源码 `VERSION`）。**发布时填写的版本号应与 exe 内部 `VERSION` 一致**，否则升级后设备回报的版本会低于发布版本号。
2. 主控网页 →「版本与升级」→ 点击左侧云上传图标选择新版 `LANPush-Agent.exe`（版本号默认从文件名识别，可手动修改）→ 点「发布新版本 exe」。主控把安装包保存到 `data/LANPush-Agent.exe`，并将版本号、大小、SHA-256 写入 `data/release.json`。
3. 选择升级范围（仅待升级 / 全部设备 / 手动勾选）与灰度策略（先升 20% / 50% / 一次性全部），点「推送升级」并确认。
4. 被控端在 `/api/sync` 心跳中收到 `update` 指令 → 断点续传下载新版到 `data/.update/` → 校验大小与 SHA-256 → 备份旧 exe 为 `.bak` → 拉起独立 PowerShell 替换助手 → 旧进程退出后覆盖 exe 并重启 → 新版本心跳回报成功。
5. 若 60 秒内没有收到新版本心跳，替换助手自动恢复 `.bak` 并重启旧版，避免设备失联；升级状态与失败原因可在「升级任务记录」查看。

说明与限制：
- Windows 不能覆盖正在运行的 exe，因此自替换必须在进程外完成；`data/` 下的机器 ID 与配置不会被覆盖。
- 离线设备在上线后的第一次心跳即会收到更新指令，主控重启后未完成批次也会恢复。
- 未签名的 exe 自替换可能被杀毒软件 / SmartScreen 拦截，企业环境请加白名单或使用数字签名。
- 直接 `python agent_main.py` 的源码运行模式不支持 exe 自替换，需要打包后的被控端。

### 旧版被控端（v1.0.3 之前）无法被远程升级

心跳下发 `update` 指令的能力是 **v1.0.3 才加入被控端**的。v1.0.1 / v1.0.2 的被控端只解析心跳里的 `server` 与 `tasks`，收到 `update` 也不会执行，升级任务会永远停在「等待中 0%」。

主控端现已能自动识别：推送时若设备版本低于 v1.0.3，该行直接标记为 **「版本过低」** 并说明原因，不再静默等待；「升级任务记录」与设备列表都会显示「需人工升级」徽标。

**一次性人工迁移（升级引导包）**：

1. 主控网页 →「版本与升级」→ 点「生成升级引导包」，主控在 `待分发/` 下生成 `升级引导包 vX.Y.Z/`，内含新版 `LANPush-Agent.exe` 与 `升级被控端.bat`。
2. 回到「新建分发」，把「升级引导包 vX.Y.Z」这个文件夹发给旧版设备（普通文件分发即可，v1.0.1 也能收）。
3. 在目标电脑上双击 `升级被控端.bat`，输入本机 `LANPush-Agent.exe` 所在目录（或直接回车用脚本所在目录），脚本会：停旧进程 → 备份为 `.bak` → 覆盖新 exe → 重启；失败自动回滚。
4. `data/` 目录不在替换范围内，**机器 ID 与接收目录配置保持不变**，设备仍是同一台。替换完成后该设备即可被主控端远程升级。

也可以手动把新版 exe 拷到旧被控端目录替换，但注意 Windows 无法覆盖运行中的 exe，必须先退出旧被控端（含托盘图标）。

## 目录结构

```
bin/                     免安装 exe 与被控端安装脚本（直接用这个）
  LANPush-Host.exe       主控端，双击运行
  LANPush-Agent.exe      被控端，后台静默运行
  安装_开机自动运行.bat
  卸载_取消自动运行.bat
  允许通过防火墙.bat     被控端搜不到主控端时，右键「以管理员身份运行」放行端口
  查看日志.bat
fnos/                    飞牛 NAS FPK 原生应用构建目录（产出 LANPush.fpk）
host_main.py             主控端源码（Python 3，同时支持 Windows 与 Linux/飞牛 NAS）
agent_main.py            被控端源码（Python 3，Windows）
tray.py                  系统托盘模块（纯 ctypes，无第三方依赖，仅 Windows 启用）
web/index.html           网页控制台源码
使用说明.md              完整部署与常见问题
data/                    运行时生成（主控与被控端各自目录）
  host_config.json / agent_config.json
  history.json           分发历史
  release.json / LANPush-Agent.exe   已发布的远程升级包
  upgrades.json          远程升级记录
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

打包时若 `--add-data` 用相对路径报错，把 `web` 换成其绝对路径即可。主控 web 资源改动后，**必须重新打包 `LANPush-Host.exe`**、并重建飞牛 FPK 包才会生效。

### 在飞牛 NAS 上运行 / 构建 FPK

主控端在 Linux（飞牛 NAS）下会自动跳过 Windows 托盘、防火墙和文件管理器相关逻辑，其余 HTTP 服务、三通道发现、分发、统计与远程升级逻辑与 Windows 版完全一致。可用环境变量指定持久目录：

| 变量 | 含义 | 默认值 |
|---|---|---|
| `LANPUSH_DATA` | 配置、历史、升级包目录 | `<程序目录>/data` |
| `LANPUSH_REPO` | 待分发文件仓库 | `<程序目录>/待分发` |
| `LANPUSH_PORT` | 主控监听端口 | `8080`（被占用自动顺延） |

直接运行：`LANPUSH_DATA=/vol1/1000/lanpush/data LANPUSH_REPO=/vol1/1000/lanpush/待分发 python3 host_main.py`

打包成飞牛原生应用：在 `fnos/` 目录执行构建脚本生成 `LANPush.fpk`，再在飞牛应用中心「安装 FPK」导入，或用 `fnos-cli app install-fpk LANPush.fpk --volume-id <卷ID> --yes`。FPK 使用宿主网络以保留 UDP 8099 / 8098 广播发现能力。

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
| POST | `/api/upgrade` | 创建远程升级批次（过旧设备会被标记 `unsupported` 并返回清单） |
| POST | `/api/upgrade/status` | 被控端或替换助手回报升级状态 |
| GET | `/api/upgrade/verify` | 替换助手轮询新版本是否已上报心跳（优先按 upgrade token 判定） |
| POST | `/api/upgrade/bootstrap` | 生成「升级引导包」（新版 exe + 一键替换 bat）到待分发目录 |
| POST | `/api/clear_progress` / `/api/clear_history` / `/api/shutdown` | 清空进度、清空历史、退出主控 |

## 安全

数据全程只在局域网内，不连外网。控制台**没有账号密码**，任何能访问 8080 端口的人都能下发文件或推送升级，请只部署在可信内网；多用户环境建议用防火墙把 8080 限制为指定的几台 IP。Windows 与飞牛 NAS 主控均适用此安全模型，NAS 上同样建议仅对内网网段开放端口。

exe 未做数字签名，首次运行 Windows SmartScreen 可能提示，选「更多信息 → 仍要运行」。若被控端搜不到主控端，按以下顺序排查：① 双击被控端托盘「查看运行日志」看 `data/agent.log` 中本机 IP、广播目标及三通道结果；② 右键被控端托盘「设置主控地址」填入主控网页实际地址（如 `http://192.168.1.6:8080`），可立即绕过自动发现；③ 右键以管理员身份运行 `bin/允许通过防火墙.bat` 放行专用网络的 UDP 8098/8099 与 TCP 8080-8091；④ 确认两端在同一局域网（无线 AP 隔离、访客网络、不同 VLAN 会阻断广播与子网扫描）。远程升级只接受由主控端发布并带 SHA-256 校验的 exe，请勿从不可信来源获取升级包。

## 许可

见 [LICENSE](LICENSE)。
