# 巡检机器人平台（FastAPI + 控制进程 + 感知进程）

- **FastAPI 后端**（`app/`）：REST、WebSocket、鉴权与任务编排；
- **机器人运行时**（`app/robot_core/`）：robot-core 管控制，inspection-worker 管采集、模型和巡检；sync-agent 按需启用，通过 Unix Domain Socket 的 JSON Lines 契约通信；
- **Vue 前端契约**：统一响应封套、`X-Trace-Id`、错误码表、4 条 WebSocket 路径与消息格式。

## 运行架构

```text
Vue 工作台
  → FastAPI 后端（app/：REST / WebSocket / 鉴权 / 编排）
  → IPC（Unix Domain Socket，JSON Lines 一行一请求；客户端连接池复用；app/ipc）
  → robot-core（设备控制唯一写入者 / 租约 / 急停 / 状态缓存）
  → inspection-worker（相机与音频采集 / 模型复用 / 巡检 / 证据持久化）
       同时提供 inspection-worker.sock 与原 sensor-worker.sock
  → sync-agent（PostgreSQL outbox，按需启用）
  → PostgreSQL robot_platform + 本地媒体文件
      ↑ 控制与感知写入时 NOTIFY robot_events → 后端 LISTEN → WS 主题即时刷新
```

默认共三个常驻进程。原 sensor-worker / inference-worker CLI 保留供单独调试，勿与感知进程同时启动。部署见 [`deploy/README.md`](deploy/README.md)。

## 目录结构

```text
app/
  main.py                 FastAPI 装配（迁移检查 / 默认管理员 / 中间件 / 路由挂载 / 生命周期）
  api/
    router.py             /api/v1 汇总（auth 开放；其余挂 require_authentication）
    deps.py               依赖注入（网关 / 服务 / 数据库会话，进程内单例）
    validation.py         路径参数校验（非法格式 → 400）
    endpoints/            system auth robot control media inspection video workbench
    ws/                   hub.py 推送中枢 + routes.py 四个实时通道 + events.py PG 事件监听
  contracts/              【共享契约核，零依赖】errors（稳定错误码）+ wire（操作名与载荷模型）
  common/                 config / logging / exceptions（错误码表）/ responses（封套）/ middleware（X-Trace-Id）/ clock / dburl
  security/               JWT（登录/刷新/登出/me）与角色依赖（默认关闭）
  gateways/               机器人进程网关：base（错误映射+camelize）/ robot_core / sensor_worker / inspection_worker
  ipc/                    UDS JSON Lines 协议（JsonSocketClient 连接池 / JsonSocketServer 多请求复用）
  services/               robot / control / media / inspection（含检测分页）/ workbench（DB）
  schemas/                Pydantic 出入参（camelCase 线上契约）
  db/                     SQLAlchemy：database.py + models/ + crud/（workbench/users）
  migrations/             Alembic 迁移历史（API 与运行时共用）、部署角色授权
  robot_core/             机器人运行时域（独立进程代码）
    common contracts control devices navigation mission sensing
    inference inspection events storage sync diagnostics core
    common/camera_http.py 相机 HTTP 基建（控制与采集共用：认证 / 脱敏）
    processes/            robot_core / sensor_worker / inference_worker / inspection_worker / sync_agent
                          （inspection_worker 的任务引擎为 inspection_engine.py）
    cloud_agent/          云端接入进程（独立进程、共用本 venv；本地 UDS 控制面）
configs/                  base.yaml / dev.yaml（模拟，本机 PostgreSQL）/ hardware.yaml（生产 PG+硬件）
models/hs_detect/weights/ 热应激检测模型（best.pt，sha256 已配置）
tests/                    backend（后端接口/契约/WS/鉴权）+ cloud_agent（协议/沙箱/上传/控制面）+ robot_core
deploy/                   本地启动脚本 + robot.env.example（开发期不涉及系统托管）
```

分层与依赖规则：`api → services → gateways → ipc →（UDS）→ robot_core 进程`；
`api/services` 不得直接 import `robot_core` 内部实现；`db/crud` 只写后端自有表（`ui_*`、`users`）。
唯一例外是 `app/contracts`——双端共用的零依赖契约核，两侧都可 import（见「契约核」）。

## 快速开始

