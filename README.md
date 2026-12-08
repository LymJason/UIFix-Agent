# UI-Fixer

基于多模态大模型（VLM）与 DOM 差异定位的网页设计图还原智能体。给定目标网页设计截图，系统自动完成 **初稿生成 → 浏览器渲染与 DOM 采集 → 视觉差异定位 → Critic 审阅与自适应决策 → Coder 定向修订** 的多轮迭代闭环，并支持接入 Design2Code 官方评测指标。

## 工作流程

```text
目标设计图 (inputs/demo.png)
  │
  ▼
[第 1 轮] Design2Code Direct 生成初始单文件 HTML (Baseline)
  │
  ▼
┌──────────────────────────────────────────────────────────┐
│ Playwright 无头 Chromium 渲染 -> render.png + 全页 DOM    │
│ Diff Analyzer 计算 RGB SSIM，提取高差异红框并绑定选择器    │
│   -> diff.png + regions.json                             │
└──────────────────────────┬───────────────────────────────┘
                           ▼
             Critic 审阅并输出 JSON 决策
          (continue / stop + 具体 CSS/布局建议)
                │                       │
             continue                  stop / 达到轮数上限
                │                       │
                ▼                       ▼
     Coder 结合共享上下文修订 HTML   归档输出 & Design2Code 评测
        (回到渲染与差异分析)       (baseline / full / metrics)
```

## 项目结构

```text
.
├── main.py                              # 命令行主入口
├── requirements.txt                     # 核心运行依赖
├── requirements-eval.txt                # Design2Code 官方评测依赖
├── .env.example                         # 模型接口配置示例（复制为 .env 使用）
├── src/                                 # 智能体核心实现
│   ├── agent.py                         # 多轮迭代闭环与自适应停止主控
│   ├── renderer.py                      # Playwright 固定视口渲染与 DOM 样式采集
│   ├── diff_analyzer.py                 # RGB SSIM 计算、红框差异定位与 DOM 匹配
│   ├── llm_client.py                    # OpenAI 兼容多模态接口封装
│   └── prompts.py                       # Direct / Coder / Critic 提示词
├── experiments/                         # 评测脚本
│   └── design2code_official_eval.py     # Design2Code 官方五项指标评测封装
├── inputs/                              # 输入样本
│   ├── demo.png                         # 默认目标设计截图（样本 10612）
│   └── design2code/10612.html           # 官方参考 HTML（仅用于评分）
├── assets/                              # 占位图（rick.jpg）与 Design2Code 许可声明
├── vendor/design2code/                  # 上游 Design2Code 评分所需最小源码子集
├── tests/                               # 自动化检查
│   ├── check_flow.py                    # 离线流程与状态机单元测试
│   └── check_installed.py               # 含真实 Chromium 渲染的本地冒烟测试
└── outputs/                             # 运行产物与最新对照结果
    ├── baseline.html                    # 最新一次运行的首轮 HTML
    ├── full.html                        # 最新一次运行的最终轮 HTML
    ├── comparison.json                  # 最新一次运行的官方指标对照
    └── design2code_official_10612/full/ # 详细运行产物（每次覆盖，无时间戳堆积）
```

## 快速开始

### 1. 安装环境

在项目根目录创建虚拟环境并安装依赖（Python 包、Chromium 与字节码缓存均保存在项目内 `.venv/`）：

```bash
python3 -m venv .venv
source .venv/bin/activate
export PYTHONPYCACHEPREFIX="$PWD/.venv/pycache"
PIP_NO_CACHE_DIR=1 python -m pip install -r requirements.txt
PLAYWRIGHT_BROWSERS_PATH="$PWD/.venv/ms-playwright" playwright install chromium
```

### 2. 配置模型接口

将 `.env.example` 复制为 `.env`，填入支持 OpenAI 兼容 Chat Completions 及 Base64 图片输入的接口信息（`BASE_URL` 填接口前缀，不包含 `/chat/completions`）：

```env
API_KEY=your_api_key
BASE_URL=https://your-endpoint/v1
MODEL_NAME=your_vlm_model
```

### 3. 运行示例

```bash
source .venv/bin/activate
python -B main.py
```

- **默认固定 3 轮**：使用 `inputs/demo.png`（样本 10612），固定执行 3 轮（第 1 轮生成 Baseline + 2 轮 Critic/Coder 定向修订）；使用默认样本时会自动触发 Design2Code 官方评测。
- **调整轮数或自适应模式**：`python -B main.py --rounds 2` 指定固定轮数（`--rounds 1` 仅生成首轮 Baseline）；`python -B main.py --max-rounds 5` 启用由 Critic 自主决定停止的自适应模式。
- **自定义截图**：`python -B main.py --input path/to/design.png --task my_page`（报告首末轮 RGB SSIM 及 Token 消耗）。
- **保留每轮中间产物**：追加 `--keep-intermediate` 可保留每轮 `page.html`、`render.png`、`diff.png`、`critique.md` 和 `run.log`。

## Design2Code 官方评测

首次评测需在虚拟环境中安装评分依赖（CLIP 权重首次运行时自动下载至 `.venv/clip/`）：

```bash
PIP_NO_CACHE_DIR=1 python -m pip install -r requirements-eval.txt
python -B -m experiments.design2code_official_eval
```

评测默认采用**共享首轮对照协议**：以同一次运行的第 1 轮（Design2Code Direct）作为 `baseline`，最终轮作为 `full`，在官方参考稿 `inputs/design2code/10612.html` 上计算 `Block-Match`、`Text`、`Position`、`Color`、`CLIP` 五项指标及 `SSIM`。结果写入运行目录下的 `design2code_shared_baseline_metrics.json`，并同步更新到 `outputs/baseline.html`、`outputs/full.html` 和 `outputs/comparison.json`。

如需对比外部独立的 Direct 实验目录，可显式传入 `--baseline-run-dir` 与 `--full-run-dir`。

## 本地测试

```bash
python -B tests/check_flow.py       # 无需 API 与浏览器，校验编排流程与 DOM 匹配
python -B tests/check_installed.py  # 无需 API，使用真实 Chromium 运行端到端冒烟测试
```

## 产物说明

每次运行固定写入 `outputs/<任务名>/<模式>/`（如 `outputs/design2code_official_10612/full/`），重复运行自动覆盖旧结果，避免目录堆积：

- `target.png`：规范化后的目标设计图，其像素尺寸决定渲染视口（DPR = 1）。
- `baseline/`、`round_XX/`：首轮与最终轮的 `page.html`、`render.png`；`full` 模式在最终轮附带 `diff.png`（编号差异红框）和 `regions.json`（差异区域与匹配 DOM 选择器）。
- `metrics.json`：运行策略、停止原因、每轮 RGB SSIM 及 Coder / Critic 的 Token 用量。
- `convergence.png`：各轮 RGB SSIM 变化曲线。
