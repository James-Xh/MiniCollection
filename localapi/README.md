# EG628 本地数据服务（local_api）

给 Windows 使用端在网桥局域网内**主动拉取**事件 mseed、电池快照、通道/磁盘/内存状态。
只读 + ACK + 自动清理，不修改现有采集/上传逻辑。

## 1. 组成

```text
localapi/local_api.py                       本地 HTTP 服务（Python 标准库，无第三方依赖）
localapi/minicollection-local-api.service   systemd 单元
```

数据来源（只读）：

```text
/opt/MiniCollection/data/picker/*.mseed     事件文件（现有采集程序生成）
/opt/MiniCollection/data/status/battery.json 电池快照（现有程序每次轮询写入）
/opt/MiniCollection/data/status/stations.json 通道/站台状态（现有程序心跳写入）
/opt/MiniCollection/data/upload/*/done.txt   云端上传完成记录（判断能否删除）
```

## 2. 配置（`/opt/MiniCollection/data/Config.ini`）

```ini
[Cloud]
enabled=0            ; 1=上传云端；0=只本地运行（默认）

[LocalApi]
enabled=1
port=9100
token=请改成随机长字符串
deviceId=01
retentionHours=72    ; ACK 后至少保留多久再删
minFreePercent=10    ; 磁盘低于 10% 时提前清理已确认文件
```

`token` 为空时服务拒绝启动；Windows 端用同一个 token。

## 3. 安装

```bash
sudo install -m 755 local_api.py /opt/MiniCollection/local_api.py
sudo install -m 644 minicollection-local-api.service \
  /etc/systemd/system/minicollection-local-api.service

sudo systemctl daemon-reload
sudo systemctl enable --now minicollection-local-api
systemctl status minicollection-local-api --no-pager
```

防火墙（如果开了 ufw）：

```bash
sudo ufw allow 9100/tcp
```

## 4. 接口

所有数据接口都需要请求头 `X-Local-Token: <token>`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查（无需 token） |
| GET | `/api/manifest?since=&limit=&include_acked=1` | 待取文件清单（含 sha256、acked、cloud_uploaded） |
| GET | `/api/files/<name>` | 下载文件，支持 `Range` |
| POST | `/api/ack` | `{"files":["a.mseed"]}`，Windows 确认已收妥 |
| GET | `/api/battery/latest` | 电池最新快照（battery.json） |
| GET | `/api/status` | 通道、电池年龄、内存、磁盘、picker 统计、云端/ bins 开关 |

### 拉取顺序（Windows 端）

1. `GET /api/manifest`；
2. 对每个未取文件 `GET /api/files/<name>`，保存为 `.part`，完成后 `rename`；
3. `POST /api/ack` 确认；
4. 本地归档/入库后，删除本地临时文件。

## 5. 删除策略

`local_api` 每 60 秒清理一次 `picker`，**同时满足**才删除：

1. Windows 已 ACK；
2. 云端 `done.txt` 已记录（或 `[Cloud] enabled=0`）；
3. 文件年龄 ≥ `retentionHours`；
4. 文件年龄 ≥ 120 秒（避免删正在写的文件）。

磁盘低于 `minFreePercent` 时，优先删“已 ACK + 云端已完成”的最旧文件，直到高于阈值 +2%。

## 6. 验证

```bash
curl -s http://127.0.0.1:9100/api/health | python3 -m json.tool

TOKEN=$(sed -n 's/^token=//p' /opt/MiniCollection/data/Config.ini)
curl -s -H "X-Local-Token: $TOKEN" \
  http://127.0.0.1:9100/api/manifest | python3 -m json.tool

curl -s -H "X-Local-Token: $TOKEN" \
  http://127.0.0.1:9100/api/status | python3 -m json.tool
```

## 7. Windows 使用端配置

`MicroseismicMonitoringSystem/config/config.ini`（或运行目录下的 config.ini）：

```ini
[Eg628]
Enabled=1
BaseUrl=http://192.168.111.2:9100
Token=与 EG628 的 [LocalApi] token 一致
PollSec=5
FilePollSec=10
```

- mseed 会落到程序配置的“井上共享目录”（`aboveminefile`）；
- 电池每次刷新追加到 `logs/battery/YYYY-MM-DD.csv`；
- 状态栏显示电池、通道、磁盘、内存和链路 RTT；
- 下载成功后自动调用 `/api/ack`，EG628 才会按保留期清理。

## 8. 注意

- 服务只读 `picker`，删除只发生在 ACK + 云端已完成 + 保留期之后；
- 不改 `done.txt`/`progress.ini`；
- 不依赖 SMB，不需要 Windows 账号；
- `battery.json`/`stations.json` 由采集程序原子写入，服务只负责转发；
- 日志在 `/opt/MiniCollection/Log/local_api.log`。