```bash
uv sync                        # 全量依赖（一条命令装齐，含 torch / opencv / 串口）
uv run fastapi dev             # 开发服务器 http://127.0.0.1:8000（需先启动控制与感知进程）
uv run pytest                  # 全量测试

# 生产形态（端口 8100）
uv run python -m uvicorn app.main:app --host 0.0.0.0 --port 8100

# 模拟配置 + 本机 PostgreSQL（Linux/macOS 才有 UDS）
uv run python -m app.robot_core.storage.migrate --config configs/dev.yaml upgrade
uv run python -m app.robot_core.processes.robot_core --config configs/dev.yaml --check
```

**约定：所有命令从项目根目录（本目录）运行**，`data/`、`run/` 相对路径按此解析。

数据库为 PostgreSQL：后端读 `ROBOT_DATABASE_URL`，测试读 `ROBOT_TEST_DATABASE_URL`（见「数据库」「测试」）。

## 契约与错误码

- 统一封套：`{code, message, data, traceId, timestamp}`（成功 `code=OK`），`X-Trace-Id` 请求/响应透传；
- 错误码 → HTTP 状态映射：`CORE_UNAVAILABLE→503`、`CORE_REJECTED→409`、
  `INVALID_DEVICE_ID→409`、`SENSOR_UNAVAILABLE→503`、`CAMERA_CAPTURE_ERROR/AUDIO_CAPTURE_ERROR→409`、
  `NOT_FOUND（兼容旧 KeyError/FileNotFoundError）→404`、`INVALID_REQUEST→400`、
  `VALIDATION_ERROR/INVALID_JSON→400`、`INTERNAL_ERROR→500`；
- 设备命令的拒绝语义分两级，前端据此决定能否重试：
  `rejected→409 COMMAND_REJECTED`（设备动作未发生，可刷新租约后重试一次）、
  `failed→500 COMMAND_FAILED`（已下发但失败，可能部分生效，禁止重放）；
  命令时间戳由服务端盖章（`ROBOT_COMMAND_TTL_MS`，默认 5s），不采信浏览器时钟；
- 急停是**锁存**语义：`POST /emergency-stop` 之后必须 `POST /control/emergency-reset`
  才能恢复升降/底盘（云台是唯一豁免设备），否则一直以 `emergency_active` 拒绝；
- 工作台接口返回自由 JSON：`/tasks`、`/task-templates`、`/runs`、`/alerts`、
  `/config?configType=`、`/map/stations`、`/cam/presets`（优先读相机，`source` 标明来源）、
  `/lift/state`（数据持久化于 PostgreSQL）；
- WebSocket：`/ws/state`、`/ws/environment`、`/ws/inspections/{taskRunId}`，
  消息 `{"type","data","timestamp"}`，非法 ID 以 1007 关闭；鉴权开启时需携带访问令牌
  （查询参数 `accessToken` 或 `Authorization: Bearer`），缺失/非法以 1008 关闭。

## 契约核（app/contracts/）

跨进程契约的单一事实来源，**必须保持零依赖**（不得 import `app.*` 其他子包）：

- `IpcErrorCode` + `ipc_error_code()`：稳定错误码，替代历史上「异常类名即错误码」的透传
  （`KeyError → NOT_FOUND`、`ValueError/TypeError → INVALID_REQUEST`，未归类 → `INTERNAL_ERROR`）；
  消费侧 `is_not_found_code()` 同时接受旧类名，滚动升级期间新旧混布安全；
- `Op` / `Channels` / `EventTopic`：operation 名、NOTIFY 通道名、事件主题常量；
- `CommandWire` / `LeaseAcquireWire` / `LeaseReleaseWire` / `EmergencyStopWire`：
  控制域 IPC 载荷模型。后端用 `to_payload()` 组装、robot_core 用 `from_mapping()` 解析，
  字段拼写错误在解析时抛 `WireError`（→ 400），而非深层随机 KeyError。

## 实时推送与 IPC

- **IPC 连接池**：`JsonSocketClient` 复用 UDS 连接（池上限 8），连接/写/读全链路超时；
  遇陈旧连接（旧版对端响应一次即关闭）自动丢弃并重试一次；服务端单连接内循环处理多个请求，
  并有并发上限（64）与请求/响应大小上限。应用关闭时经 `gateway.aclose()` 释放池。
