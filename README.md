# MiniCollection — 精简版微震数据采集程序

从 CollectionSystem 项目中提取核心功能逻辑，去掉复杂界面、多通道波形管理、用户管理、
CAN 管理、系统设置等模块，仅保留最小数据链路：

```
TcpConnection(每站) -> TcpDataManager(按包首时间排序分发)
    -> FrameParser(局域网/云端协议解析)
        -> MDataPickder(跨站同步对齐 -> STALTA算法 -> 事件mseed -> data/temp)
        -> MDataWriter(站0连续原始数据 -> data/bins)
MseedFileHandler: data/temp -> data/picker(有效事件) / data/invalid(无效)
HttpMgr: 计算窗口JSON上传(可配)
```

## 界面（Qt Widgets + 统一浅色样式）
- 样式集中在 `src/UiStyle.h`，设备端字号更大，参数表单为两列
- 表格：每站 连接状态 / 在线通道数 / GPS / 最近事件
- 同步状态行（等待数据 / 同步正常 / 同步异常 + 最大时间差）
- 站台1首个有效通道的 Z 轴实时调试波形（仅当前帧，不累积历史）
- 算法参数：tri_on / tri_off / nsta / nlta / detect_ch / qualified_ch /
  energy_thre / amp_thre / intrach / interch（写入 Config.ini [Para] 并即时生效）
- 滚动日志

## 构建
```
cmake -B build -G "Visual Studio 16 2019" -A Win32 ^
      -DCMAKE_PREFIX_PATH=C:/Qt/5.15.2/msvc2019
cmake --build build --config Release
```
产物：`MiniCollection.exe`（主程序）+ `MiniWatchdog.exe`（看门狗）。
部署时两者放在同一目录。依赖：Qt 5.15 (Core/Gui/Widgets/Network/Sql)、
libmseed（复用 `../thirdpartyLib/mseed`）。Windows 电池采集额外使用 Qt SerialPort；
EG628 Linux 使用 POSIX termios，不需要 Qt5SerialPort。

EG628 AArch64 的交叉编译、增量更新部署和 systemd 开机启动步骤见
[`docs/EG628-Linux部署操作手册.md`](docs/EG628-Linux部署操作手册.md)。

mseed 分片上传、断点续传、服务器部署和无重复消费接口见
[`docs/Mseed服务器部署与接口协议.md`](docs/Mseed服务器部署与接口协议.md)。

电池控制器 RS485（Modbus RTU）接入、寄存器说明和控制台显示见
[`docs/电池模块RS485接入说明.md`](docs/电池模块RS485接入说明.md)。

电量监控的接线、配置、日志、告警和日常操作见
[`docs/电量监控操作手册.md`](docs/电量监控操作手册.md)。

太阳能供电能力的实测评估、冬季续航核算、MPPT/扩容改造方案与极端天气处置预案见
[`docs/太阳能供电稳定性评估与改造方案.md`](docs/太阳能供电稳定性评估与改造方案.md)。

多项目（多控制台）隔离部署：每个项目在服务器上运行一个独立服务进程、使用独立数据目录和独立
上传/下载令牌；控制台和设备只连接自己项目的地址。用 `server/add-project.sh <项目名> <公网端口>`
一键新增项目，完整步骤见上述文档第十一节。

## 看门狗（MiniWatchdog）
从原项目 `src/watchdog` 移植，行为一致：
- 启动并守护同目录下的 `MiniCollection.exe`
- 进程**崩溃退出**(CrashExit)时自动重启：最多100次，间隔2秒，重启时带 `--restore-state`
- 可选 UDP 心跳检测（默认关闭，`setHeartbeatEnabled(true, 12345)` 开启）

## 参数初始化
启动时（界面创建之前）检查 `data/Config.ini` 的 `[Para]` 段，
缺失的项自动写入与原项目一致的默认值：
`tri_on=6, tri_off=2, nsta=50, nlta=500, detect_ch=4, qualified_ch=4,
energy_thre=0.25, amp_thre=0.25, intrach=100, interch=250, calc_win_len=2500`。
界面初始化时读取这些参数填入输入框，可修改后点"应用"即时生效到算法。

## 配置
- `data/Config.ini`
  - `[Sver1..N] IP/Port`：站点连接（或数据库 `tbl_station`，优先数据库）
  - `[Para]`：算法参数（也可在界面修改）
- 数据库 `data/weizhen.db`：站点/分量配置（`tbl_station` 等，启动时自动建表补齐）

## 与原项目的差异
- 无登录流程，程序启动即连接所有站点并开始采集
- 设备端显示站台1首个有效通道的 Z 轴当前帧波形（原始值、自动缩放），仅供调试；每帧替换，无历史缓存、上传或操作按钮，断线或 3 秒无数据后清空。使用 Qt 自带绘制，不引入 qcustomplot。
- 分量模式固定为"自动"（按数据帧内类型位解析单/三分量）
- 不含 CAN 管理、看门狗、备份机同步、用户/角色管理
