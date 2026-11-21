# 鸡头检测模型接入方案（ChicHead，先 PT 后 ONNX）

> 目标读者：后续动这块代码的人。
> 结论先行：**架构不用重写，卡点只有两个**——装配层是单模型硬编码、能力名写死。
> 把这两处改掉，鸡头模型就是 `models` 配置里多出来的一段，前端按能力名选择即可。

---

## 1. 范围

| 项 | 本次做 | 不做 |
| --- | --- | --- |
| 模型 | 接入 `ChicHead-n-best.pt`，与现有热应激模型**并存** | 接 `-m` 版本（体积 40 MB，待需要更高精度再议） |
| 前端 | 「模型检测」开关改成「检测模型」下拉（关闭 / 热应激 / 鸡头），运行环境页列出全部已装载模型 | 检测结果按类别统计的新视图 |
| 格式 | 只跑 `.pt` | `.onnx` 只做**预留**（配置 `format` 字段 + 可选依赖组），不在本次切 |
| 数据 | 不改表、不改迁移 | 头数时间序列、区域归属分析（属二期业务指标） |

---

## 2. 模型文件核验（读文件得出的，不是猜的）

| 项 | 值 |
| --- | --- |
| 架构 | Ultralytics **YOLO11n**，`task=detect`，训练目录 `runs/yolo11n_scratch` |
| 类别 | **仅 1 类**：`{0: 'head'}` |
| 输入 / 输出 | `1×3×640×640` → `[1, 5, 8400]`（4 框 + 1 类，**未内嵌 NMS**） |
| 导出 | opset 17、fp32 |
| 指标 | mAP50 **0.987**，mAP50-95 **0.469**（框贴不紧，小目标典型现象） |
| 体积 | pt 5,467,482 B / onnx 10,564,958 B |
| SHA-256 | pt `2280537e83fa795c10c46eb9422ae93bdd1b493464067aa6e803c167dfe20c60` |
|  | onnx `de0b286834049d83879ee51ee3bc873e8e3e9f67333e26fcd8118410fec133de` |
| 训练数据 | `D:\projects\Robot\datasets\ChicHead`，帧来自 **cam02 一天的视频** |

**语义要说清楚**：单类 `head` 只能支撑「头在哪、有几个」，**不等于热应激**（热应激要看张嘴、趴伏、扎堆）。
所以它必须是一个**独立能力**，不能顶替 `heat_stress_detection`，否则检测记录和统计口径会混。

---

## 3. 现状：能直接复用的 / 必须改的

| 环节 | 现状 | 结论 |
| --- | --- | --- |
| `ModelAdapter` 协议 + `InferenceRuntime`（`inference/runtime.py`） | 支持多适配器、批量、幂等缓存 | ✅ 不用动 |
| 适配器实现（`inference/heat_stress.py`） | `capability` 写死 `heat_stress_detection`（:22），`model_id` 写死 `heat_stress`（:25） | ⚠ 需泛化 |
| 装配（`inference/registry.py:41-65`） | 只注册 `heat_stress`；`build_configured_adapters()` 是 `if/elif`，只读 `models.heat_stress`，没启用就 `raise` | ❌ 必须改成遍历 |
| 能力选择（`processes/inspection_engine.py:446`） | `capability='heat_stress_detection'` 硬编码 | ❌ 必须参数化 |
| 任务参数（`services/missions.py:107`） | `infer.capability` 存了但没人消费（`MissionsView.vue:658` 自己写着） | ⚠ 顺手打通 |
| 落库（`storage/database.py:293-303`） | `inference_detections` 按 bbox 存，`capability` 是普通列 | ✅ 不用动 |
| 查询 / 前端叠加（`services/inspection.py:207`、`InspectionPreview.vue:43`） | `label` / `countByLabel` 原样透传 | ✅ 不用动 |
| 运行环境页（`services/workbench.py:250-285`） | 只返回单个 `modelPath/modelDevice/modelEnabled` | ⚠ 需改成列表 |

**一句话**：链路下游全是通用的，脏活集中在「谁来告诉引擎用哪个能力」这一段。

