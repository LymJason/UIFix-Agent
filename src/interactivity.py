"""Static-to-Interactive UI Agent: infer interaction specs, inject JS, and verify via Playwright."""

import argparse
import json
import logging
import math
import os
import re
from pathlib import Path

from bs4 import BeautifulSoup
import cv2
import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

from .agent import compact_placeholder, inline_placeholder, write_json
from .diff_analyzer import diff_map, read_rgb
from .llm_client import LLMClient
from .patch_engine import inject_anchors
from .renderer import PROJECT_ROOT

INTERACTION_SPEC_SYSTEM = """你是前端交互架构师。给定一张网页截图和页面中带 `data-uid` 锚点的可交互控件清单，
请全面扫描页面中所有具备交互语义的控件，不要人为限制数量，尽可能完整地推理出每一类合理的真实动态交互需求（全面覆盖：侧边栏/顶部导航切换、搜索框实时过滤、日期/状态筛选切换、所有主要操作按钮与弹窗/Toast 反馈、表格列头排序与行选中、表单输入校验与提交、图表柱条/扇区悬浮 Tooltip、配额/升级按钮、用户头像菜单等；同类重复控件如多个导航项只需选 1~2 个代表作为验证用例，但生成 JS 时应为整组同类控件绑定交互）。

重要避坑规则：
- 对于导航栏/Tab 组，**严禁选择初始已处于激活态（class 含 `active` 或默认当前页，如已高亮的 Dashboard）的项作为测试用例**，必须选择未激活的导航项（如 Revenue、Orders、Alerts 等），否则点击后不会产生状态切换！
- 所有 `target` 必须是页面中真实可点击/可输入/可悬浮的叶级控件，不要选纯装饰性或不可见元素。

仅返回纯 JSON 数组，每项包含：
- id: 简短英文标识（如 "search_filter"）
- name: 简洁中文名称（如 "搜索框实时过滤订单表"）
- action: 仅限 "fill"、"click"、"hover" 之一
- target: 必须严格写成单个锚点选择器 `[data-uid="uXX"]`（不要在后面再拼子类名或空格！）
- value: 仅当 action 为 "fill" 时提供要输入的测试文本（应为页面已有数据中的关键词，便于验证过滤效果）
- expected: 预期触发的可观察 DOM 变化（如可见行数减少、激活类名变化、出现提示条/Tooltip 等）"""

JS_INJECT_SYSTEM = """你是精通原生 JavaScript（Vanilla JS）的前端工程师。
请根据给定的锚点 HTML 与交互规格（Interaction Spec），**仅输出一段纯 JavaScript 代码**（不要输出 HTML 或 CSS），用于在页面加载后为目标控件绑定真实、可靠、无外部依赖的交互逻辑。

必须遵守：
1. 只输出纯 JavaScript 代码（可用 ```js ... ``` 包裹），代码将被注入到 `</body>` 前的 `<script id="ui-fixer-interactive">` 中。
2. 严禁在页面初始加载时修改页面原有视觉布局（确保初始态与静态设计图 100% 一致），所有变化仅在用户触发 `input` / `click` / `mouseenter` 等交互事件后发生。
3. 每个交互必须产生**真实可观察的 DOM 变化**：
   - 搜索过滤（`input` 事件）：隐藏不匹配的表格行/卡片（`display: none`），并可更新计数文字；
   - 导航/Tab 切换（`click` 事件）：`e.preventDefault()`，切换 `active` 类名与高亮样式，并同步更新主标题文字或显示一条轻量 Toast 状态提示（如 `已切换至 xxx` / `已刷新当前视图`），确保点击任意导航项都有明确反馈；
   - 按钮/导出/提交（`click` 事件）：`e.preventDefault()`，在页面右上角动态创建或更新一个可见的 Toast 提示条（如 `data-ui-toast="true"`）；
   - 图表/元素悬浮（`mouseenter`/`mouseleave` 事件）：动态显示一个带数值的悬浮 Tooltip（`data-ui-tooltip="true"`）。
4. 对所有 `querySelector` 结果做空值判断，确保零运行时异常（`pageerror = 0`）。"""

