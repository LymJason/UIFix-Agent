import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.agent import run, CRITIC_SYSTEM
from src.llm_client import Completion, image_data_url
from src.renderer import Renderer

SIZE = (420, 250)
GOOD = ('<!doctype html><html><head><style>'
        'body {margin:0;background:white}'
        '#card {background:#193750;color:white;width:240px;height:96px;'
        'margin:70px auto;text-align:center;line-height:96px}'
        '</style></head><body><section id="card">UI-Fixer</section></body></html>')
BAD = GOOD.replace('#193750', '#e37b77').replace('70px auto', '30px auto')


class FixtureClient:
    model = "fixture"

    def __init__(self, mode):
        self.mode = mode
        self.calls = 0

    def direct(self, source):
        assert source.name == "demo.png"
        assert image_data_url(source).startswith("data:image/png;base64,")
        self.calls += 1
        return Completion(BAD, 7, 3, 10)

    def complete(self, system, prompt, images):
        self.calls += 1
        assert all(image_data_url(path).startswith("data:image/png;base64,")
                   for _, path in images)
        if system == CRITIC_SYSTEM:
            expected = (["target.png", "render.png", "diff.png", "crop_compare.png"]
                        if self.mode == "full" else ["target.png", "render.png"])
            assert [path.name for _, path in images] == expected
            assert ("#card" in prompt) == (self.mode == "full")
            message = "Move down by 40px and use background #193750."
        else:
            assert "Move down by 40px" in prompt
            message = GOOD
        return Completion(message, 7, 3, 10)


with TemporaryDirectory(dir=Path(__file__).parent) as directory:
    root = Path(directory)
    html = root / "target.html"
    html.write_text(GOOD, encoding="utf-8")
    target = root / "demo.png"
    with Renderer() as renderer:
        elements = renderer.render(html, target, SIZE, collect_dom=True)
    assert any(element["selector"] == "#card" for element in elements), elements
    for mode in ("baseline", "visual_only", "full"):
        destination = root / mode
        destination.mkdir()
        metrics = run(FixtureClient(mode), target, destination, mode, 2, keep_intermediate=True)
        assert metrics["status"] == "completed"
        if mode == "baseline":
            assert len(metrics["rounds"]) == 1 and metrics["total_tokens"] == 10
        else:
            assert len(metrics["rounds"]) == 2 and metrics["total_tokens"] == 30
        first = destination / "round_01"
        assert (first / "diff.png").exists() == (mode == "full")
        if mode == "full":
            regions = json.loads((first / "regions.json").read_text())
            assert 1 <= len(regions) <= 3
            assert any(node["selector"] == "#card" for region in regions for node in region["dom"])
        print(f"{mode}: rounds={len(metrics['rounds'])}, total tokens={metrics['total_tokens']}")