---

## 4. 目标形态

```
configs/*.yaml  models.<模型ID>  ──┐
                                   ├─→ build_configured_adapters()  遍历装配
registry 按 model_id → builder  ───┘        │
                                            ▼
                             {capability: adapter} 多模型常驻
                                            │
任务参数 capability ──→ inspection_engine ──┘ ──→ 结果落库（capability 区分）
```

要点：
1. **配置驱动**：加模型 = YAML 加一段，不改代码。
2. **能力名独立**：热应激 / 鸡头各自一个 capability，互不覆盖。
3. **任务级选择**：一次巡检任务只服务一个能力（现有单 batch 队列决定的），前端下拉就是选这个。
4. **两个模型都常驻**：权重 5.5 MB + 现有模型，torch 本来就加载，内存代价可忽略；warmup 多几秒。

---

## 5. 配置设计

保持 `models` **扁平**（不新增 `items` 层），旧配置零改动，遍历时跳过保留键：

```yaml
models:
  package_root: ../models/packages
  allow_test_adapter: false
  # 前端不传 capability 时的默认能力；缺省沿用热应激
  default_capability: heat_stress_detection

  heat_stress:                     # ← 现有配置原样不动
    enabled: true
    path: ../models/hs_detect/weights/best.pt
    sha256: DCA2001ACD89EDB5AA52AEF89D09DA83AD941CEEC79CEF7942FB999371120D49
    device: ${MODEL_DEVICE:-cpu}
    cpu_threads: 4
    imgsz: 640
    conf: 0.25
    iou: 0.7
    display_name: 热应激检测
    format: pt                     # pt | onnx，缺省按后缀推断

  chicken_head:                    # ← 本次新增
    enabled: true
    capability: chicken_head_detection
    path: ../models/chicken_head/weights/ChicHead-n-best.pt
    sha256: 2280537e83fa795c10c46eb9422ae93bdd1b493464067aa6e803c167dfe20c60
    device: ${MODEL_DEVICE:-cpu}
    cpu_threads: 4
    imgsz: 640
    conf: 0.30                     # 单类小目标，先 0.30 压误检，现场再调
    iou: 0.7
    display_name: 鸡头检测
    labels: {0: head}              # 只用于展示映射，入库仍是 head
    format: pt
```

- `capability` 缺省值 = `<model_id>_detection`，写出来只是为了显式。
- `configs/schemas/base.schema.json` 只有 `{"type":"object"}`，**不用改 schema**。
- `package_root` 本来就指向不存在的目录（见 `docs/AUDIO_CAPTURE_UPLOAD_PLAN.md §5.4`），本次仍用 `path + sha256` 模式，不引入包目录。
- `configs/base.yaml` / `configs/dev.yaml`（模拟、本机开发）里两个模型都是 `enabled: false`：
  权重不在 git，没拷模型时启用了只会报错；上机用的 `configs/hardware.yaml` 才是 `enabled: true`。
- 后续再换 onnx：把 `path` 指向 `.onnx`、`sha256` 换成新值、`format: onnx`，其余不动。
- `configs/dev.yaml` 里 `enabled: false` 只是**本机开发**的默认；要在本机跑鸡头模型，
  先把权重拷到 `models/chicken_head/weights/` 再把 `enabled` 改 true。

---

## 6. 后端改造清单