INTERACTION_VISUAL_CRITIC_SYSTEM = """你是前端动态交互视觉验收专家。
你会收到一张多态交互截图网格图（第一格为初始态，其余各格为触发具体交互后的页面状态）。
请从视觉与布局角度审查：
1. 动态生成的 Toast、Tooltip、下拉框或高亮样式是否清晰美观，有无遮挡关键正文或溢出页面边缘；
2. 过滤/排序/切换后整体页面排版是否保持整洁未崩坏。
仅返回纯 JSON，包含键：
- visual_ok: boolean（若全部交互态视觉合理、无明显错位遮挡则为 true）
- summary: string（1~2 句简洁中文视觉验收结论）
- issues: list[string]（若 visual_ok 为 false，列出具体需修复的视觉/定位问题；否则为空数组）"""

STATE_FP_SCRIPT = r"""
() => {
  const rows = Array.from(document.querySelectorAll('tbody tr, table tr'));
  const visibleRows = rows.filter(el => {
    const s = getComputedStyle(el);
    const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && r.height > 0;
  }).length;
  const activeEls = Array.from(document.querySelectorAll('.active, [aria-selected="true"], [data-active="true"]'))
    .map(el => el.getAttribute('data-uid') || el.textContent.trim().slice(0, 30));
  const overlays = Array.from(document.querySelectorAll('[data-ui-toast], [data-ui-tooltip], .toast, .tooltip, .modal, [role="alert"], [role="status"]'))
    .filter(el => {
      const s = getComputedStyle(el);
      const r = el.getBoundingClientRect();
      return s.display !== 'none' && s.visibility !== 'hidden' && parseFloat(s.opacity) > 0 && r.width > 0 && r.height > 0;
    })
    .map(el => el.textContent.trim().slice(0, 80));
  const tableOrder = Array.from(document.querySelectorAll('tbody tr')).map(tr => tr.innerText.trim()).join('||');
  const visibleText = (document.body?.innerText || '').replace(/\s+/g, ' ').trim();
  const styledStates = Array.from(document.querySelectorAll('[data-uid]')).map(el => {
    const s = getComputedStyle(el);
    return (el.getAttribute('data-uid') || '') + ':' + el.className + ':' + s.display + ':' + s.backgroundColor;
  }).join('|');
  const doc = document.documentElement;
  const overflowX = Math.max(0, Math.round(Math.max(doc.scrollWidth, document.body?.scrollWidth || 0) - innerWidth));
  return {
    visible_rows: visibleRows,
    active_els: activeEls,
    overlays: overlays,
    table_order: tableOrder,
    text_full: visibleText,
    styled_hash: styledStates,
    overflow_x: overflowX,
  };
}
"""

CONTROLS_SCRIPT = r"""
() => {
  const nodes = [];
  for (const el of document.body?.querySelectorAll('[data-uid]') ?? []) {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) continue;
    const tag = el.localName;
    const cls = (el.getAttribute('class') || '').toLowerCase();
    const isInteractive = el.matches('a, button, input, textarea, select, form, th, [role="button"], [role="tab"]')
      || /(btn|button|nav|tab|search|pill|bar|card|filter|sort|date|toggle|menu|submit)/.test(cls);
    if (!isInteractive) continue;
    const text = (el.getAttribute('placeholder') || el.getAttribute('aria-label') || el.textContent || '')
      .trim().replace(/\s+/g, ' ').slice(0, 80);
    nodes.push({
      uid: el.getAttribute('data-uid'),
      tag,
      class: el.getAttribute('class') || '',
      text,
      box: {x: Math.round(r.x), y: Math.round(r.y), width: Math.round(r.width), height: Math.round(r.height)},
    });
  }
  return nodes.slice(0, 120);
}
"""


def _extract_json_list(text: str):
    stripped = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", stripped, re.DOTALL | re.IGNORECASE)
    candidate = fenced.group(1) if fenced else stripped
    parsed = json.loads(candidate)
    if not isinstance(parsed, list):
        raise ValueError("交互规格必须为 JSON 数组")
    specs = []
    for idx, item in enumerate(parsed, start=1):
        if not isinstance(item, dict):
            continue
        action = str(item.get("action", "")).lower()
        target = str(item.get("target", "")).strip()
        if action not in ("click", "fill", "hover") or not target:
            continue
        m_uid = re.match(r"""^\[data-uid=['"]?(u\d+)['"]?\]""", target)
        if m_uid:
            target = f'[data-uid="{m_uid.group(1)}"]'
        specs.append({
            "id": re.sub(r"[^\w-]+", "_", str(item.get("id") or f"case_{idx}")).strip("_"),
            "name": str(item.get("name") or f"交互 {idx}"),
            "action": action,
            "target": target,
            "value": str(item.get("value", "")) if action == "fill" else "",
            "expected": str(item.get("expected", "")),
        })
    return specs


