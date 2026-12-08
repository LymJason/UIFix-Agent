"""Screenshot-to-Interactive-HTML: generate static HTML from a design image, then click any element to add & verify real JS interactions."""

import argparse
import base64
import json
import logging
import re
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from src.agent import compact_placeholder, extract_html, inline_placeholder
from src.interactivity import _extract_js, inject_script, make_interactive, run_interaction_tests
from src.llm_client import LLMClient
from src.patch_engine import apply_patches, inject_anchors

ROOT = Path(__file__).resolve().parent
INPUTS_DIR = ROOT / "inputs"
OUTPUTS_DIR = ROOT / "outputs"

TARGETED_JS_SYSTEM = """你是精通原生 JavaScript（Vanilla JS）的前端工程师。
用户在网页上亲手点选了一个带 `data-uid` 锚点的具体元素，并用自然语言描述了希望它具备的交互效果。
请你**仅输出纯 JavaScript 代码**（不要输出 HTML 或 CSS），为该元素（及必要的同类元素）实现完整、美观、流畅的交互逻辑。

必须遵守：
1. 只输出纯 JavaScript 代码（可用 ```js ... ``` 包裹），不要任何解释文字。
2. 如果已有 `existing_js`，请保留其他元素的已有功能不被破坏，**若用户对同一个 `data-uid` 再次修改，必须替换掉该元素原来的旧逻辑而不是重复绑定**，输出合并去重后的完整 JS。
3. 严禁在页面初始加载时修改原有视觉布局，所有变化仅在用户触发交互后发生；动态创建的 Toast/Modal/Tooltip 必须先清除或复用已有同类型节点，避免反复点击时叠出多个重复弹窗。
4. 交互必须产生真实可观察的 DOM 变化（如过滤表格行、切换高亮态、弹出美观的 Toast/Modal、悬浮 Tooltip、排序、数据切换等），所有动态弹窗/提示条带 `data-ui-toast="true"` 或 `data-ui-tooltip="true"`，样式精致且可关闭。
5. 对所有 `querySelector` 做空值保护，确保零运行时异常（`pageerror = 0`）。"""

PICKER_BRIDGE_SCRIPT = r"""
<script id="ui-fixer-picker-bridge">
(() => {
  let pickMode = true;
  let hoverBox = null;
  let selectBox = null;
  let selectedTarget = null;

  function makeBox(color, fill, animate) {
    const el = document.createElement('div');
    el.setAttribute('data-picker-overlay', 'true');
    el.style.cssText = `position:fixed;pointer-events:none;z-index:2147483646;border:2px solid ${color};background:${fill};border-radius:4px;display:none;${animate ? 'transition:all 60ms ease;' : ''}`;
    document.body.appendChild(el);
    return el;
  }

  function placeBox(box, target) {
    if (!target || !document.contains(target)) {
      box.style.display = 'none';
      return;
    }
    const r = target.getBoundingClientRect();
    if (r.width === 0 && r.height === 0) {
      box.style.display = 'none';
      return;
    }
    box.style.left = r.left + 'px';
    box.style.top = r.top + 'px';
    box.style.width = r.width + 'px';
    box.style.height = r.height + 'px';
    box.style.display = 'block';
  }

  function syncSelectedBox() {
    if (!pickMode || !selectedTarget) {
      if (selectBox) selectBox.style.display = 'none';
      return;
    }
    if (!selectBox) selectBox = makeBox('#10b981', 'rgba(16,185,129,0.16)', false);
    placeBox(selectBox, selectedTarget);
  }

  function clearSelection() {
    selectedTarget = null;
    if (selectBox) selectBox.style.display = 'none';
  }

  function findUidTarget(el) {
    while (el && el !== document.body) {
      if (el.getAttribute && el.getAttribute('data-picker-overlay')) return null;
      if (el.getAttribute && el.getAttribute('data-uid')) return el;
      el = el.parentElement;
    }
    return null;
  }

  window.addEventListener('message', (e) => {
    if (!e.data) return;
    if (e.data.type === 'set-mode') {
      pickMode = e.data.mode === 'pick';
      if (!pickMode) {
        if (hoverBox) hoverBox.style.display = 'none';
        if (selectBox) selectBox.style.display = 'none';
      } else {
        if (e.data.selectedUid) {
          selectedTarget = document.querySelector(`[data-uid="${e.data.selectedUid}"]`);
        }
        syncSelectedBox();
      }
      document.body.style.cursor = pickMode ? 'crosshair' : '';
    } else if (e.data.type === 'clear-selection') {
      clearSelection();
    }
  });

  document.addEventListener('mousemove', (e) => {
    if (!pickMode || selectedTarget) {
      if (hoverBox) hoverBox.style.display = 'none';
      return;
    }
    if (!hoverBox) hoverBox = makeBox('#6366f1', 'rgba(99,102,241,0.14)', true);
    const target = findUidTarget(e.target);
    if (!target) { hoverBox.style.display = 'none'; return; }
    placeBox(hoverBox, target);
  }, true);

  document.addEventListener('mouseleave', () => {
    if (hoverBox) hoverBox.style.display = 'none';
  });

  window.addEventListener('scroll', syncSelectedBox, true);
  window.addEventListener('resize', syncSelectedBox);

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && pickMode && selectedTarget) {
      clearSelection();
      window.parent.postMessage({ type: 'selection-cleared' }, '*');
    }
  });

  document.addEventListener('click', (e) => {
    if (!pickMode) {
      const link = e.target && e.target.closest ? e.target.closest('a[href]') : null;
      if (link) {
        const href = (link.getAttribute('href') || '').trim();
        if (!href || href === '#' || href.startsWith('#') || href.startsWith('/')) {
          e.preventDefault();
        }
      }
      return;
    }
    const target = findUidTarget(e.target);
    if (!target) return;
    e.preventDefault();
    e.stopPropagation();
    selectedTarget = target;
    if (hoverBox) hoverBox.style.display = 'none';
    syncSelectedBox();
    const text = (target.getAttribute('placeholder') || target.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 120);
    const cs = getComputedStyle(target);
    window.parent.postMessage({
      type: 'element-picked',
      uid: target.getAttribute('data-uid'),
      tag: target.localName,
      cls: target.getAttribute('class') || '',
      text,
      outerHtml: target.outerHTML.slice(0, 450),
      styles: {
        color: cs.color,
        backgroundColor: cs.backgroundColor,
        fontSize: cs.fontSize,
        fontWeight: cs.fontWeight,
        fontFamily: cs.fontFamily,
        borderRadius: cs.borderRadius,
        textAlign: cs.textAlign,
        padding: cs.padding,
      },
    }, '*');
  }, true);

  document.addEventListener('submit', (e) => {
    e.preventDefault();
  }, true);

  document.body.style.cursor = 'crosshair';
})();
</script>
"""