| # | 文件 | 改动 | 原因 |
| --- | --- | --- | --- |
| 1 | `app/robot_core/inference/heat_stress.py` | 抽出 `YoloDetectionAdapter`：`capability` / `model_id` / `display_name` 改为构造参数；报错文案里的 `models.heat_stress` 改成 `models.<model_id>`；保留 `HeatStressAdapter` 作薄子类 | 一份 YOLO 代码服务所有 YOLO 模型，别复制粘贴 |
| 2 | `app/robot_core/inference/registry.py` | `build_configured_adapters()` 改为遍历 `models`，跳过 `package_root` / `allow_test_adapter` / `default_capability`；每个启用的模型按 `package` 或 `path + sha256` 装配；`adapters[capability] = adapter`；全部没启用时才走 `allow_test_adapter` 兜底 | 加模型不再改代码 |
| 3 | `app/robot_core/processes/inspection_engine.py:446` | `run(..., capability=None)`，请求里用 `capability` 而不是字面量；启动前校验 `capability in runtime.adapters`，否则报可读错误（如「模型未启用：chicken_head_detection」） | 参数化能力名 |
| 4 | `app/robot_core/inspection/service.py:96/131/233` | 透传 `capability`（start → 线程 args → `_run` → 引擎） | 打通任务参数 |
| 5 | `app/schemas/inspection.py` | `StartInspectionRequest` 加 `capability: str \| None`（`^[A-Za-z0-9._-]{1,64}$`） | 对外契约 |
| 6 | `app/contracts/wire.py:268-280` | `TASK_START` 校验 `capability`（字符串、长度、字符集）；给默认值 | IPC 边界校验，别把脏值带进引擎 |
| 7 | `app/services/inspection.py:59-66` | 请求体带 `capability` 转给 worker | API 透传 |
| 8 | `app/services/workbench.py:250-285` | `inspection_config()` 增加 `models: [{id, capability, displayName, path, device, enabled, format}]`；旧的 `modelPath/modelDevice/modelEnabled` 保留（兼容旧前端） | 前端渲染下拉 + 运行环境页 |
| 9 | `app/services/missions.py` | 校验 `infer.capability` 必须是已启用能力（可选，二线） | 任务模板别存废值 |

> 顺带：`MissionsView.vue:658` 那句「执行器尚未消费该配置」可以删——改完就真的消费了。

---

## 7. 前端改造

| 页面 | 现状 | 改成 |
| --- | --- | --- |
| `CaptureView.vue:480-483` | `el-switch`：`inference` / `passthrough` | `el-select`：关闭（passthrough）/ 各已启用模型（inference + capability）；默认关闭，与现在一致。提示文案带上模型名 |
| `CaptureView.vue:275-282` | payload 只有 `pipeline` | 加 `capability` |
| `ParametersView.vue:58-61` | 单行「模型状态 / 模型路径」 | 模型清单表格：名称 / 能力 / 格式 / 设备 / 启用 / 路径 |
| `DetectionsView.vue:468-470` | 单句「模型：xxx」 | 保持，取值优先用当前任务的 capability 对应模型 |

数据来源统一走 `GET /api/v1/config?configType=inspection`，不再新增接口。

---

## 8. 语义与数据

- 能力名：`chicken_head_detection`（与 `heat_stress_detection` 同构）。
- 入库：`inference_runs.capability` 区分两类结果，`inference_detections.label = 'head'`。
- `count_by_label` 就是 `{"head": n}`，前端叠加框显示 `head 0.92`；**中文名只在展示层做映射**，别把中文写进库，否则 robot-monitor 侧按 label 匹配会脆。
- 现有「positive = 有任意检测框」的统计对鸡头模型同样成立，不用改。

---

## 9. 权重落位

```
robot-backend/
  models/
    hs_detect/weights/best.pt                 # 现有，不在 git
    chicken_head/weights/ChicHead-n-best.pt   # 新增，不在 git
```

- `*.pt` / `*.onnx` 均已在 `.gitignore` 忽略，仓库只留配置里的路径与 sha256。
- 机器人上手工拷贝（或 rsync）后核对：
  `sha256sum models/chicken_head/weights/ChicHead-n-best.pt` 必须等于配置里那串。
- 注意 `models/` 目录当前不在任何仓库里，**换机器/重装都要单独同步**，这条写进部署清单。

---

## 10. ONNX 迁移路径（后期，这次不动）

预留三件事，后面切的时候只改配置：

1. **依赖**：`pyproject.toml` 加可选组 `onnx = ["onnxruntime>=1.18"]`；`.pt` 路径继续用 torch。
2. **格式开关**：`format: pt | onnx`，`None` 时按后缀推断；adapter 只改加载那几行，`YOLO(path)` 本身两种都吃。
3. **打包**：`ModelPackage` manifest 增 `format` 字段（现在是隐式的），便于以后校验「导出格式与配置一致」。