- **WS 推送中枢**（`api/ws/`）：同一主题共享一次快照 IPC，按 cameraId 隔离视频订阅；
  每个订阅者独立发送，队列只保留最新消息，慢客户端不会拖住其他客户端。
- **巡检视频**：每路两条独立 RTSP 连接；主码流只转封装成该路自己的 MKV，子码流送浏览器预览，解码帧用最新槽位限频送推理。
  inspection-worker.sock.video 为私有二进制 IPC，API 鉴权后代理到 /ws/inspections/{taskRunId}/cameras/{cameraId}。
  浏览器侧用 WebCodecs 硬解；逐帧证据图片不落盘，历史磁盘文件不会自动删除。
- **事件驱动**：控制与感知进程在设备状态采样、命令完成、逐帧推理落库时于事务内
  `NOTIFY robot_events`（见 `storage/database.py`），后端 `PgEventListener`
  LISTEN 后唤醒对应主题立即刷新（带防抖与最小刷新间隔）；500ms 周期作为兜底，
  数据库不可用或 `ROBOT_WS_EVENT_LISTENER_ENABLED=false` 时自动降级为纯周期推送。

## 鉴权（security/）

默认 `ROBOT_AUTH_ENABLED=false`。开启后 `/api/v1/**`（除 `/auth/*`）要求
`Authorization: Bearer <accessToken>`；`/healthz`、`/readyz`、`/version` 保持公开。
端点：`POST /api/v1/auth/login|refresh|logout`、`GET /api/v1/users/me`；
角色权限工厂 `require_roles(...)` 可挂到需细粒度授权的路由。详见 `deploy/README.md`。

## 数据库

仅支持 PostgreSQL；三个进程共用 `robot_platform` 库，可分别配置受限账号。

| 表 | 写入方 |
|---|---|
| `ui_*` 工作台、`users`、`refresh_tokens` | 后端（crud 显式提交） |
| `commands` / `control_leases` / 设备状态 | robot-core |
| `inspection_runs` / `inference_runs` / `media_assets` / `inference_detections` | 感知进程 |
| `events` / `outbox` | 各生产者与业务变更同事务写入；sync-agent 负责投递 |

后端检测分页读取 `v_inference_run_results`、`v_inference_detections` 视图；
每页固定最多三次查询，不随检测数量增加。数据库故障返回原错误封套，未初始化开发库保留空页兼容行为。

DSN：后端 `ROBOT_DATABASE_URL`；控制、感知、同步分别支持
`ROBOT_CORE_DATABASE_URL`、`ROBOT_PERCEPTION_DATABASE_URL`、`ROBOT_SYNC_DATABASE_URL`，
未设置则沿用 YAML 的 `storage.database_url`。迁移命令支持 `ROBOT_MIGRATION_DATABASE_URL`。

表结构唯一来源为 `app/migrations`；兼容旧 v1–v7 数据库，当前版本 8。
`storage/schema.sql` 与迁移中的初始 SQL 均为 v7 基线，不能作为当前建库入口。
开发默认自动迁移；生产设置 `ROBOT_AUTO_MIGRATE=false`，部署时单独执行 `upgrade`，
应用只检查版本。`check` / `--check` 不执行数据库迁移。迁移与最小权限配置见部署说明。

急停先向运动和升降设备并发发送停止，数据库审计在后台补写；数据库故障时本地审计文件保留供重放。
健康与状态读取缓存。巡检生命周期由感知进程统一持久化，重启将中断任务标记为原有 `failed` 状态，保留进度；
工作台只在设备确认成功后更新状态。任务并不自动续跑。

## 模型与推理

`configs/*.yaml` 的 `models` 段是一张**模型表**：每个条目一个模型，`enabled` 控制是否装载，
`default_capability` 决定任务不指定能力时用哪个。装配层按表遍历，加模型只改 YAML、不改代码。

`configs/hardware.yaml` 当前装载两个：

| 模型 | 能力名 | 权重（不在 git） | 输入 | 类别 |
| --- | --- | --- | --- | --- |
| `heat_stress` | `heat_stress_detection` | `models/hs_detect/weights/best.pt` | 640 | 热应激 |
| `chicken_head` | `chicken_head_detection` | `models/chicken_head/weights/ChicHead-n-best.pt` | 640 | `head` |

