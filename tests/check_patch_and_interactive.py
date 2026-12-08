"""Verify anchored JSON UI-Patch engine and Static-to-Interactive Playwright loop."""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.interactivity import make_interactive
from src.llm_client import Completion
from src.patch_engine import apply_patches, extract_patches, inject_anchors

SAMPLE_HTML = """<!doctype html>
<html><head><style>
body { font-family: sans-serif; margin: 20px; }
.nav a { padding: 6px 12px; color: #333; text-decoration: none; }
.nav a.active { background: #4f46e5; color: #fff; }
.bar-group { display: flex; }
.bar { width: 20px; height: 50%; background: #4f46e5; }
</style></head>
<body>
  <nav class="nav">
    <a href="#" class="active">Dashboard</a>
    <a href="#">Orders</a>
  </nav>
  <input id="q" type="text" placeholder="Search orders..." />
  <button id="exportBtn">Export</button>
  <table><tbody>
    <tr><td>Northwind</td></tr>
    <tr><td>Helios</td></tr>
  </tbody></table>
  <div class="bar-group"><div class="bar"></div></div>
</body></html>"""

# 1. Test anchor injection & atomic JSON patches
anchored = inject_anchors(SAMPLE_HTML)
assert 'data-uid="u1"' in anchored
patches = extract_patches("""```json
[
  {"op": "style_rule", "selector": ".bar-group", "set": {"height": "160px"}},
  {"op": "css", "uid": "u1", "set": {"gap": "8px"}},
  {"op": "set_attr", "selector": "#q", "attr": "placeholder", "value": "Filter..."}
]
```""")
assert patches is not None and len(patches) == 3
patched, stats = apply_patches(anchored, patches)
assert stats["applied"] == 3 and not stats["failed"], stats
assert 'id="ui-fixer-patches"' in patched
assert "height: 160px;" in patched
assert 'placeholder="Filter..."' in patched
assert "Northwind" in patched and "Helios" in patched

# 2. Test Static-to-Interactive loop with real Playwright JS execution
SPECS = [
    {"id": "search_filter", "name": "搜索过滤表格", "action": "fill",
     "target": "#q", "value": "Helios", "expected": "只保留 Helios 行"},
    {"id": "export_toast", "name": "点击导出弹出提示", "action": "click",
     "target": "#exportBtn", "expected": "页面出现 Toast 提示"},
]

GOOD_JS = """```js
document.getElementById('q')?.addEventListener('input', (e) => {
  const kw = e.target.value.trim().toLowerCase();
  document.querySelectorAll('tbody tr').forEach(tr => {
    tr.style.display = !kw || tr.textContent.toLowerCase().includes(kw) ? '' : 'none';
  });
});
document.getElementById('exportBtn')?.addEventListener('click', () => {
  const toast = document.createElement('div');
  toast.setAttribute('data-ui-toast', 'true');
  toast.textContent = 'Report exported!';
  document.body.appendChild(toast);
});
```"""


class MockInteractiveClient:
    model = "mock-interactive"

    def complete(self, system, prompt, images):
        if "视觉验收专家" in system:
            return Completion(json.dumps({"visual_ok": True, "summary": "全部交互态视觉整洁", "issues": []}, ensure_ascii=False), 10, 10, 20)
        if "交互架构师" in system:
            return Completion(json.dumps(SPECS, ensure_ascii=False), 10, 10, 20)
        return Completion(GOOD_JS, 10, 10, 20)


with TemporaryDirectory(dir=Path(__file__).parent) as tmp:
    report = make_interactive(MockInteractiveClient(), SAMPLE_HTML, Path(tmp) / "inter", viewport=(800, 600))
    assert report["baseline_interaction"]["passed"] == 0, report
    assert report["interactive_result"]["passed"] == 2, report
    assert report["interactive_result"]["pass_rate"] == 1.0, report
    assert report["interactive_result"]["js_errors"] == 0, report
    assert report["initial_zero_regression"] is True, report
    assert report["visual_review"]["visual_ok"] is True, report
    assert report["state_grid"] and Path(report["state_grid"]).is_file()
    assert Path(report["interactive_html"]).is_file()

print("PASS: anchored JSON UI-Patch engine + Static-to-Interactive Playwright verification")