切换步骤（每个模型独立做）：
1. 用现有导出脚本出 onnx（`ChicHead-n-report.json` 就是这套流程的产物，opset 17 / 静态 640 / fp32）；
2. 核对数值对齐（已有 PT↔ONNX 误差 ≈3e-4，够用）；
3. 放 `models/<id>/weights/*.onnx` → 改 `path` + `sha256` + `format: onnx` → 重启 `inference-worker`；
4. 同一批帧对比标签与框位置，再看单帧延迟是否真的降了。

**先 pt 后 onnx 的理由**：pt 现在零新增依赖就能跑通功能；onnx 是性能与安全（无 pickle）优化，属于第二阶段，别把「新能力」和「换格式」两个变量叠在一次改动里。

---

## 11. 实施顺序与验收

| 步 | 内容 | 验收 |
| --- | --- | --- |
| 1 | 权重落位 + 通用适配器 + registry 遍历 + 配置新增 | `python -m app.robot_core.processes.inference_worker --config configs/hardware.yaml --check` 输出 `capabilities` 含两个能力、`failedModels` 为空 |
| 2 | capability 贯通（schema / wire / service / engine） | 起 1 路 2 分钟任务，`GET /inspections/{id}/detections` 里 `capability=chicken_head_detection`、`label=head`；停止后无残留 |
| 3 | workbench 返回模型清单 + 前端下拉/表格 | 前端能选「鸡头检测」跑通，叠加框显示 `head`；运行环境页列出两个模型与格式 |
| 4 | 8 路压测与调参 | 8 路 1 fps 不出现 `camera_disabled`；记录 `camera_stats` 的 `processed` / 覆盖帧；CPU 峰值留档；conf 现场标定 |

建议 1→2 当天完成（这是「能不能用」的关键验证），3 紧接着，4 上机后再做。

---

## 12. 风险与回滚

| 风险 | 说明 | 应对 |
| --- | --- | --- |
| 算力 | YOLO11n 640 在 Jetson CPU 上估 80–120 ms/帧；8 路 1 fps + batch 4 ≈ 0.8–1 核常驻，要与 8 路解码录像抢 CPU | 先测单帧延迟；不够就降 `capture_fps`（不是降 imgsz——鸡头是小目标，降分辨率召回掉得快） |
| 泛化 | 训练帧只来自 cam02 一天，mAP50 0.987 很可能同机位过拟合 | 上机前抽 cam01/cam03 等机位帧离线评一遍 |
| 框不紧 | mAP50-95 0.469，框中心做区域归属会偏 | 二期区域定位前必须做相机↔栏位标定 |
| 两模型并存 | 内存/启动时间增加 | 权重 5.5 MB，可接受；`enabled: false` 可单独关掉 |
| 线程池打架 | `torch.set_num_threads` 是进程级的，两个适配器各带一个 `on_predict_start` 回调会互相覆盖 | 各模型 `cpu_threads` 保持相同（当前都是 4）；要差异化需改成按任务设一次 |
| 回滚 | 关掉配置 `enabled` 或把 `default_capability` 指回热应激，重启 `inference-worker` 即可，无数据迁移 | — |

---

## 13. 待办

- [x] `.gitignore` 补 `*.onnx`（2026-11-21）
- [x] 权重拷到 `models/chicken_head/weights/`，核对 sha256（`2280537e…e20c60` 一致）
- [x] 通用 `YoloDetectionAdapter` + registry 遍历
- [x] capability 贯通（schema / wire / service / engine）
- [x] workbench 模型清单 + 前端下拉 / 运行环境模型表
- [ ] 单帧延迟与 8 路压测数据留档（需真机）
- [ ] onnx 可选依赖组与 `format` 字段（二期，配置字段已预留）

---

## 14. 实施记录（2026-11-21）

按本方案落地，代码已改完，本地测试与构建通过；**待真机验证模型加载与延迟**。

### 后端