def _extract_js(text: str) -> str:
    stripped = text.strip()
    fenced = re.search(r"```(?:javascript|js)?\s*(.*?)\s*```", stripped, re.DOTALL | re.IGNORECASE)
    code = fenced.group(1).strip() if fenced else stripped
    code = re.sub(r"^<script\b[^>]*>\s*", "", code, flags=re.IGNORECASE)
    code = re.sub(r"\s*</script>\s*$", "", code, flags=re.IGNORECASE)
    if not code:
        raise ValueError("模型未返回有效的 JavaScript 代码")
    return code


def inject_script(html: str, js_code: str) -> str:
    """Inject or replace <script id="ui-fixer-interactive"> before </body>."""
    soup = BeautifulSoup(html, "html.parser")
    old = soup.find("script", id="ui-fixer-interactive")
    if old is not None:
        old.decompose()
    script_tag = soup.new_tag("script", id="ui-fixer-interactive")
    script_tag.string = "\n" + js_code.strip() + "\n"
    if soup.body is not None:
        soup.body.append(script_tag)
    else:
        soup.append(script_tag)
    result = str(soup)
    if not result.lstrip().lower().startswith("<!doctype"):
        result = "<!doctype html>\n" + result
    return result


def run_interaction_tests(html: str, specs: list, viewport=(1280, 860), states_dir: Path = None):
    """Execute real Playwright interactions with JS enabled and measure pass rate."""
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PROJECT_ROOT / ".venv/ms-playwright"))
    width, height = viewport
    if states_dir is not None:
        states_dir.mkdir(parents=True, exist_ok=True)
    results = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for idx, spec in enumerate(specs, start=1):
                context = browser.new_context(
                    viewport={"width": width, "height": height},
                    device_scale_factor=1,
                    java_script_enabled=True,
                    service_workers="block",
                    reduced_motion="reduce",
                )
                page_errors = []
                console_errors = []
                try:
                    context.route("**/*", lambda route: route.abort())
                    page = context.new_page()
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
                    page.set_content(html, wait_until="load", timeout=15_000)
                    page.wait_for_timeout(120)
                    if idx == 1 and states_dir is not None:
                        page.screenshot(path=str(states_dir / "state_00_initial.png"), full_page=True)

                    before_fp = page.evaluate(STATE_FP_SCRIPT)
                    loc = page.locator(spec["target"]).first
                    count = loc.count()
                    action_error = None
                    if count == 0:
                        action_error = f"selector not found: {spec['target']}"
                    else:
                        try:
                            if spec["action"] == "fill":
                                loc.fill(spec["value"] or "test", timeout=5_000)
                                loc.dispatch_event("input")
                            elif spec["action"] == "click":
                                # If target is already active (e.g., default active nav tab),
                                # click an inactive sibling first so clicking target tests a real switch-back.
                                switched_away = page.evaluate(
                                    """(sel) => {
                                      const el = document.querySelector(sel);
                                      if (!el) return false;
                                      const isActive = el.classList.contains('active')
                                        || el.getAttribute('aria-selected') === 'true'
                                        || el.getAttribute('data-active') === 'true';
                                      if (!isActive || !el.parentElement) return false;
                                      const sib = Array.from(el.parentElement.children).find(c =>
                                        c !== el && c.matches('a, button, li, [role="tab"], [data-uid]')
                                        && !c.classList.contains('active')
                                        && c.getAttribute('aria-selected') !== 'true'
                                      );
                                      if (!sib) return false;
                                      sib.click();
                                      return true;
                                    }""",
                                    spec["target"],
                                )
                                if switched_away:
                                    page.wait_for_timeout(120)
                                    before_fp = page.evaluate(STATE_FP_SCRIPT)
                                loc.click(timeout=5_000, force=True)
                            elif spec["action"] == "hover":
                                loc.hover(timeout=5_000, force=True)
                        except Exception as err:
                            action_error = str(err).splitlines()[0]
                    page.wait_for_timeout(180)
                    after_fp = page.evaluate(STATE_FP_SCRIPT)

                    changed = (
                        after_fp["visible_rows"] != before_fp["visible_rows"]
                        or after_fp["active_els"] != before_fp["active_els"]
                        or after_fp["overlays"] != before_fp["overlays"]
                        or after_fp["table_order"] != before_fp["table_order"]
                        or after_fp["text_full"] != before_fp["text_full"]
                        or after_fp["styled_hash"] != before_fp["styled_hash"]
                    )
                    passed = action_error is None and not page_errors and changed
                    overflow_x_delta = max(0, after_fp["overflow_x"] - before_fp["overflow_x"])
                    screenshot_path = None
                    if states_dir is not None:
                        screenshot_path = states_dir / f"state_{idx:02d}_{spec['id']}.png"
                        page.screenshot(path=str(screenshot_path), full_page=True)
                    results.append({
                        "id": spec["id"],
                        "name": spec["name"],
                        "action": spec["action"],
                        "target": spec["target"],
                        "passed": passed,
                        "dom_changed": changed,
                        "overflow_x_delta": overflow_x_delta,
                        "action_error": action_error,
                        "page_errors": page_errors,
                        "console_errors": console_errors,
                        "overlays_after": after_fp["overlays"],
                        "rows_before_after": [before_fp["visible_rows"], after_fp["visible_rows"]],
                        "screenshot": screenshot_path.name if screenshot_path else None,
                    })
                finally:
                    context.close()
        finally:
            browser.close()
    passed_count = sum(1 for r in results if r["passed"])
    total = len(results)
    total_js_errors = sum(len(r["page_errors"]) for r in results)
    return {
        "passed": passed_count,
        "total": total,
        "pass_rate": round(passed_count / total, 4) if total else 0.0,
        "js_errors": total_js_errors,
        "cases": results,
    }