UI_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>Design2Interactive — 静态图生成动态可交互网页</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif;
    background: #0f172a;
    color: #f1f5f9;
    display: flex;
    height: 100vh;
    overflow: hidden;
    font-size: 13px;
  }
  .stage {
    flex: 1;
    display: flex;
    flex-direction: column;
    min-width: 0;
  }
  .toolbar {
    height: 52px;
    background: #111827;
    border-bottom: 1px solid #334155;
    padding: 0 16px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
  }
  .mode-group { display: flex; gap: 6px; align-items: center; }
  button {
    border: none;
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 12.5px;
    font-weight: 600;
    cursor: pointer;
    background: #1e293b;
    color: #cbd5e1;
    border: 1px solid #334155;
    white-space: nowrap;
  }
  button.active, button.primary { background: #6366f1; color: #fff; border-color: #6366f1; }
  button.primary:hover { background: #4f46e5; }
  button.success { background: #059669; color: #fff; border-color: #059669; }
  button.success:hover { background: #047857; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  .frame-wrap {
    flex: 1;
    background: #1e293b;
    padding: 12px;
    overflow: auto;
  }
  iframe {
    width: 100%;
    height: 100%;
    border: none;
    border-radius: 8px;
    background: #fff;
  }
  .panel {
    width: 356px;
    background: #111827;
    border-left: 1px solid #334155;
    padding: 14px 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    overflow-y: auto;
  }
  h2 { font-size: 15px; font-weight: 700; }
  .box {
    background: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 11px 12px;
  }
  .label { font-size: 11px; color: #94a3b8; font-weight: 700; margin-bottom: 6px; text-transform: uppercase; letter-spacing: 0.4px; }
  .uid-pill {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    background: #312e81;
    color: #a5b4fc;
    font-family: ui-monospace, monospace;
    font-weight: 700;
    font-size: 12px;
  }
  textarea, select, input {
    width: 100%;
    background: #0f172a;
    color: #f8fafc;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 7px 8px;
    font-size: 12.5px;
    font-family: inherit;
    margin-top: 6px;
  }
  .history { display: flex; flex-direction: column; gap: 7px; }
  .h-item {
    background: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 8px 10px;
    font-size: 12px;
  }
  .pass { color: #34d399; font-weight: 700; }
  .fail { color: #f87171; font-weight: 700; }
  .status { font-size: 12px; color: #a5b4fc; min-height: 18px; line-height: 1.45; }
  .row { display: flex; gap: 6px; align-items: center; margin-top: 6px; }
  .sub-tabs { display: flex; gap: 6px; margin-bottom: 10px; }
  .sub-tabs button { flex: 1; padding: 6px 8px; font-size: 12px; }
  .sub-pane { display: none; }
  .sub-pane.active { display: block; }
  .prop-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 6px; }
  .prop-field label { display: block; font-size: 11px; color: #94a3b8; margin-bottom: 2px; }
  .prop-field input[type="color"] { height: 32px; padding: 2px 4px; cursor: pointer; }
  .danger { background: #991b1b; color: #fff; border-color: #991b1b; }
  .danger:hover { background: #7f1d1d; }
  .progress-wrap {
    display: none;
    background: #0f172a;
    border: 1px solid #334155;
    border-radius: 8px;
    padding: 9px 11px;
  }
  .progress-wrap.show { display: block; }
  .progress-head {
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 11.5px;
    color: #cbd5e1;
    margin-bottom: 6px;
  }
  .progress-track {
    width: 100%;
    height: 7px;
    background: #1e293b;
    border-radius: 999px;
    overflow: hidden;
  }
  .progress-fill {
    height: 100%;
    width: 0%;
    border-radius: 999px;
    background: linear-gradient(90deg, #6366f1, #38bdf8);
    transition: width 0.35s ease;
  }
  .progress-fill.done { background: #10b981; }
  .progress-fill.err { background: #ef4444; }
</style>
</head>
<body>
  <div class="stage">
    <div class="toolbar">
      <div class="mode-group">
        <button id="pickBtn" class="active">🛠 修改模式</button>
        <button id="playBtn">👁 预览模式</button>
        <span id="modeHint" style="color:#a5b4fc;font-size:12px;margin-left:6px">修改模式：点击左侧元素选择要修改的目标</span>
      </div>
      <div class="mode-group">
        <button id="autoInteractBtn" class="success">⚡ 一键全自动赋予交互</button>
        <span id="modelLabel" style="color:#94a3b8;font-size:12px"></span>
        <button id="undoBtn" disabled>撤销</button>
        <button id="downloadBtn">导出 HTML</button>
      </div>
    </div>
    <div class="frame-wrap">
      <iframe id="preview" sandbox="allow-scripts allow-same-origin"></iframe>
    </div>
  </div>

  <aside class="panel">
    <h2>静态图 → 动态可交互网页</h2>

    <div class="progress-wrap" id="progressWrap">
      <div class="progress-head">
        <span id="progressText">准备中...</span>
        <span id="progressMeta" style="color:#a5b4fc;font-family:ui-monospace,monospace">0% · 0.0s</span>
      </div>
      <div class="progress-track">
        <div class="progress-fill" id="progressFill"></div>
      </div>
    </div>

    <div class="box">
      <div class="label">① 上传设计图生成 / 导入本地 HTML</div>
      <input type="file" id="imgUpload" accept="image/png,image/jpeg">
      <button id="genStaticBtn" class="primary" style="width:100%;margin-top:8px">生成锚点 HTML</button>
      <div style="border-top:1px solid #334155;margin:10px 0"></div>
      <div class="row" style="align-items:center">
        <input type="file" id="htmlUpload" accept=".html,.htm" style="flex:1;margin-top:0">
        <button id="importHtmlBtn">导入 HTML</button>
      </div>
    </div>

    <div class="box">
      <div class="row" style="align-items:center;justify-content:space-between">
        <div class="label" style="margin:0">② 当前选中元素（修改模式）</div>
        <button id="clearPickBtn" style="padding:2px 8px;font-size:11px;display:none">取消选中</button>
      </div>
      <div id="pickedInfo" style="color:#94a3b8;margin-top:6px">在「🛠 修改模式」下，点击左侧网页任意元素即可锁定修改</div>
    </div>

    <div class="box">
      <div class="sub-tabs">
        <button id="tabInteractBtn" class="active">⚡ 赋予交互 (AI)</button>
        <button id="tabStyleBtn">🎨 外观与文案 (即时)</button>
      </div>

      <div id="paneInteract" class="sub-pane active">
        <div class="label">定义交互意图 → AI 注入 JS &amp; 自动验收</div>
        <select id="actionType">
          <option value="click">点击触发 (click)</option>
          <option value="fill">输入触发 (fill)</option>
          <option value="hover">悬浮触发 (hover)</option>
        </select>
        <input id="fillValue" placeholder="输入测试词（fill 时用于 Playwright 自动验证，如 Helios）" style="display:none">
        <textarea id="intentInput" rows="3" placeholder="例如：点击后弹出升级套餐弹窗，支持切换月付/年付并关闭"></textarea>
        <button id="applyBtn" class="primary" style="width:100%;margin-top:8px" disabled>AI 增量注入 JS 并验证</button>
      </div>

      <div id="paneStyle" class="sub-pane">
        <div class="label">零 Token 即时微调（颜色 / 字体 / 排版 / 文案）</div>
        <div class="prop-field">
          <label>文本内容（留空不改）</label>
          <input id="stText" placeholder="修改该元素文字...">
        </div>
        <div class="prop-grid">
          <div class="prop-field">
            <label>文字颜色</label>
            <input type="color" id="stColor" value="#0f172a">
          </div>
          <div class="prop-field">
            <label>背景颜色</label>
            <input type="color" id="stBg" value="#ffffff">
          </div>
          <div class="prop-field">
            <label>字号 (px)</label>
            <input type="number" id="stFontSize" min="8" max="72" placeholder="14">
          </div>
          <div class="prop-field">
            <label>圆角 (px)</label>
            <input type="number" id="stRadius" min="0" max="60" placeholder="6">
          </div>
          <div class="prop-field">
            <label>字体族</label>
            <select id="stFontFamily">
              <option value="">保持原字体</option>
              <option value="-apple-system, BlinkMacSystemFont, 'PingFang SC', sans-serif">现代无衬线</option>
              <option value="Georgia, 'Times New Roman', serif">经典衬线体</option>
              <option value="ui-monospace, SFMono-Regular, Menlo, monospace">等宽代码体</option>
            </select>
          </div>
          <div class="prop-field">
            <label>字重</label>
            <select id="stFontWeight">
              <option value="">保持字重</option>
              <option value="400">常规 (400)</option>
              <option value="600">半粗 (600)</option>
              <option value="700">加粗 (700)</option>
            </select>
          </div>
          <div class="prop-field">
            <label>对齐方式</label>
            <select id="stTextAlign">
              <option value="">保持对齐</option>
              <option value="left">左对齐</option>
              <option value="center">居中</option>
              <option value="right">右对齐</option>
            </select>
          </div>
          <div class="prop-field">
            <label>内边距 (如 8px 14px)</label>
            <input id="stPadding" placeholder="8px 14px">
          </div>
        </div>
        <div class="row" style="margin-top:10px">
          <button id="applyStyleBtn" class="primary" style="flex:1" disabled>应用样式修改</button>
          <button id="removeElBtn" class="danger" disabled>删除元素</button>
        </div>
      </div>

      <div class="status" id="statusBar" style="margin-top:8px"></div>
    </div>

    <div>
      <div class="label">已验证交互清单（Playwright）</div>
      <div class="history" id="historyList"></div>
    </div>
  </aside>

<script>
let picked = null;
let mode = 'pick';
let currentCleanHtml = '';
let progressTimer = null;
let progressStartMs = 0;

function startProgress(initialText) {
  const wrap = document.getElementById('progressWrap');
  const fill = document.getElementById('progressFill');
  const text = document.getElementById('progressText');
  const meta = document.getElementById('progressMeta');
  wrap.classList.add('show');
  fill.classList.remove('done', 'err');
  fill.style.width = '8%';
  text.textContent = initialText;
  progressStartMs = Date.now();
  meta.textContent = '8% · 0.0s';
  let displayPct = 8;
  clearInterval(progressTimer);
  progressTimer = setInterval(async () => {
    const elapsed = ((Date.now() - progressStartMs) / 1000).toFixed(1);
    try {
      const res = await fetch('/api/progress');
      if (res.ok) {
        const p = await res.json();
        if (p.stage) text.textContent = p.stage;
        const targetPct = Math.max(displayPct, p.percent || 8);
        // Smooth trickle while waiting for LLM response
        displayPct = Math.min(92, targetPct > displayPct ? targetPct : displayPct + 1.2);
      }
    } catch (_) {}
    fill.style.width = `${Math.round(displayPct)}%`;
    meta.textContent = `${Math.round(displayPct)}% · ${elapsed}s`;
  }, 500);
}

function finishProgress(ok, msg) {
  clearInterval(progressTimer);
  const fill = document.getElementById('progressFill');
  const text = document.getElementById('progressText');
  const meta = document.getElementById('progressMeta');
  const elapsed = ((Date.now() - progressStartMs) / 1000).toFixed(1);
  fill.style.width = '100%';
  fill.classList.add(ok ? 'done' : 'err');
  text.textContent = msg;
  meta.textContent = `${ok ? '100%' : '中断'} · ${elapsed}s`;
}

async function loadState() {
  const res = await fetch('/api/state');
  const data = await res.json();
  document.getElementById('modelLabel').textContent = '模型: ' + data.model;
  document.getElementById('undoBtn').disabled = !data.can_undo;
  currentCleanHtml = data.clean_html || '';
  document.getElementById('preview').srcdoc = data.preview_html;
  renderHistory(data.interactions || []);
}

function setMode(next) {
  mode = next;
  document.getElementById('pickBtn').classList.toggle('active', mode === 'pick');
  document.getElementById('playBtn').classList.toggle('active', mode === 'play');
  document.getElementById('modeHint').textContent = mode === 'pick'
    ? '修改模式：点击左侧元素锁定修改（Esc 取消选中）'
    : '预览模式：可直接点击/输入体验修改后的交互';
  const frame = document.getElementById('preview');
  if (frame.contentWindow) {
    frame.contentWindow.postMessage({ type: 'set-mode', mode, selectedUid: picked ? picked.uid : null }, '*');
  }
}

function clearPickedUI() {
  picked = null;
  document.getElementById('applyBtn').disabled = true;
  document.getElementById('applyStyleBtn').disabled = true;
  document.getElementById('removeElBtn').disabled = true;
  document.getElementById('clearPickBtn').style.display = 'none';
  document.getElementById('pickedInfo').textContent = '在「🛠 修改模式」下，点击左侧网页任意元素即可锁定修改';
}

document.getElementById('clearPickBtn').onclick = () => {
  clearPickedUI();
  const frame = document.getElementById('preview');
  if (frame.contentWindow) frame.contentWindow.postMessage({ type: 'clear-selection' }, '*');
};

document.getElementById('preview').onload = () => setMode(mode);
document.getElementById('pickBtn').onclick = () => setMode('pick');
document.getElementById('playBtn').onclick = () => setMode('play');
document.getElementById('actionType').onchange = (e) => {
  document.getElementById('fillValue').style.display = e.target.value === 'fill' ? 'block' : 'none';
};

function rgbToHex(rgb) {
  const m = (rgb || '').match(/\d+/g);
  if (!m || m.length < 3) return null;
  if (m.length >= 4 && Number(m[3]) === 0) return null;
  return '#' + m.slice(0, 3).map(v => Number(v).toString(16).padStart(2, '0')).join('');
}

let styleTouched = { color: false, bg: false };
document.getElementById('stColor').oninput = () => { styleTouched.color = true; };
document.getElementById('stBg').oninput = () => { styleTouched.bg = true; };

document.getElementById('tabInteractBtn').onclick = () => {
  document.getElementById('tabInteractBtn').classList.add('active');
  document.getElementById('tabStyleBtn').classList.remove('active');
  document.getElementById('paneInteract').classList.add('active');
  document.getElementById('paneStyle').classList.remove('active');
};
document.getElementById('tabStyleBtn').onclick = () => {
  document.getElementById('tabStyleBtn').classList.add('active');
  document.getElementById('tabInteractBtn').classList.remove('active');
  document.getElementById('paneStyle').classList.add('active');
  document.getElementById('paneInteract').classList.remove('active');
};

window.addEventListener('message', (e) => {
  if (!e.data) return;
  if (e.data.type === 'selection-cleared') {
    clearPickedUI();
    return;
  }
  if (e.data.type === 'element-picked') {
    picked = e.data;
    styleTouched = { color: false, bg: false };
    document.getElementById('clearPickBtn').style.display = 'inline-block';
    document.getElementById('pickedInfo').innerHTML =
      `<span class="uid-pill">${picked.uid}</span> <code>&lt;${picked.tag}&gt;</code>` +
      (picked.cls ? ` <span style="color:#94a3b8">.${picked.cls.split(' ').slice(0, 2).join('.')}</span>` : '') +
      `<div style="margin-top:5px;color:#e2e8f0">${picked.text || '(无文字视觉元素)'}</div>`;
    if (picked.tag === 'input' || picked.tag === 'textarea') {
      document.getElementById('actionType').value = 'fill';
      document.getElementById('fillValue').style.display = 'block';
    }
    const s = picked.styles || {};
    document.getElementById('stText').value = '';
    document.getElementById('stColor').value = rgbToHex(s.color) || '#0f172a';
    document.getElementById('stBg').value = rgbToHex(s.backgroundColor) || '#ffffff';
    document.getElementById('stFontSize').value = s.fontSize ? parseInt(s.fontSize, 10) || '' : '';
    document.getElementById('stRadius').value = s.borderRadius ? parseInt(s.borderRadius, 10) || 0 : '';
    document.getElementById('stFontFamily').value = '';
    document.getElementById('stFontWeight').value = '';
    document.getElementById('stTextAlign').value = '';
    document.getElementById('stPadding').value = '';
    document.getElementById('applyBtn').disabled = false;
    document.getElementById('applyStyleBtn').disabled = false;
    document.getElementById('removeElBtn').disabled = false;
  }
});

document.getElementById('applyStyleBtn').onclick = async () => {
  if (!picked) return;
  const patches = [];
  const css = {};
  if (styleTouched.color) css['color'] = document.getElementById('stColor').value;
  if (styleTouched.bg) css['background-color'] = document.getElementById('stBg').value;
  const fs = document.getElementById('stFontSize').value.trim();
  if (fs) css['font-size'] = fs + 'px';
  const rad = document.getElementById('stRadius').value.trim();
  if (rad !== '') css['border-radius'] = rad + 'px';
  const ff = document.getElementById('stFontFamily').value;
  if (ff) css['font-family'] = ff;
  const fw = document.getElementById('stFontWeight').value;
  if (fw) css['font-weight'] = fw;
  const ta = document.getElementById('stTextAlign').value;
  if (ta) css['text-align'] = ta;
  const pad = document.getElementById('stPadding').value.trim();
  if (pad) css['padding'] = pad;
  if (Object.keys(css).length) patches.push({ op: 'css', uid: picked.uid, set: css });
  const newText = document.getElementById('stText').value.trim();
  if (newText) patches.push({ op: 'set_text', uid: picked.uid, value: newText });
  if (!patches.length) {
    document.getElementById('statusBar').textContent = '请先修改至少一项样式或文案';
    return;
  }
  const res = await fetch('/api/style-patch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ uid: picked.uid, patches, label: '外观/文案微调' }),
  });
  const data = await res.json();
  if (res.ok) {
    document.getElementById('statusBar').textContent = `✅ 已即时更新 [${picked.uid}] 样式（0 Token，可撤销）`;
    await loadState();
  } else {
    document.getElementById('statusBar').textContent = '失败：' + (data.error || '更新失败');
  }
};

document.getElementById('removeElBtn').onclick = async () => {
  if (!picked) return;
  const res = await fetch('/api/style-patch', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ uid: picked.uid, patches: [{ op: 'remove', uid: picked.uid }], label: '删除元素' }),
  });
  if (res.ok) {
    clearPickedUI();
    document.getElementById('pickedInfo').textContent = '元素已删除（可点顶部「撤销」恢复）';
    document.getElementById('statusBar').textContent = '✅ 已删除选中元素';
    await loadState();
  }
};

function renderHistory(items) {
  const list = document.getElementById('historyList');
  list.innerHTML = '';
  for (const it of items) {
    const div = document.createElement('div');
    div.className = 'h-item';
    const cls = it.passed ? 'pass' : 'fail';
    const badge = it.passed ? '✓ PASS' : '✗ FAIL';
    div.innerHTML = `<div><span class="uid-pill">${it.uid}</span> <span class="${cls}">${badge}</span>${it.tokens ? ' (' + it.tokens + ' tok)' : ''}</div>
      <div style="margin-top:4px;color:#cbd5e1">${it.intent}</div>` +
      (!it.passed && it.reason ? `<div style="margin-top:3px;font-size:11px;color:#fca5a5">${it.reason}</div>` : '');
    list.appendChild(div);
  }
}

document.getElementById('genStaticBtn').onclick = async () => {
  const btn = document.getElementById('genStaticBtn');
  const status = document.getElementById('statusBar');
  const fileEl = document.getElementById('imgUpload');
  if (!fileEl.files || !fileEl.files[0]) {
    status.textContent = '请先选择要上传的 PNG/JPEG 设计图';
    return;
  }
  const payload = {
    filename: fileEl.files[0].name,
    image_data_url: await new Promise(resolve => {
      const r = new FileReader();
      r.onload = () => resolve(r.result);
      r.readAsDataURL(fileEl.files[0]);
    }),
  };
  btn.disabled = true;
  status.textContent = '';
  startProgress('正在读取设计图并发送给模型...');
  try {
    const res = await fetch('/api/generate-static', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '生成失败');
    clearPickedUI();
    document.getElementById('pickedInfo').textContent = '静态 HTML 已就绪！请在左侧点击任意元素修改或赋予交互';
    finishProgress(true, `静态锚点 HTML 生成完成（${data.tokens} Token）`);
    status.textContent = `✅ 初稿生成完成（消耗 ${data.tokens} Token），可点顶部「导出 HTML」保存，下次直接导入复用！`;
    setMode('pick');
    await loadState();
  } catch (err) {
    finishProgress(false, '生成失败');
    status.textContent = '失败：' + err.message;
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('importHtmlBtn').onclick = async () => {
  const fileEl = document.getElementById('htmlUpload');
  const status = document.getElementById('statusBar');
  if (!fileEl.files || !fileEl.files[0]) {
    status.textContent = '请先选择本地 .html 文件';
    return;
  }
  const file = fileEl.files[0];
  const html = await file.text();
  const res = await fetch('/api/import-html', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ filename: file.name, html }),
  });
  const data = await res.json();
  if (res.ok) {
    clearPickedUI();
    document.getElementById('pickedInfo').textContent = `已导入 ${data.name}，可在左侧点选修改或切到预览模式`;
    status.textContent = `📂 已导入本地 HTML（0 Token）：${data.name}`;
    setMode('pick');
    await loadState();
  } else {
    status.textContent = '导入失败：' + (data.error || '未知错误');
  }
};

document.getElementById('autoInteractBtn').onclick = async () => {
  const btn = document.getElementById('autoInteractBtn');
  const status = document.getElementById('statusBar');
  btn.disabled = true;
  status.textContent = '';
  startProgress('正在分析 DOM 控件并推理交互规格...');
  try {
    const res = await fetch('/api/auto-interactive', { method: 'POST' });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '自动动态化失败');
    finishProgress(true, `全自动交互完成：${data.passed}/${data.total} 通过`);
    status.textContent = `✅ 自动交互完成：${data.passed}/${data.total} 通过（JS 报错 ${data.js_errors}），已切至预览模式！`;
    setMode('play');
    await loadState();
  } catch (err) {
    finishProgress(false, '自动动态化失败');
    status.textContent = '失败：' + err.message;
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('applyBtn').onclick = async () => {
  if (!picked) return;
  const intent = document.getElementById('intentInput').value.trim();
  if (!intent) return;
  const action = document.getElementById('actionType').value;
  const value = document.getElementById('fillValue').value.trim();
  const btn = document.getElementById('applyBtn');
  const status = document.getElementById('statusBar');
  btn.disabled = true;
  status.textContent = '';
  startProgress(`正在为 [${picked.uid}] 生成增量 JS...`);
  try {
    const res = await fetch('/api/add-interaction', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        uid: picked.uid, tag: picked.tag, text: picked.text,
        outer_html: picked.outerHtml, action, value, intent,
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || '生成失败');
    finishProgress(true, data.passed ? '交互已通过 Playwright 验收！' : 'JS 已注入（请人工预览）');
    status.textContent = data.passed
      ? `✅ 已通过 Playwright 验收（0 JS 报错），已自动切到「👁 预览模式」，现在可直接体验交互！`
      : `⚠️ 已注入 JS，但测试未检测到明显 DOM 变化（JS 报错 ${data.js_errors}）`;
    document.getElementById('intentInput').value = '';
    setMode('play');
    await loadState();
  } catch (err) {
    finishProgress(false, '交互生成失败');
    status.textContent = '失败：' + err.message;
  } finally {
    btn.disabled = false;
  }
};

document.getElementById('undoBtn').onclick = async () => {
  await fetch('/api/undo', { method: 'POST' });
  await loadState();
};

document.getElementById('downloadBtn').onclick = () => {
  if (!currentCleanHtml) return;
  const blob = new Blob([currentCleanHtml], { type: 'text/html;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'interactive_page.html';
  a.click();
  URL.revokeObjectURL(url);
};

loadState();
</script>
</body>
</html>
"""


class PickerState:
    def __init__(self, html_path: Path, output_path: Path, client: LLMClient):
        self.html_path = html_path
        self.output_path = output_path
        self.client = client
        if html_path and html_path.is_file():
            raw = html_path.read_text(encoding="utf-8")
            compact = compact_placeholder(raw)
            if "data-uid=" not in compact:
                compact = inject_anchors(compact)
            self.html = inline_placeholder(compact)
        else:
            self.html = "<!doctype html><html><body style='font-family:sans-serif;padding:48px;color:#475569'><h2>请在右侧上传静态设计图生成 HTML，或直接导入本地 HTML 文件</h2></body></html>"
        self.history = []
        self.interactions = []
        self.progress = {"active": False, "stage": "", "percent": 0}

    def _set_progress(self, percent: int, stage: str, active: bool = True):
        self.progress = {"active": active, "stage": stage, "percent": percent}

    def current_js(self) -> str:
        soup = BeautifulSoup(self.html, "html.parser")
        tag = soup.find("script", id="ui-fixer-interactive")
        return (tag.string or "").strip() if tag else ""

    def preview_html(self) -> str:
        if "</body>" in self.html.lower():
            return re.sub(r"</body>", lambda _: PICKER_BRIDGE_SCRIPT + "\n</body>", self.html, count=1, flags=re.I)
        return self.html + PICKER_BRIDGE_SCRIPT

    def generate_static(self, payload: dict):
        self._set_progress(15, "正在读取上传的设计图...")
        if not payload.get("image_data_url"):
            raise ValueError("请先上传 PNG 或 JPEG 设计图")
        m = re.match(r"^data:image/(png|jpeg|jpg);base64,(.+)$", payload["image_data_url"], re.S)
        if not m:
            raise ValueError("仅支持 PNG 或 JPEG 图片")
        ext = "png" if m.group(1) == "png" else "jpg"
        stem = re.sub(r"[^\w-]+", "_", Path(payload.get("filename") or f"img_{int(time.time())}").stem).strip("_") or "upload"
        up_dir = INPUTS_DIR / "uploads"
        up_dir.mkdir(parents=True, exist_ok=True)
        source = up_dir / f"{stem}.{ext}"
        source.write_bytes(base64.b64decode(m.group(2)))

        self._set_progress(35, f"等待 {self.client.model} 生成高保真 HTML/CSS...")
        ans = self.client.direct(source)
        self._set_progress(85, "提取 HTML 并注入 data-uid 语义锚点...")
        html = extract_html(ans.text, allow_fragment=True, finish_reason=ans.finish_reason)
        self.history.append(self.html)
        self.html = inline_placeholder(inject_anchors(compact_placeholder(html)))
        self.interactions = []
        out_dir = OUTPUTS_DIR / source.stem
        out_dir.mkdir(parents=True, exist_ok=True)
        self.output_path = out_dir / "interactive_picked.html"
        self.output_path.write_text(self.html, encoding="utf-8")
        self._set_progress(100, "静态锚点 HTML 已就绪", active=False)
        return {"ok": True, "tokens": ans.total_tokens or 0, "path": str(self.output_path)}

    def import_html(self, payload: dict):
        raw = payload.get("html") or ""
        if not raw.strip():
            raise ValueError("导入的 HTML 文件内容为空")
        filename = Path(payload.get("filename") or "imported.html").name
        stem = re.sub(r"[^\w-]+", "_", Path(filename).stem).strip("_") or "imported"
        compact = compact_placeholder(raw)
        if "data-uid=" not in compact:
            compact = inject_anchors(compact)
        self.history.append(self.html)
        self.html = inline_placeholder(compact)
        self.interactions = []
        out_dir = OUTPUTS_DIR / stem
        out_dir.mkdir(parents=True, exist_ok=True)
        self.output_path = out_dir / "interactive_picked.html"
        self.output_path.write_text(self.html, encoding="utf-8")
        return {"ok": True, "name": filename, "path": str(self.output_path)}

    def auto_interactive(self):
        self._set_progress(20, "正在分析 DOM 控件、推理交互并执行 Playwright 验证...")
        out_dir = self.output_path.parent / "auto_interactive"
        report = make_interactive(self.client, self.html, out_dir, max_repair_rounds=1)
        self._set_progress(95, "正在载入已验证的动态网页...")
        self.history.append(self.html)
        self.html = Path(report["interactive_html"]).read_text(encoding="utf-8")
        self.output_path.write_text(self.html, encoding="utf-8")
        self.interactions = [
            {
                "uid": c["target"],
                "action": c["action"],
                "intent": c["name"],
                "passed": c["passed"],
                "js_errors": len(c["page_errors"]),
                "reason": (
                    c.get("error")
                    or ("; ".join(c["page_errors"][:1]) if c.get("page_errors") else "")
                    or ("触发后未检测到 DOM 状态变化" if not c["passed"] else "")
                ),
                "tokens": 0,
            }
            for c in report["interactive_result"]["cases"]
        ]
        res = report["interactive_result"]
        self._set_progress(100, "全自动交互赋能完成", active=False)
        return {"ok": True, "passed": res["passed"], "total": res["total"], "js_errors": res["js_errors"]}

    def add_interaction(self, payload: dict):
        uid = payload["uid"]
        action = payload.get("action", "click")
        value = payload.get("value", "")
        intent = payload["intent"]
        existing_js = self.current_js()

        self._set_progress(25, f"等待 {self.client.model} 为 [{uid}] 生成增量 JS...")
        prompt = (
            "用户点选的目标元素与交互需求如下：\n"
            + json.dumps({
                "target_selector": f'[data-uid="{uid}"]',
                "tag": payload.get("tag"),
                "text": payload.get("text"),
                "outer_html": payload.get("outer_html"),
                "action": action,
                "intent": intent,
                "existing_js": existing_js,
                "html": compact_placeholder(self.html),
            }, ensure_ascii=False, separators=(",", ":"))
        )
        total_tokens = 0
        ans = self.client.complete(TARGETED_JS_SYSTEM, prompt, [])
        total_tokens += ans.total_tokens or 0
        js_code = _extract_js(ans.text)
        candidate_html = inject_script(self.html, js_code)

        self._set_progress(68, f"正在用 Playwright 真实触发 [{uid}] 验证...")
        spec = [{
            "id": f"pick_{uid}",
            "name": intent[:40],
            "action": action,
            "target": f'[data-uid="{uid}"]',
            "value": value or "Helios",
            "expected": intent,
        }]
        test_res = run_interaction_tests(candidate_html, spec)
        # Auto-repair once if the first attempt fails or throws JS error
        if test_res["passed"] == 0 or test_res["js_errors"] > 0:
            self._set_progress(82, "首次验证未通过，正在自动修复 JS 并重测...")
            fix_prompt = (
                "刚才注入的 JS 在 Playwright 自动验证中未通过，请修复并输出完整合并后的纯 JavaScript：\n"
                + json.dumps({
                    "target_selector": f'[data-uid="{uid}"]',
                    "action": action,
                    "intent": intent,
                    "test_failure": test_res["cases"][0],
                    "previous_js": js_code,
                }, ensure_ascii=False, separators=(",", ":"))
            )
            fix_ans = self.client.complete(TARGETED_JS_SYSTEM, fix_prompt, [])
            total_tokens += fix_ans.total_tokens or 0
            js_code = _extract_js(fix_ans.text)
            candidate_html = inject_script(self.html, js_code)
            test_res = run_interaction_tests(candidate_html, spec)

        passed = test_res["passed"] == 1 and test_res["js_errors"] == 0
        self.history.append(self.html)
        self.html = candidate_html
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path.write_text(self.html, encoding="utf-8")
        record = {
            "uid": uid,
            "action": action,
            "intent": intent,
            "passed": passed,
            "js_errors": test_res["js_errors"],
            "tokens": total_tokens,
        }
        self.interactions.append(record)
        self._set_progress(100, "交互注入与验证完成", active=False)
        return record

    def apply_style_patch(self, payload: dict):
        patches = payload.get("patches") or []
        if not patches:
            raise ValueError("缺少样式补丁")
        updated, stats = apply_patches(compact_placeholder(self.html), patches)
        self.history.append(self.html)
        self.html = inline_placeholder(updated)
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.output_path.write_text(self.html, encoding="utf-8")
        record = {
            "uid": payload.get("uid", "-"),
            "action": "style",
            "intent": payload.get("label", "外观/文案微调"),
            "passed": stats["applied"] > 0,
            "js_errors": 0,
            "tokens": 0,
        }
        self.interactions.append(record)
        return {"ok": True, "stats": stats, "record": record}


def make_handler(state: PickerState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            logging.info("%s - %s", self.address_string(), fmt % args)

        def _send_json(self, data, status=HTTPStatus.OK):
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                body = UI_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/progress":
                return self._send_json(state.progress)
            if path == "/api/state":
                return self._send_json({
                    "model": state.client.model,
                    "can_undo": bool(state.history),
                    "preview_html": state.preview_html(),
                    "clean_html": state.html,
                    "interactions": state.interactions,
                })
            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self):
            path = urlparse(self.path).path
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            try:
                if path == "/api/generate-static":
                    return self._send_json(state.generate_static(body))
                if path == "/api/import-html":
                    return self._send_json(state.import_html(body))
                if path == "/api/auto-interactive":
                    return self._send_json(state.auto_interactive())
                if path == "/api/add-interaction":
                    return self._send_json(state.add_interaction(body))
                if path == "/api/style-patch":
                    return self._send_json(state.apply_style_patch(body))
                if path == "/api/undo":
                    if state.history:
                        state.html = state.history.pop()
                        if state.interactions:
                            state.interactions.pop()
                        state.output_path.write_text(state.html, encoding="utf-8")
                    return self._send_json({"ok": True})
            except Exception as err:
                logging.exception("Picker API 失败")
                return self._send_json({"error": str(err)}, HTTPStatus.INTERNAL_SERVER_ERROR)
            self.send_error(HTTPStatus.NOT_FOUND)

    return Handler


def main():
    parser = argparse.ArgumentParser(description="静态图生成 HTML → 点选元素赋予交互 → AI 注入 JS 并自动验收")
    parser.add_argument("--html", type=Path, help="可选：直接载入已有的静态 HTML 文件")
    parser.add_argument("--out", type=Path, help="输出路径（默认自动保存到 outputs/）")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    html_path = args.html.resolve() if args.html else None
    out_path = (
        args.out.resolve() if args.out
        else (html_path.with_name("interactive_picked.html") if html_path else OUTPUTS_DIR / "interactive_picked.html")
    )
    client = LLMClient(ROOT / ".env")
    state = PickerState(html_path, out_path, client)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    logging.info("Design2Interactive 已启动：http://127.0.0.1:%d", args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