- 权重不进仓库（`*.pt` / `*.onnx` 均已忽略）。部署时单独拷贝，`sha256` 与配置一致才会装载。
- **单个模型失败不拖垮整机**：权重缺失、哈希不符、格式写错只让该能力不可用，其余模型照常服务。
  `inference-worker --check` 输出里的 `models` / `readyCapabilities` / `failedModels` 会如实列出；
  `/health` 的 `state` 会变成 `degraded`。
- 任务按能力选模型：`POST /inspections` 传 `capability`，不传则用 `default_capability`。
  前端「智能检测」「手动采集」的模型下拉读 `GET /api/v1/config?configType=inspection` 的 `models`。
- 能力确实没装载时，任务在启动阶段就失败并给出「模型能力未启用：xxx（已装载：…）」，
  不会跑成 0 检出。唯一例外是只装了测试替身的模拟环境，会降级到替身跑完（保留旧行为）。
- 格式：当前都是 `.pt`（torch + ultralytics）。`format: onnx` 已预留，切换只需改
  `path` + `sha256` + `format: onnx` 并安装 `onnxruntime`，前端与数据库不用动。
- 多模型共用进程级 torch 线程池：各模型的 `cpu_threads` **建议保持一致**，否则每次推理
  会互相覆盖线程数（配置里现在都是 4；上限仍是「逻辑核数 - 2」）。

## 部署

开发期的启动/停止/检查见 [`deploy/README.md`](deploy/README.md)（只在项目目录内，
不写 `/etc`、不使用 systemd）。服务托管方式等进入部署阶段再定。

### 前后端同机部署（要求）

**本后端应与前端（`frontend/`，Vue 工作台）部署在同一台主机上。** 


### 云端接入（cloud-agent）

云端已从独立项目 `robot-monitor` 并入 `tingfeng` 平台（多租户、平台账号体系）。
cloud-agent 的协议帧、命令集、状态字段都不变，变的只有地址与注册参数：

| 用途 | 平台端点 |
| --- | --- |
| 健康检查（取 `instance_id`） | `GET /api/inspection-robot/health` |
| 注册 / 自助轮换 | `POST /internal/inspection-robot/enroll` |
| 轮询审批、领取凭据 | `GET /internal/inspection-robot/enroll/{pending_id}` |
| 上传状态 | `GET /internal/inspection-robot/uploads/{code}/status` |
| 上传分片 / 完成 | `PUT /internal/inspection-robot/uploads/{code}/chunks/{n}`、`POST .../complete` |
| 事件批量上报 | `POST /internal/inspection-robot/events` |
| 快照回传 | `POST /internal/inspection-robot/snapshot/{command_id}` |
| 控制通道 / 媒体上行 | `WS /ws/inspection-robot/agent`、`/ws/inspection-robot/agent/media` |

配置项（优先级：命令行 > 环境变量 > TOML > 默认值）：

- `server`（`--server` / `ROBOT_CLOUD_AGENT_SERVER`）：HTTP 根，例如 `https://域名`；
- `tenant_code`（`--tenant-code` / `ROBOT_CLOUD_AGENT_TENANT_CODE`）：**企业编号**，
  平台登录时也用它；注册与轮换都必须带，为空会在发请求前被本地拦下；
- `ws_base`（`--ws-base` / `ROBOT_CLOUD_AGENT_WS_BASE`）：WS 根，留空即与 `server`
  同源同前缀；只有 HTTP 与 WS 前缀不同（例如 `/internal/` 与 `/ws/` 分开）时才要填。

```bash
.venv/bin/python -m app.cloud_agent --server https://inspection.example.com --tenant-code acme
```

## 边界与后续

- 旧工程的 robot-api 过渡进程与 Flask legacy 兼容层不在本仓库范围（对外 API 由本后端承担）；
- 实车能力（硬件协议验收、HIL、真实模型验收、云同步）按里程碑 M2-M6 推进。

## 测试

测试运行在 PostgreSQL 测试库上（`ROBOT_TEST_DATABASE_URL`，默认 `…/robot_platform_test`，
每个用例重建 schema 隔离；数据库不可用时跳过依赖数据库的用例）。
标记 `@pytest.mark.no_database` 的纯单元用例（契约核 / WS 中枢 / IPC 帧协议）不依赖数据库，
在任意机器上都会执行（UDS 用例在非 POSIX 平台跳过）。