def _parse_visual_review(text: str):
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text.strip(), re.DOTALL | re.IGNORECASE)
    try:
        data = json.loads(fenced.group(1) if fenced else text.strip())
        if isinstance(data, dict) and isinstance(data.get("visual_ok"), bool):
            return {
                "visual_ok": data["visual_ok"],
                "summary": str(data.get("summary", "")),
                "issues": list(data.get("issues", [])) if isinstance(data.get("issues"), list) else [],
            }
    except ValueError:
        pass
    return {"visual_ok": True, "summary": text.strip()[:200], "issues": []}


def build_state_grid(states_dir: Path, test_result: dict, out_path: Path) -> bool:
    """Stitch initial state + all interaction states into a labeled multi-state grid PNG."""
    tiles = []
    init_png = states_dir / "state_00_initial.png"
    if init_png.is_file():
        tiles.append(("0. Initial State", True, init_png))
    for idx, case in enumerate(test_result.get("cases", []), start=1):
        shot = case.get("screenshot")
        if shot and (states_dir / shot).is_file():
            tiles.append((f"{idx}. {case['id']} ({case['action']})", case["passed"], states_dir / shot))
    if not tiles:
        return False

    tile_w, tile_h = 560, 380
    header_h = 30
    cols = 2 if len(tiles) <= 4 else 3
    rows = math.ceil(len(tiles) / cols)
    pad = 12
    canvas_w = cols * tile_w + (cols + 1) * pad
    canvas_h = rows * (tile_h + header_h) + (rows + 1) * pad
    canvas = np.full((canvas_h, canvas_w, 3), 24, dtype=np.uint8)

    for i, (label, ok, img_path) in enumerate(tiles):
        r, c = divmod(i, cols)
        x = pad + c * (tile_w + pad)
        y = pad + r * (tile_h + header_h + pad)
        img = read_rgb(img_path)
        ih, iw = img.shape[:2]
        scale = min(tile_w / iw, tile_h / ih)
        nw, nh = max(1, int(round(iw * scale))), max(1, int(round(ih * scale)))
        resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)
        cell = np.full((header_h + tile_h, tile_w, 3), 255, dtype=np.uint8)
        cell[header_h:header_h + nh, 0:nw] = resized
        bgr = cv2.cvtColor(cell, cv2.COLOR_RGB2BGR)
        bar_color = (46, 125, 50) if ok else (45, 45, 180)
        cv2.rectangle(bgr, (0, 0), (tile_w - 1, header_h - 1), bar_color, -1)
        badge = "PASS" if ok else "FAIL"
        cv2.putText(bgr, f"{label[:42]} [{badge}]", (8, 20),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (255, 255, 255), 1, cv2.LINE_AA)
        canvas[y:y + header_h + tile_h, x:x + tile_w] = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)

    Image.fromarray(canvas).save(out_path)
    return True


