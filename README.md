# UI-Fixer

基于**双闭环视觉渲染反馈**的前端 UI 自动还原与动态交互赋能智能体。相比 Design2Code 单帧静态还原范式，本项目构建了 **静态双尺度精准修复闭环 + 动态交互验证闭环**：

1. **全局 + 局部双尺度视觉-DOM 诊断**：
   - **DOM 物理诊断**：基于 `elementsFromPoint` 真实遮挡检测（`occluded_by`）、CSS 零尺寸坍缩检测（`collapsed_zero_size`）与横向溢出检测，并剪枝默认 CSS 样式大幅压缩上下文；
   - **双尺度视觉诊断**：全局 100px 像素标尺 + 25% 目标图残影差异图（`diff.png`）抓宏观偏移，Top-3 高差异区域 1:1 局部高清放大对照图（`crop_compare.png`）抓细粒度字体/边框/配色细节。
2. **语义锚点 + 原子级 JSON UI-Patch 修复**：
   - 自动注入稳定短锚点 `data-uid="u1"...`，Coder 仅输出极短的原子级 JSON 补丁（`css` / `style_rule` / `set_attr` / `set_text` / `remove` / `insert_html`），由确定性引擎打补丁，**零误伤未涉及区域、大幅降低输出 Token 与耗时**。
3. **静态图 → 动态可交互 HTML 双闭环验证（`--interactive`）**：
   - 自动从 DOM 控件与截图推理交互规格（搜索过滤、导航切换、排序、表单校验、按钮 Toast、图表 Tooltip 等）并增量注入原生 JS；
   - Playwright 开启 JS 执行真实 `click / fill / hover` 功能断言，同时执行 **初始帧零视觉回归门控** 与 **多态截图网格（`state_grid.png`）VLM 视觉验收**，发现功能失败或视觉遮挡自动修复。

## 工作流程

```text
目标设计图 (PNG/JPEG)
  │
  ▼
[Stage 1] Design2Code Direct 初稿生成 -> 注入 data-uid 语义锚点
  │
  ▼
┌─[Stage 2: 静态视觉修复闭环]───────────────────────────────────┐
│ Playwright 全页渲染 -> render.png + 精简 DOM (遮挡/坍缩检测)  │
│ Diff Analyzer -> diff.png (100px标尺+残影) + crop_compare.png │
│ Critic 审阅 -> Coder 输出原子级 JSON UI-Patch -> 确定性应用   │
└──────────────────────────┬────────────────────────────────────┘
                           ▼
             Design2Code 官方 5 项指标 + Overall 评测
                           │
                           ▼ (--interactive)
┌─[Stage 3: 动态交互赋能与双闭环验证]───────────────────────────┐
│ 交互意图推理 (Interaction Spec) -> 增量注入原生 <script>      │
│ Playwright 真实点击/输入/悬浮测试 + 初始帧零回归门控          │
│ 生成多态截图网格 state_grid.png -> VLM 视觉验收 -> 失败自修复 │
└──────────────────────────┬────────────────────────────────────┘
                           ▼
        交付可交互动态网页 interactive.html + 完整评测报告
```

## 项目结构

```text
.
├── main.py                              # 命令行主入口（支持 --interactive）
├── requirements.txt                     # 核心运行依赖
├── requirements-eval.txt                # Design2Code 官方评测依赖
├── .env.example                         # 模型接口配置示例（复制为 .env 使用）
├── src/
│   ├── agent.py                         # 静态双尺度诊断 + JSON Patch 修复主控
│   ├── patch_engine.py                  # data-uid 锚点化与原子级 JSON UI-Patch 引擎
│   ├── interactivity.py                 # 交互推理、JS 注入、Playwright 测试与双闭环视觉验收
│   ├── renderer.py                      # Playwright 全页渲染与遮挡/坍缩 DOM 采集
│   ├── diff_analyzer.py                 # 差异定位、100px 标尺残影图与 1:1 局部放大对照图
│   ├── llm_client.py                    # OpenAI 兼容多模态接口封装（百炼自动关闭思考）
│   └── prompts.py                       # Direct / Patch Coder / Critic 提示词
├── experiments/
│   └── design2code_official_eval.py     # Design2Code 官方 5 项指标 + Overall 评测
├── inputs/                              # 测试样本与参考 HTML
├── assets/                              # 占位图（rick.jpg）与 Design2Code 许可声明
├── vendor/design2code/                  # 上游 Design2Code 官方评分源码子集
├── tests/
│   ├── check_flow.py                    # 离线编排流程与 DOM 匹配单测
│   ├── check_installed.py               # 真实 Chromium 渲染冒烟测试
│   └── check_patch_and_interactive.py   # JSON Patch 引擎与 Playwright 动态交互闭环测试
└── outputs/                             # 运行产物（按任务固定目录覆盖）
```

## 快速开始

```bash
python3 -m venv .venv
source .venv/bin/activate
PIP_NO_CACHE_DIR=1 python -m pip install -r requirements.txt
PLAYWRIGHT_BROWSERS_PATH="$PWD/.venv/ms-playwright" playwright install chromium
# 如需 Design2Code 官方 5 项指标评分：
PIP_NO_CACHE_DIR=1 python -m pip install -r requirements-eval.txt
```

将 `.env.example` 复制为 `.env`，填入 `API_KEY`、`BASE_URL`、`MODEL_NAME`。

```bash
# 运行默认样本 10612（3 轮 JSON Patch 修复 + 官方评测）
python -B main.py

# 一键运行完整双闭环：静态修复 + 官方评测 + 动态交互赋能与多态视觉验收
python -B main.py --input inputs/modern_dashboard.png --interactive

# 单独为已有静态 HTML 升级为经过 Playwright 双闭环验证的动态网页
python -B -m src.interactivity \
  --html outputs/modern_dashboard/full/round_03/page.html \
  --baseline-html outputs/modern_dashboard/full/baseline/page.html \
  --out outputs/modern_dashboard/full/interactive
```

## 本地测试

```bash
python -B tests/check_flow.py
python -B tests/check_installed.py
python -B tests/check_patch_and_interactive.py
```