```bash
uv run pytest                    # 全部（robot_core 用例 + 后端用例）
uv run pytest tests/backend -v   # 后端接口/契约/WS/鉴权
uv run pytest tests/robot_core   # 机器人内核（租约/安全/存储/巡检/同步）
```

`tests/cloud_agent` 的协议契约直接读平台仓库
`tingfeng/contracts/inspection-robot/protocol-frames.json`（可用 `INSPECTION_ROBOT_CONTRACT_FILE`
指到别处），并逐字节比对平台侧 `protocol.py`（可用 `INSPECTION_ROBOT_PROTOCOL` 覆盖）。
平台仓库不在同级目录时这两处会显式 skip 并打印原因，不会静默跳过。

覆盖：封套与 TraceId、网关全接口、命令幂等与急停副作用、检测分页（真实 PostgreSQL 联调）、
工作台 CRUD 与版本冲突、鉴权全流程、WebSocket 四通道与非法 ID、UDS 协议（Linux）、
租约冲突/命令过期/运动限制等内核契约；新增覆盖 IPC 连接复用与陈旧连接重试、
契约核字段往返、WS 主题扇出/事件唤醒/防抖/失败容错。

### 球形摄像头实时预览与录像

后端 web 进程使用一路 RTSP，同时向浏览器推送 Annex-B 码流，并按需原样转封装为 MKV；不重编码。此次只实现预览与录像，既有实时检测配置默认关闭。原有云台与预置点接口继续独立工作。

在 `robot.env` 配置 `ROBOT_CAMERA_STREAM_URL=rtsp://<user>:<encoded-password>@<host>:554/Streaming/Channels/102`，建议子码流使用 H.264。浏览器低延迟预览需要 Chrome / Edge，并通过 HTTPS 或 localhost 访问；不具备解码条件时显示已鉴权的 JPEG 快照预览。

录像在页面手动开始/停止，保存到 `ROBOT_CAMERA_RECORDINGS_DIR`（默认 `data/camera-recordings`，相对于后端工作目录）。起录等待关键帧，停止时排空队列并关闭容器；离开页面仍继续录制。RTSP 断线时结束当前文件，重连后从关键帧另开文件。写盘错误或队列积压时停止录像并报告错误，避免静默丢失参考帧。

接口（沿用 `/api/v1` 统一鉴权）：
- `GET /api/v1/cameras`：相机目录（见下节），前端据此渲染通道。
- `GET /api/v1/cam/stream/status`：连接诊断及 `recording` 状态。
- `GET /api/v1/cam/recordings`：文件列表，`active` 标识正在写入的文件。
- `POST /api/v1/cam/recordings`：`{"action":"start"}` 或 `{"action":"stop"}`。
- `GET /api/v1/cam/recordings/{name}`：下载已收尾的 MKV。
- `DELETE /api/v1/cam/recordings/{name}`：删除已收尾的 MKV。
- 以上 `/cam/*` 接口均接受可选 `cameraId`（缺省为球形摄像头），非球形或未配置的编号返回可读错误。

正在写入的文件禁止下载和删除。文件持续录制到手动停止或连接中断，请按需维护录像目录的可用空间。

无实机回归：`uv run pytest tests/backend/test_camera_stream.py tests/backend/test_camera_recording.py`。测试通过本地生成的 H.264 编码数据验证 MKV 落盘、解码回读和时间间隔，并覆盖启停、断线分段、写盘异常和文件接口；摄像头实机延迟与兼容性仍需现场验收。

### 相机编号与相机目录

一套相机在三层各有名字，这里统一为**相机编号（cameraId）**：

| 层 | 球形摄像头 | 多路抓图相机 |
| --- | --- | --- |
| robot-core 控制设备（`deviceId`） | `camera` | 不参与（不可控制） |
| sensor-worker 采集 provider | `camera` | `cam01`…`cam08` |
| 相机编号（`cameraId`） | `devices.camera.camera_id`（示例 `VAR-1`，缺省 `cam01`） | `devices.cameras.items[].id` |