| 文件 | 实际改动 |
| --- | --- |
| `inference/heat_stress.py` | 主体改为 `YoloDetectionAdapter`（`model_id` / `capability` / `display_name` / `labels` 全参数化）；`HeatStressAdapter` 保留为薄子类 |
| `inference/registry.py` | 新增 `configured_model_settings` / `default_capability` / `model_catalog`；`build_configured_adapters` 改为遍历，跳过 `RESERVED_MODEL_KEYS`；单模型装配失败只跳过并记 error |
| `inference/runtime.py` | `start(tolerant=...)`、`load_error()`、`ready_capabilities()` |
| `processes/inference_worker.py` | 容错启动；`--check` / `/health` 输出 `models` / `readyCapabilities` / `failedModels` / `loadError` |
| `processes/inspection_engine.py` | `run(capability=...)`；`_require_capability()` 启动前校验；状态与 `InferenceRequest` 用能力名；CLI 加 `--capability` |
| `processes/inspection_worker.py` | 运行时容错启动，坏模型不拖垮其它能力 |
| `inspection/service.py` | `start()` 校验并透传 `capability`（线程 → 引擎），状态里记录 |
| `schemas/inspection.py` / `contracts/wire.py` | `StartInspectionRequest.capability` + IPC 边界字符集校验（1–64，`[A-Za-z0-9._-]`） |
| `services/inspection.py` | API → worker 透传 `capability` |
| `services/workbench.py` | `inspection_config()` 增加 `models` 清单与 `defaultCapability`，旧三字段保留并指向默认模型 |
| `services/missions.py` | `infer.capability` 加字符集校验 |
| `common/models.py`（新增） | `models` 段的纯解析（保留键 / 已启用模型 / 默认能力 / 清单），装配层与工作台共用；服务层不允许反向 import `robot_core`，所以放在 `app.common` |
| `configs/*.yaml` | 三份配置加 `default_capability` 与 `chicken_head`；base/dev 为 `enabled: false`（本机无权重），hardware 为 `enabled: true` |

### 前端

| 文件 | 实际改动 |
| --- | --- |
| `views/CaptureView.vue` | 「模型检测」开关 → 「检测模型」下拉（关闭 / 各已启用模型），payload 带 `capability` |
| `views/DetectionsView.vue` | 运行配置卡增加模型下拉，默认跟随 `defaultCapability`，启动时带 `capability` |
| `views/ParametersView.vue` | 新增「检测模型」表（名称 / 能力名 / 格式 / 设备 / 输入与阈值 / 启用 / 路径） |
| `views/MissionsView.vue` | 推理提示文案改为「接口已支持按能力选择模型，执行器尚未消费」 |

### 与方案不一致的两处（有意为之）

1. **容错启动**：方案里没写，但现场最常见的事故是「新模型权重没拷，旧模型也跑不起来」。
   现在单个模型装配/加载失败只让该能力不可用，`failedModels` 与 `/health` 会显示；
   全部失败才抛错。
2. **测试替身降级**：模拟环境（只装了 `platform_smoke_test`）请求真实能力名时，
   降级到替身跑完任务并打 warning，保留旧行为，避免本地一开「智能检测」就失败。
   生产环境（有真实模型）不走这条降级，直接报「模型能力未启用」。

### 本地验证

- `pytest tests/robot_core tests/contracts` 全绿（含新增 11 条多模型装配 / 能力透传用例）
- `inference-worker --config configs/dev.yaml --check` 正常输出能力清单
- 用 `configs/hardware.yaml` 装配：`chicken_head_detection` 成功、sha256 命中；
  `heat_stress` 因本机无权重被跳过（容错路径按预期工作）
- `npm run build` 通过
- `tests/contracts/openapi.json` 已刷新（新增 `capability`；该快照此前已落后于代码，
  音频/预置点等接口都没进去，本次一并更新）
- 未验证：真机 torch 加载 `.pt`、单帧延迟、8 路压测（本机虚拟环境没有 torch）
- 已知遗留：`test_architecture_boundaries` 失败（`app/services/audio_recording.py`
  import 了 `app.robot_core.sensing.audio`），是 2026-11-19 音频功能的既有问题，与本次无关
