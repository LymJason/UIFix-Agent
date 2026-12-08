"""Capture a fixed viewport and optionally inspect visible DOM elements."""

import os
from pathlib import Path

from playwright.sync_api import sync_playwright

PROJECT_ROOT = Path(__file__).resolve().parents[1]

DOM_SCRIPT = r"""
() => {
  const properties = [
    'display', 'position', 'boxSizing', 'margin', 'padding', 'gap',
    'fontFamily', 'fontSize', 'fontWeight', 'lineHeight', 'textAlign',
    'color', 'backgroundColor', 'border', 'borderRadius',
    'alignItems', 'justifyContent', 'gridTemplateColumns', 'flexDirection'
  ];
  const defaults = {
    position: 'static',
    boxSizing: 'content-box',
    margin: '0px',
    padding: '0px',
    gap: 'normal',
    fontWeight: '400',
    textAlign: 'start',
    backgroundColor: 'rgba(0, 0, 0, 0)',
    borderRadius: '0px',
    alignItems: 'normal',
    justifyContent: 'normal',
    gridTemplateColumns: 'none',
    flexDirection: 'row'
  };
  function selectorFor(element) {
    const parts = [];
    for (let node = element; node; node = node.parentElement) {
      const id = node.id && '#' + CSS.escape(node.id);
      if (id && document.querySelectorAll(id).length === 1) {
        parts.unshift(id);
        break;
      }
      let index = 1;
      for (let sibling = node.previousElementSibling; sibling;
           sibling = sibling.previousElementSibling) {
        if (sibling.localName === node.localName) index++;
      }
      parts.unshift(CSS.escape(node.localName) + ':nth-of-type(' + index + ')');
    }
    return parts.join(' > ');
  }

  const elements = [];
  for (const element of document.body?.querySelectorAll('*') ?? []) {
    if (element.ownerSVGElement) continue;
    const rect = element.getBoundingClientRect();
    const control = element.matches('a[href], button, [role="tab"], [role="button"], input');
    const visible = element.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    const inViewport = rect.width >= 1 && rect.height >= 1 && rect.right > 0 &&
      rect.bottom > 0 && rect.left < innerWidth && rect.top < innerHeight;
    const style = getComputedStyle(element);
    const hasVisualBox = (
      (style.backgroundColor && style.backgroundColor !== 'rgba(0, 0, 0, 0)') ||
      (style.backgroundImage && style.backgroundImage !== 'none') ||
      (element.style && /%/.test(element.style.height || ''))
    );
    const isCollapsed = visible && (rect.width < 1 || rect.height < 1) && hasVisualBox;
    let visibility = isCollapsed
      ? 'collapsed_zero_size'
      : (!visible || rect.width < 1 || rect.height < 1)
      ? 'hidden'
      : inViewport ? 'in_viewport' : 'outside_viewport';
    if (visibility !== 'in_viewport' && !control && !isCollapsed) continue;
    let occludedBy = null;
    if (visibility === 'in_viewport') {
      const cx = Math.min(innerWidth - 1, Math.max(0, (Math.max(0, rect.left) + Math.min(innerWidth, rect.right)) / 2));
      const cy = Math.min(innerHeight - 1, Math.max(0, (Math.max(0, rect.top) + Math.min(innerHeight, rect.bottom)) / 2));
      const topEl = document.elementsFromPoint(cx, cy)[0];
      if (topEl && !element.contains(topEl) && !topEl.contains(element)) {
        visibility = 'occluded';
        occludedBy = selectorFor(topEl);
      }
    }
    const styles = {};
    for (const key of properties) {
      const val = style[key];
      if (!val || val === defaults[key]) continue;
      if (key === 'border' && val.startsWith('0px none')) continue;
      styles[key] = val;
    }
    const rawText = control
      ? element.getAttribute('aria-label') || element.getAttribute('placeholder') || element.textContent
      : Array.from(element.childNodes)
      .filter(node => node.nodeType === Node.TEXT_NODE)
      .map(node => node.textContent).join(' ');
    const label = rawText.trim().replace(/\s+/g, ' ');
    const entry = {
      tag: element.localName,
      selector: selectorFor(element),
      visibility,
      box: {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        width: Math.round(rect.width),
        height: Math.round(rect.height)
      },
      styles
    };
    const uid = element.getAttribute('data-uid');
    if (uid) entry.uid = uid;
    const cls = element.getAttribute('class');
    if (cls) entry.class = cls;
    if (label) entry.text = label.slice(0, 100);
    if (control) entry.control = true;
    if (occludedBy) entry.occluded_by = occludedBy;
    elements.push(entry);
  }
  const doc = document.documentElement;
  const scrollWidth = Math.max(doc.scrollWidth, document.body?.scrollWidth || 0);
  const scrollHeight = Math.max(doc.scrollHeight, document.body?.scrollHeight || 0);
  return {
    elements,
    overflow: {
      scroll_width: Math.round(scrollWidth),
      scroll_height: Math.round(scrollHeight),
      overflow_x: Math.max(0, Math.round(scrollWidth - innerWidth)),
      overflow_y: Math.max(0, Math.round(scrollHeight - innerHeight))
    }
  };
}
"""


class Renderer:
    def __init__(self):
        self.last_overflow = None

    def __enter__(self):
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PROJECT_ROOT / ".venv/ms-playwright"))
        self.playwright = sync_playwright().start()
        try:
            self.browser = self.playwright.chromium.launch(headless=True)
        except BaseException:
            self.playwright.stop()
            raise
        return self

    def __exit__(self, *_):
        try:
            self.browser.close()
        finally:
            self.playwright.stop()

    def render(self, html_path: Path, screenshot: Path, size, *, collect_dom: bool):
        width, height = size
        context = self.browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            java_script_enabled=False,
            service_workers="block",
            reduced_motion="reduce",
        )
        try:
            context.route("**/*", lambda route: route.abort())
            page = context.new_page()
            page.set_content(html_path.read_text(encoding="utf-8"),
                             wait_until="load", timeout=15_000)
            page.screenshot(path=str(screenshot), full_page=True, animations="disabled",
                            caret="hide", timeout=15_000)
            if not collect_dom:
                self.last_overflow = None
                return []
            data = page.evaluate(DOM_SCRIPT)
            self.last_overflow = data.get("overflow")
            return data.get("elements", [])
        finally:
            context.close()