- `GET /api/v1/cameras` 返回 `{source, cameras:[{id, deviceId, kind: ptz|inspection, label, enabled, host}]}`，`source` 为 `settings` 表示没有读平台 YAML（开发态），此时只有球形一条；
- 配置加载期校验编号**非空、唯一、字符集合规**（`[A-Za-z0-9._-]{1,64}`）。重复编号会让 sensor-worker 的 provider 字典静默覆盖成一路，因此直接以 `ConfigurationError` 启动失败；
- `POST /api/v1/media/captures` 的 `deviceId` 语义为相机编号：可传 `camera`（球形设备名，兼容旧调用）、球形编号 `VAR-1`、多路编号 `cam01`…；服务端统一映射到 provider key。未知或已禁用的编号返回中文可读错误；
- 巡检 / 视频流启动时按目录校验 `cameraIds`，未配置的编号、`mode=eight` 但已启用相机不足 8 路都会在 API 层给出中文提示（未配置平台 YAML 时不做此校验，交给 inspection-worker 兜底）。


## 多路实时检测与任务文件夹

检测页面填写任务名并选择 1–8 路摄像头；停止任务时等待录像和 JSON 写盘完成。
硬件配置中 cam01–cam08 对应 192.168.136.11–14、192.168.136.21–24，RTSP 地址为
主码流 rtsp://用户:密码@IP:554/avstream/channel=1/stream=0.sdp 用于录像，
子码流 rtsp://用户:密码@IP:554/avstream/channel=1/stream=1.sdp 用于实时预览和检测。
每路相机两条独立 RTSP/TCP 连接（8 路共 16 条）；主码流不解码、不转码、不绘框。
`devices.cameras.items[].path` 为主码流，`detection_path` 为子码流；球形相机对应 101 / 102。
已知 avstream 主码流缺省可推导 stream=1，其它厂商必须配置独立 detection_path，不能回退到主码流检测。
账号可由 INSPECTION_CAMERA_USERNAME / INSPECTION_CAMERA_PASSWORD 覆盖。

结果根目录固定为后端项目的 data/cams，不接受前端提供路径。每次任务创建
YYYY.MM.DD.HHMMSS.ffffff-任务名/（Asia/Shanghai 时间，非法文件名字符替换为下划线），
任务下**每个摄像头一个子目录**，各路的录像与检测记录互不影响：

- `<cameraId>/video.mkv`：该路主码流原始视频转封装，单文件单轨，轨道 title 为 cameraId，可直接播放不需要选轨。
- `<cameraId>/inspection.json`：该路的 metadata 和完整 records（运行期只有 metadata + `records_total` + `records_complete=false`，
  记录在 `<cameraId>/.inspection.records` 只追加；任务结束后合并为完整 `records` 并置 `records_complete=true`）。
  每条记录包含 camera_id、src_pts（子码流原始 PTS，毫秒）、video_pts（录像位置估计，毫秒）、session（录像会话）、
  detection_session（子码流会话）、检测框及模型信息。
  `video_time_basis=host_arrival_estimate` 明确表示按主机单调到达时钟关联，两条码流的源 PTS 不作相减；网络抖动、编码缓存会产生偏差，不保证逐帧同步。
  主码流尚未就绪、断线或时间锚点过旧时 video_pts/session 为 null，仍保留子码流检测结果。
  检测框 bbox_xyxy 使用子码流像素坐标，w/h 为子码流实际尺寸，recording_size 为主码流实际尺寸。
  同视野时可按尺寸比例映射；如果相机对子码流裁剪，必须另做标定，不能直接拉伸坐标。

任务状态里的 `camera_files` 给出每路的 `video`/`records` 相对路径与该路写入的包数；
`GET /inspections/{taskRunId}/detections?cameraId=cam01` 只读该路，缺省 `cameraId` 则按相机顺序合并后统一分页。

CPU 调度按**路数分档**：`inspection.profiles` 是一张上限表，实际路数落在哪一档就用哪一档，
`inspection.capture_fps` 是表缺失时的兜底值。默认三档：

| 路数 | 每路检测 | 总推理量 |
| --- | --- | --- |
| 1 | 5 fps | 5 次/秒 |
| 2–4 | 2 fps | 4–8 次/秒 |
| 5–8 | 1 fps | 5–8 次/秒 |