def make_interactive(client, static_html: str, output_dir: Path, *,
                     baseline_html: str = None, viewport=(1280, 860), max_repair_rounds: int = 2):
    """Turn a static HTML page into a Playwright-verified interactive HTML app with dual-loop checks."""
    output_dir.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PROJECT_ROOT / ".venv/ms-playwright"))

    anchored_html = inject_anchors(compact_placeholder(static_html))
    render_html = inline_placeholder(anchored_html)
    preview_png = output_dir / "static_preview.png"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]},
                                      device_scale_factor=1, java_script_enabled=False)
            ctx.route("**/*", lambda route: route.abort())
            page = ctx.new_page()
            page.set_content(render_html, wait_until="load", timeout=15_000)
            page.screenshot(path=str(preview_png), full_page=True)
            controls = page.evaluate(CONTROLS_SCRIPT)
            ctx.close()
        finally:
            browser.close()

    total_tokens = 0
    logging.info("交互阶段 1/3：根据截图与 %d 个 DOM 控件推理交互规格", len(controls))
    spec_prompt = (
        "请根据网页截图与下方带 `data-uid` 的可交互控件清单，全面推理该页面所有合理的真实动态交互规格（不限数量，返回 JSON 数组）：\n"
        + json.dumps(controls, ensure_ascii=False, separators=(",", ":"))
    )
    spec_ans = client.complete(INTERACTION_SPEC_SYSTEM, spec_prompt, [("当前静态网页渲染", preview_png)])
    if spec_ans.total_tokens:
        total_tokens += spec_ans.total_tokens
    specs = _extract_json_list(spec_ans.text)
    if not specs:
        raise RuntimeError("未能推理出可测试的交互规格")
    write_json(output_dir / "interaction_specs.json", specs)
    logging.info("已推理 %d 项交互规格：%s", len(specs), ", ".join(s["name"] for s in specs))

    # Measure static baseline pass rate on the exact same specs
    baseline_src = inline_placeholder(inject_anchors(compact_placeholder(baseline_html or static_html)))
    baseline_test = run_interaction_tests(baseline_src, specs, viewport=viewport)
    logging.info("静态基线交互通过率：%d/%d (%.1f%%)",
                 baseline_test["passed"], baseline_test["total"], baseline_test["pass_rate"] * 100)

    # Inject JS + verify + dual-loop visual review & repair
    logging.info("交互阶段 2/3：生成并注入原生 JavaScript 交互逻辑")
    js_prompt = (
        "请为下方锚点 HTML 实现以下全部交互规格（仅输出纯 JavaScript 代码）：\n"
        + json.dumps({"specs": specs, "html": anchored_html}, ensure_ascii=False, separators=(",", ":"))
    )
    js_ans = client.complete(JS_INJECT_SYSTEM, js_prompt, [("当前静态网页渲染", preview_png)])
    if js_ans.total_tokens:
        total_tokens += js_ans.total_tokens
    js_code = _extract_js(js_ans.text)
    interactive_html = inject_script(render_html, js_code)

    states_dir = output_dir / "states"
    grid_path = states_dir / "state_grid.png"

    def _evaluate_dual_loop(html_candidate):
        nonlocal total_tokens
        res = run_interaction_tests(html_candidate, specs, viewport=viewport, states_dir=states_dir)
        init_png = states_dir / "state_00_initial.png"
        init_diff = 0.0
        if init_png.is_file():
            init_diff = round(float(diff_map(read_rgb(preview_png), read_rgb(init_png)).mean() * 100), 4)
        zero_reg = init_diff <= 0.5
        has_grid = build_state_grid(states_dir, res, grid_path)
        v_review = {"visual_ok": True, "summary": "", "issues": []}
        if has_grid:
            v_ans = client.complete(
                INTERACTION_VISUAL_CRITIC_SYSTEM,
                "请审查以下多态交互截图网格（初始态 + 各交互后状态），返回视觉验收 JSON。",
                [("多态交互状态网格", grid_path)],
            )
            if v_ans.total_tokens:
                total_tokens += v_ans.total_tokens
            v_review = _parse_visual_review(v_ans.text)
        return res, init_diff, zero_reg, v_review, has_grid

    test_result, initial_diff_pct, initial_zero_reg, visual_review, has_grid = _evaluate_dual_loop(interactive_html)
    logging.info("交互双闭环第 1 次：功能 %d/%d (%.1f%%)，JS 报错 %d，初始帧差异 %.3f%%，视觉验收 %s",
                 test_result["passed"], test_result["total"], test_result["pass_rate"] * 100,
                 test_result["js_errors"], initial_diff_pct,
                 "通过" if visual_review["visual_ok"] else "需修复")

    repair_rounds = 0
    for r_idx in range(1, max_repair_rounds + 1):
        functional_ok = test_result["passed"] == test_result["total"] and test_result["js_errors"] == 0
        if functional_ok and initial_zero_reg and visual_review["visual_ok"]:
            break
        repair_rounds = r_idx
        failed_cases = [c for c in test_result["cases"] if not c["passed"]]
        logging.info("交互阶段 3/3：第 %d/%d 轮双闭环自修复（功能失败 %d，初始回归=%s，视觉问题 %d）",
                     r_idx, max_repair_rounds, len(failed_cases),
                     not initial_zero_reg, len(visual_review["issues"]))
        repair_prompt = (
            "上次注入的 JavaScript 在 Playwright 功能测试或视觉验收中存在问题，请修复并输出完整的纯 JavaScript 代码：\n"
            + json.dumps({
                "specs": specs,
                "failed_cases": failed_cases,
                "initial_frame_regression": not initial_zero_reg,
                "initial_diff_pct": initial_diff_pct,
                "visual_issues": visual_review["issues"],
                "previous_js": js_code,
                "controls": controls,
            }, ensure_ascii=False, separators=(",", ":"))
        )
        repair_images = [("当前静态网页渲染", preview_png)]
        if has_grid:
            repair_images.append(("当前多态交互截图网格", grid_path))
        fix_ans = client.complete(JS_INJECT_SYSTEM, repair_prompt, repair_images)
        if fix_ans.total_tokens:
            total_tokens += fix_ans.total_tokens
        js_code = _extract_js(fix_ans.text)
        interactive_html = inject_script(render_html, js_code)
        test_result, initial_diff_pct, initial_zero_reg, visual_review, has_grid = _evaluate_dual_loop(interactive_html)
        logging.info("交互双闭环修复后第 %d 次：功能 %d/%d (%.1f%%)，JS 报错 %d，初始帧差异 %.3f%%，视觉验收 %s",
                     r_idx, test_result["passed"], test_result["total"], test_result["pass_rate"] * 100,
                     test_result["js_errors"], initial_diff_pct,
                     "通过" if visual_review["visual_ok"] else "需修复")

    interactive_path = output_dir / "interactive.html"
    interactive_path.write_text(interactive_html, encoding="utf-8")
    report = {
        "model": client.model,
        "specs_count": len(specs),
        "repair_rounds": repair_rounds,
        "total_tokens": total_tokens,
        "initial_frame_diff_pct": initial_diff_pct,
        "initial_zero_regression": initial_zero_reg,
        "visual_review": visual_review,
        "state_grid": str(grid_path) if has_grid else None,
        "baseline_interaction": {
            "passed": baseline_test["passed"],
            "total": baseline_test["total"],
            "pass_rate": baseline_test["pass_rate"],
            "js_errors": baseline_test["js_errors"],
        },
        "interactive_result": test_result,
        "interactive_html": str(interactive_path),
    }
    write_json(output_dir / "interaction_report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description="为静态 HTML 自动注入可验证的动态交互逻辑")
    parser.add_argument("--html", required=True, type=Path, help="输入的静态 HTML 路径")
    parser.add_argument("--baseline-html", type=Path, help="用于对照的静态基线 HTML（默认同 --html）")
    parser.add_argument("--out", required=True, type=Path, help="输出目录")
    parser.add_argument("--width", type=int, default=1280)
    parser.add_argument("--height", type=int, default=860)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    client = LLMClient(PROJECT_ROOT / ".env")
    static_html = args.html.resolve().read_text(encoding="utf-8")
    base_html = args.baseline_html.resolve().read_text(encoding="utf-8") if args.baseline_html else static_html
    report = make_interactive(client, static_html, args.out.resolve(),
                              baseline_html=base_html, viewport=(args.width, args.height))
    b = report["baseline_interaction"]
    f = report["interactive_result"]
    print(f"交互通过率：静态基线 {b['passed']}/{b['total']} ({b['pass_rate']*100:.1f}%) "
          f"-> 动态交互版 {f['passed']}/{f['total']} ({f['pass_rate']*100:.1f}%)，"
          f"JS 报错 {f['js_errors']}，Token {report['total_tokens']}")
    print(report["interactive_html"])


if __name__ == "__main__":
    main()
