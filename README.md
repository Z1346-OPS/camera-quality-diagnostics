# camera-quality-diagnostics

基于 Python/OpenCV 的**图像质量测量、摄像头采集留证、采集稳定性诊断与 QR 自动化回归工具**，用固定样本、独立答案和精确期望闸门验证识读链路的行为与失败边界。

[![tests](https://github.com/Z1346-OPS/camera-quality-diagnostics/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Z1346-OPS/camera-quality-diagnostics/actions/workflows/tests.yml?query=branch%3Amain)
徽章显示 main 分支的 CI 状态。下表的 CI 结果对应提交 `a9647f5`，见 [CI 运行 #41](https://github.com/Z1346-OPS/camera-quality-diagnostics/actions/runs/44857941368)。

**结果入口：** [有证据的结果](#有证据的结果)（QR 回归：baseline 与内部降采样搜索的配对比较） · [缺陷案例 F01](#缺陷案例-f01失败的取帧被计为成功) · [摄像头稳定性诊断](#摄像头稳定性诊断) · [验证边界](#验证边界) · [逐样本证据](docs/verification/stage1-readme-evidence-2026-11-19.md) · [亮点说明](docs/highlights.md)（oracle、故障注入、证据完整性、如实报告）

## 可运行示例：无需摄像头

使用 Python 3.12，在克隆后的项目根目录执行。

### Windows / PowerShell

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
New-Item -ItemType Directory -Path '.\data\reports' -Force | Out-Null

# A：提供独立答案
.\.venv\Scripts\python.exe -X utf8 src\analyze_label.py data\samples\stage2-known-qr.png --expected-file data\samples\stage2-known-qr.expected.txt --truth-source '固定合成样例' --output data\reports\qr-first-run-001.json

# B：不提供答案
.\.venv\Scripts\python.exe -X utf8 src\analyze_label.py data\samples\stage2-known-qr.png --output data\reports\qr-first-run-002.json
```

### Linux / Bash

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
mkdir -p data/reports
.venv/bin/python -X utf8 src/analyze_label.py data/samples/stage2-known-qr.png --expected-file data/samples/stage2-known-qr.expected.txt --truth-source '固定合成样例' --output data/reports/qr-first-run-001.json
.venv/bin/python -X utf8 src/analyze_label.py data/samples/stage2-known-qr.png --output data/reports/qr-first-run-002.json
```

| 运行 | 预期退出码 | 预期 `truth_check.status` | 含义 |
| --- | --- | --- | --- |
| A | 0 | `correct` | 只有一个有效码，且载荷与独立答案逐字节相同 |
| B | 0 | `not_provided` | 只报告读出，没有答案就不判定为正确 |

以上预期值已在 Windows 11 的项目 `.venv`（Python 3.12.10）中实测，代码版本 `0904038`，样本为单张合成图 `stage2-known-qr.png`，见[首页证据](docs/verification/stage1-readme-evidence-2026-11-19.md#2-两次示例运行)。Linux 命令没有在本机实测。报告拒绝覆盖已有文件，再次运行请更换输出文件名。

完整回归与精确评测闸门：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m pytest -q -rs
.\.venv\Scripts\python.exe -X utf8 tools\check_evaluation_expectations.py
```

Linux 将解释器替换为 `.venv/bin/python`。

## 有证据的结果

**比较的是什么：** 同一批固定合成 QR 样本，先用 **baseline**（zxing-cpp 单次解码，关闭内部降采样）读取，再用 **启用内部降采样搜索**的方式读取（在 baseline 之外，再做一次开启 zxing-cpp 内部降采样的尝试，两次结果汇总）。每张图都用独立答案逐字节判定是否 `correct`。

| 结果 | 数字 | 样本范围 | 绑定版本与环境 | 证据 |
| --- | --- | --- | --- | --- |
| 固定合成 QR 回归 | 每组 baseline 正确读取 **18/23**，启用内部降采样搜索后 **21/23**；每组改进 3、退化 0 | `synthetic-qr-v1` 的 development 组、test 组，各 23 张程序生成的固定样本 | CI：提交 [`6dba7c7`](https://github.com/Z1346-OPS/camera-quality-diagnostics/commit/6dba7c799754e90ef687d48fa99dca61445e58f5)，Ubuntu 24.04.5，Python 3.12.15；本地复核：代码版本 `0904038`，Windows 11，Python 3.12.10，2026-11-19；`a9647f5` 上冻结期望闸门在 Ubuntu 与 Windows 均通过 | [逐样本证据](docs/verification/stage1-readme-evidence-2026-11-19.md#6-逐样本改进的-6-张)、[入库期望](data/manifests/evaluation-synthetic-expectations.json)、[CI 日志摘录](docs/verification/ci-6dba7c7.json) |
| 自动化测试 | CI 在 Ubuntu 与 Windows 上均为 **513 passed**；Windows 本地 **509 passed、4 skipped**（4 项真实符号链接用例因 WinError 1314 权限不足跳过，不计为通过；GitHub 的 Windows runner 允许创建符号链接，这 4 项在 CI 上实际运行） | 默认收集的 `tests/` 全部产品测试 | CI：`a9647f5`，GitHub Actions `ubuntu-latest` 与 `windows-latest`，Python 3.12，[运行 #41](https://github.com/Z1346-OPS/camera-quality-diagnostics/actions/runs/44857941368)；本地：代码版本 `0904038`，Windows 11，Python 3.12.10，2026-11-19 | [公开验收汇总](docs/verification/acceptance-summary-2026-10-27.md)、[首页证据](docs/verification/stage1-readme-evidence-2026-11-19.md#3-自动化测试本地) |
| 历史 Windows 实采 | **3 轮 × 6 张 = 18 张**留证图片，摘要与指标核对一致 | 单台设备，正常照明，640×480，每轮 30 秒、每 5 秒留证 | 2026-10-16，当时基线 `81b86e6`，Windows，DirectShow；不是最终修正后的新实机验收 | [公开验收汇总](docs/verification/acceptance-summary-2026-10-27.md#历史-windows-实采验收) |

关于合成 QR 回归的读法：

- 两组共 46 张，都是程序生成的固定样本。失败样本保留在分母里。
- 改进的 6 张是两组 `noise-large` 退化族的第 21–23 号样本：baseline `not_decoded`，启用降采样搜索后 `correct`。
- **test 组参加过历史回归，不是未见数据的盲测**，数字不代表实拍场景的识读率。
- 闸门按样本 ID 比对图片与答案的 SHA-256，再逐区域核对结果。即使两个样本成败互换、总数不变，也会报出具体样本。见[亮点说明 · Oracle 设计](docs/highlights.md#1-oracle-设计)。

## 缺陷案例 F01：失败的取帧被计为成功

| 项 | 内容 |
| --- | --- |
| 触发条件 | 底层 `grab()` 成功、`retrieve()` 返回 False，但输出数组非空。DirectShow 会在取像素之前预分配数组，而 `cv2.VideoCapture.read()` 只按数组是否为空判断成功 |
| 错误结果 | 修复前，这次失败被当作有效帧，任务报告 `completed` 并保存了样本 |
| 修复位置 | [`src/capture_task.py`](src/capture_task.py) 中的 `_GrabRetrieveCamera.read`。默认工厂 `_default_camera_factory` 用它包装设备，分别检查 `grab()` 和 `retrieve()` 的真实返回值，任一失败返回 `(False, None)`，转入既有的 `read_failed` 流程。随提交 [`6dba7c7`](https://github.com/Z1346-OPS/camera-quality-diagnostics/commit/6dba7c799754e90ef687d48fa99dca61445e58f5) 进入仓库 |
| 能抓住它的测试 | [`tests/test_capture_task.py`](tests/test_capture_task.py) 中的 `test_default_factory_retrieve_failure_is_read_failed`：经真实默认工厂驱动假设备，断言 `failed` / `read_failed`、有效帧 0、样本 0，并且没有调用底层 `read()`。辅助用例：`test_grab_retrieve_adapter_rejects_nonempty_array_on_retrieve_failure` |
| 修复前后 | 先写测试、后修复。修复前，核心用例在旧代码上行为失败（`DID NOT RAISE CaptureTaskError`）；修复后，该组 12 个目标用例全部通过。记录时间 2026-10-17，环境为 Windows 11、Python 3.12.10、OpenCV 5.0.0、pytest 9.1.1，代码为基线 `81b86e6` 加上尚未提交的修复；这份修复中的适配器代码与 `6dba7c7` 一致。数字组成见[首页证据](docs/verification/stage1-readme-evidence-2026-11-19.md#5-缺陷案例-f01-的修复前后记录) |
| 结论边界 | 只修复了这条状态传播缺陷，**不等于**确认了历史近黑画面的根因 |

详见[亮点说明 · 故障注入与可控环境](docs/highlights.md#2-故障注入与可控环境)。同一轮修正中的报告独占发布见[亮点说明 · 证据完整性](docs/highlights.md#3-证据完整性)；PNG 透明色处理等其余修正见开发日志中的[发布修正记录](docs/archive/stage-39-release-review-fixes.md)。撤销这处修复的补丁和失败输出见[测试策略 · F01 回放](docs/testing-strategy.md#f01失败的取帧被计为成功)。

## 摄像头稳定性诊断

逐帧记录取帧失败和本机收帧间隔异常，检测持续近黑、过亮与画面停滞候选，保留可复查的序号、时间和证据。使用项目虚拟环境，在仓库根目录运行，每次换一个新会话目录。

Windows / PowerShell，无需摄像头：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m src.stream_health replay near-black data/reports/health-demo
.\.venv\Scripts\python.exe -X utf8 -m src.stream_health analyze data/reports/health-demo
```

Linux / Bash，无需摄像头：

```bash
.venv/bin/python -X utf8 -m src.stream_health replay near-black data/reports/health-demo
.venv/bin/python -X utf8 -m src.stream_health analyze data/reports/health-demo
```

两例均应看到 600 次读取成功，`analyze` 返回 1。报告中只有一个 `near_black` 候选，序号 151–210，持续 2.0 s。

真机示例（Windows，Linux 使用上面的解释器路径）：

```powershell
.\.venv\Scripts\python.exe -X utf8 -m src.stream_health record --camera 0 --duration 20 data/reports/health-camera
.\.venv\Scripts\python.exe -X utf8 -m src.stream_health analyze data/reports/health-camera
```

`frames.jsonl` 逐次记录读取，`session.json` 记录会话和停止原因，触发留证时另有 `evidence/` 下的 PNG 和 `evidence.jsonl` 索引。`analyze` 生成 `health_report.json`。录制或回放正常结束返回 0；分析无事件返回 0、有事件返回 1；运行错误返回 2。

- 9 个合成场景的事件与手算期望一致。[合成回放结果](docs/stage-42-stream-health.md#合成场景-faults-v1-与实测结果)
- 30 分钟真机记录中，53987 次读取全部成功，有 1 个 101.79 ms 的本机收帧间隔异常。[耐久记录与内存](docs/stage-42-stream-health.md#分析耗时与真机收帧)
- 开关画面分析各测 180 s，两次均为 30.005 fps，间隔 P95 分别为 47.68 和 47.70 ms。[性能对照](docs/stage-42-stream-health.md#分析耗时与真机收帧)
- 旧时钟让间隔集中在约 15.6 ms 的倍数附近，改用高分辨率计时后可区分更细的差异。[时钟分布](docs/stage-42-stream-health.md#真机时钟分辨率)
- R3 人工遮挡未通过，三次均未检出近黑候选。自动曝光对照按事先标准：不能确认。[R3 实测](docs/stage-42-stream-health.md#r3-人工遮挡) · [曝光实验](docs/stage-42-stream-health.md#自动曝光对照实验)

真机结果限于单台 Windows 笔记本内置摄像头和 DirectShow，应用层观测无法定位硬件或驱动根因。

## 批量图片优先复核排序

给定一批 JPEG，工具按清晰度、暗像素比例和亮像素比例分别计算批内名次，取每张图最异常的一项排序，输出只占输入数 10% 的优先查看清单，由人工看原图决定是否重拍。它用于安排人工复核的先后顺序，不判定图片是否合格。

在项目根运行 `.\.venv\Scripts\python.exe -X utf8 -m src.rank_retest ids.json images new_run --half-sharpness`。输入为 UTF-8 JSON 文件名数组和对应 JPEG 目录，输出写到新目录。打开 `candidate-priority.csv` 查看优先项；`baseline-priority.csv` 是只按原尺寸清晰度排序的对照；`rank.json` 保留每张输入的测量、名次和异常。退出 0 表示全部测量完成，1 表示有输入异常但完整明细已发布，2 表示运行失败。

效果用公开数据集 VizWiz-QualityIssues 评估：每张图有 5 名标注者投票，本项目把 4–5 人认为“无法辨认”的图记为高票图。验证集 7,750 张中有 465 张高票图。只看 775 张时，随机排序期望找到 46.5 张，只按清晰度排序找到 194 张，加入暗亮像素比例后找到 235 张，约为随机期望的 5 倍。半尺寸清晰度规则在验证集找到 238 张，在 1,571 张独立图片上从 45 张增至 48 张，达到事先固定的采用条件，因此作为默认；但两批中进出名单的高票图分别只有 5 进 2 出和 4 进 1 出，配对符号检验 p≈0.45 和 0.38，不能说明它确实优于首版。省略 `--half-sharpness` 可复跑首版规则。结论只适用于 VizWiz 和 10% 查看预算，未入选图仍需按现场要求抽检。详见[首版执行标准](docs/stage-40-vizwiz-retest-plan.md)与[半尺寸配对验收](docs/stage-41-vizwiz-half-sharpness.md)。

## 验证边界

- **合成数据**：结果只描述固定样本；实拍 QR 没有独立答案时，只记录读出或未读出。
- **图像指标**：用于测量与复核，尚未标定工业合格阈值。脏污、条纹、噪点、偏色等故障不做自动识别。
- **平台**：Windows 指定设备有实采记录。Linux 定时采集入口已选择 V4L2，通过平台模拟测试和 Ubuntu CI，Linux 摄像头实机仍待验证。其他交互采集入口不在 Linux 适配范围内。
- **运行条件**：报告发布要求文件系统支持硬链接；采集流程采用同步 I/O。
- **未确认事项**：历史异常画面的根因仍未确认。

## 目录与文档

| 路径 | 内容 |
| --- | --- |
| `src/` | 图片/QR 分析、定时采集、报告与离线复核 |
| `tests/` | 指标、输入边界、异常传播、资源释放和输出保护测试 |
| `tools/` | 合成样本生成、精确期望闸门与受控模糊实验 |
| `data/samples/`、`data/manifests/` | 入库合成数据与评测清单 |
| `data/experiments/` | 固定模糊实验的计划、结果和退化样本 |
| `docs/` | 公开文档（见下）；`docs/archive/` 为开发日志 |
| `.github/workflows/tests.yml` | Ubuntu 与 Windows / Python 3.12 自动回归：ruff、pytest、冻结期望闸门 |
| `requirements.txt`、`requirements-dev.txt` | 运行时依赖；开发与测试依赖（pytest、ruff） |
| `ruff.toml` | ruff 默认规则集，忽略项逐条写明理由 |
| `LICENSE` | MIT |

- [亮点说明](docs/highlights.md)：oracle 设计、故障注入、证据完整性、如实报告，各附证据
- [测试策略与缺陷回放](docs/testing-strategy.md)：风险与测试的对照表；撤销 F01、F03、F07 的修复后，指定测试如何失败，附可复现补丁
- [架构与退出码契约](docs/architecture.md)
- [公开验收汇总与 CI 证据](docs/verification/acceptance-summary-2026-10-27.md)
- [首页证据：示例运行与逐样本结果](docs/verification/stage1-readme-evidence-2026-11-19.md)
- [离线采集复核演示](docs/capture-review-walkthrough.md)：复现正常、缺失和篡改输入的处理流程
- [开发日志归档](docs/archive/README.md)：按时间保留的原始记录，不代表当前能力

`photo/`、`data/reports/` 和 `.venv/` 保留在本地；公开验收汇总不包含私人画面或二维码载荷。

## 未来方向

后续拟探索二维码读取失败后的原因分析与恢复建议。
摄像头稳定性诊断拟探索将锁定曝光作为测试条件，以及用画面突然失去纹理检测遮挡。两项均尚未实现。