检测在 BGR 转换前限频，每路只存最新一帧、不追赶旧帧；
每轮把**到期相机的最新帧合并成一次模型调用**（`inspection.inference_batch_size`，默认 4，1 表示关闭批量），
到期路按**「等得最久优先」**进批次：推理慢于节拍时各路轮流被服务，不会出现只有前几路出结果、其余路已检测恒为 0。
`HeatStressAdapter.predict_batch` 走 Ultralytics 的 `source=[...]`；适配器不支持批量时自动退化为逐帧。
`max_frame_age_seconds` 默认 1 秒，过旧帧直接丢弃；子码流仍完整解码以维持 H.264/H.265 参考帧，不能随机丢压缩包。
`decode_threads` 默认每路 1 个解码线程；`models.heat_stress.cpu_threads` 默认 4，且不超过可用逻辑 CPU 数减 2（最少 1），OpenCV 使用 1 个线程。
passthrough 模式仅录像和子码流预览，不解码/推理，records 为空。
档位是上限而不是保证：负载高时实际检测率会自然降低；录像始终按主码流源帧率全帧转封装，预览按子码流源帧率绘制，都不受档位影响。
服务端逐帧转发：H.264/H.265 的 P 帧依赖前序帧，中途丢帧会让参考链断裂、画面花屏到下一个关键帧，
真正的解码负载只能靠相机端降低子码流分辨率/帧率来减。
无订阅者时拉流线程不拼包（帧头 + 载荷拼接跳过），省掉无人观看时的纯拷贝。
`models.heat_stress.device`（hardware.yaml 里为 `${MODEL_DEVICE:-cpu}`）配置为非 CPU 时，加载模型前会自检
`torch.cuda.is_available()` 与可见 GPU 数量，不满足直接报错退出，不会静默回落到 CPU 慢跑。
建议在相机端将子码流设为 H.264、640×360 或 640×480、10–15 fps、约 1 秒一个关键帧，并用实际目标验证检测召回率；主码流可保持 25 fps。
降低子码流分辨率能降低解码/转换成本，但模型 imgsz 仍为 640，模型本身的计算量不会因此同比下降。
部署后按 1/2/4/8 路检查 CPU、实际检测率、主码流录像时长/帧数、磁盘及网络吞吐；状态 camera_stats 提供分路收包、解码、处理、覆盖和过期帧计数，
前端「每路状态」面板直接展示这些数字（含 camera_disabled 的停用原因）。

记录写入是**只追加**的：运行期记录写入 `.inspection.records`（JSON Lines，1 秒 flush），
`inspection.json` 每 5 秒只原子重写元数据与计数（`records_total`/`records_complete`，运行期 `records` 恒为空），
收尾时按顺序合并成完整 `records` 并删除日志；写入量只与记录数成正比，与任务时长无关。
`GET /inspections/{taskRunId}/detections` 对两种形态都做流式分页，内存占用与文件大小无关。
断线后等待关键帧并在统一时间轴继续录像。编码参数变化、写盘积压（recorder/output 队列满或收尾超时）会把任务标记为失败。
**单路故障只停该路**：某路主/子码流启动超时（默认 30 秒）、断流超过 `stream_stall_timeout_seconds`（默认 15 秒）
或连续 3 次推理失败时，只把该路放进 `camera_disabled`，其余各路的检测与录像不受影响；
码流恢复后该路自动回到检测、预览与录像。只有全部路都不可用才失败：
从未有一路就绪则立即失败，运行中全部掉线则给 `camera_all_failed_grace_seconds`（默认 60 秒，0 表示立即）的宽限期。

“打开检测结果”调用 POST /api/v1/inspections/{taskRunId}/open，在后端所在主机的系统文件管理器中直接打开本次任务目录，与球形摄像页面共用目录打开实现。接口只接收任务编号，目录从任务状态解析并限定在 data/cams 下。
后端无桌面会话或文件管理器不可用时，前端尝试本机打开并复制目录路径；远程浏览器无法直接打开机器人上的本地路径。已移除文件列表弹窗和巡检文件下载接口。WebCodecs 预览需要 HTTPS 或 localhost。

**非安全上下文（局域网 http，HTTPS/localhost 之外）无法使用 WebCodecs**：预览 WS 此时会在连接前被前端
判定为不可用，页面显示具体原因（`useCameraStream` 的 `blockReason`），不会产生画面。预览 WS 异常关闭时，
服务端先推一条 `{"t":"error","code":"preview_unavailable","reason":...}` 再关闭连接，页面据此显示原因并停止重连。

`/ws/inspections/{taskRunId}` 推任务状态（含 camera_stats），前端运行期订阅它、仅在连不上时退回 2 秒轮询。
恢复检查点单独位于 data/inspection-state，前后端与 inspection-worker 需一起部署。
