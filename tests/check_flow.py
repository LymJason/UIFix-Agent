"""Exercise session orchestration using isolated fakes for unavailable dependencies."""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
for name in ("PIL", "cv2", "numpy", "playwright", "playwright.sync_api"):
    sys.modules[name] = ModuleType(name)
sys.modules["PIL"].Image = sys.modules["PIL"].ImageOps = None
sys.modules["playwright.sync_api"].sync_playwright = None

from src import agent, diff_analyzer

baseline_html = "<!doctype html><html><body>Hello</body></html>"
repaired_html = "<!doctype html><html><body><b>Hello</b></body></html>"
selected_dom = {"box": {"x": 10, "y": 10, "width": 20, "height": 20}, "selector": "#hello"}
offscreen_control = {"box": {"x": 10, "y": 270, "width": 90, "height": 20},
                     "selector": "#privacy", "text": "Privacy policy", "control": True,
                     "visibility": "outside_viewport"}
other_dom = {"box": {"x": 100, "y": 100, "width": 20, "height": 20}, "selector": "#aside"}
assert diff_analyzer.match_dom((10, 10, 20, 20), [other_dom, selected_dom]) == [selected_dom]
assert agent.extract_html("```html\n" + baseline_html + "\n```") == baseline_html + "\n"
structured_feedback = [{"selector": ".footer", "fix": "Adjust link spacing."}]
assert agent.critique_decision(json.dumps({
    "decision": "continue", "reason": "Needs repair", "feedback": structured_feedback,
}))["feedback"] == structured_feedback
assert agent.critique_decision('{"decision":"stop","reason":"Ready","feedback":[]}')["decision"] == "stop"


class Client:
    model = "test-fixture"

    def __init__(self, missing_usage=False, decisions=()):
        self.calls = []
        self.missing_usage = missing_usage
        self.decisions = iter(decisions)

    def direct(self, source):
        self.calls.append(("Design2Code Direct", [source.name]))
        return self.response(baseline_html)

    def complete(self, system, prompt, images):
        self.calls.append((prompt, [path.name for _, path in images]))
        if system == agent.CRITIC_SYSTEM:
            text = "Adjust heading weight."
            if agent.CRITIC_DECISION in prompt:
                decision = next(self.decisions)
                text = json.dumps({"decision": decision, "reason": "Fixture decision",
                                   "feedback": text if decision == "continue" else ""})
        else:
            text = repaired_html
        return self.response(text)

    def response(self, text):
        return SimpleNamespace(
            text=text,
            usage=lambda: {"prompt_tokens": 5, "completion_tokens": 2,
                           "total_tokens": None if self.missing_usage else 7},
        )


class Browser:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def render(self, html, screenshot, size, *, collect_dom):
        assert size == (400, 250)
        screenshot.write_text(html.read_text())
        return [selected_dom, offscreen_control] if collect_dom else []


with TemporaryDirectory(dir=Path(__file__).parent) as workspace:
    root = Path(workspace)
    (root / "demo.png").write_bytes(b"fixture image")
    with patch.multiple(
        agent,
        Renderer=Browser,
        prepare_target=lambda *_: (400, 250),
        read_rgb=lambda path: path.name if path.name == "target.png" else path.read_text(),
        diff_map=lambda target, render: None,
        locate_regions=lambda _, dom, **kwargs: [{"id": 1, "dom": dom}],
        draw_regions=lambda _, regions, path, **kwargs: path.touch(),
        draw_crop_compare=lambda target, render, regions, path, **kwargs: (path.touch(), True)[1],
    ):
        for mode, expected_rounds, tokens in [
            ("baseline", 1, 7), ("visual_only", 2, 21),
            ("full", 2, 21),
        ]:
            destination = root / mode
            destination.mkdir()
            client = Client()
            metrics = agent.run(client, root / "demo.png", destination, mode, 2,
                                keep_intermediate=True)
            assert metrics["status"] == "completed"
            assert len(metrics["rounds"]) == expected_rounds
            assert metrics["total_tokens"] == tokens
            assert len(client.calls) == (1 if mode == "baseline" else 3)
            assert client.calls[0] == ("Design2Code Direct", ["demo.png"])
            assert metrics["initial_prompt"] == agent.DIRECT_PROMPT_ID
            assert "Hello" in (destination / "round_01/page.html").read_text()
            assert json.loads((destination / "metrics.json").read_text()) == metrics
            first_round = destination / "round_01"
            assert (first_round / "diff.png").exists() == (mode == "full")
            assert (first_round / "critique.md").exists() == (mode != "baseline")
            if mode != "baseline":
                prompt, images = client.calls[1]
                expected = ["target.png", "render.png"]
                if mode == "full":
                    expected.extend(["diff.png", "crop_compare.png"])
                assert images == expected
                assert ("#hello" in prompt) == (mode == "full")
                if mode == "full":
                    payload = json.loads(prompt.removeprefix(agent.FULL_CRITIC))
                    assert "#privacy" not in payload["regions"][0]["selectors"]
                    assert offscreen_control in payload["dom"]
                    assert "Hello" in payload["html"]
                    assert client.calls[2][1] == expected
                    assert '"abnormal_dom":' in client.calls[2][0]
                    assert '"dom":' not in client.calls[2][0]
                assert "Adjust heading weight." in client.calls[2][0]
        destination = root / "final_only"
        destination.mkdir()
        metrics = agent.run(Client(), root / "demo.png", destination, "full", 2, keep_baseline=True)
        assert metrics["rounds"][0]["artifact_dir"] is None
        assert not (destination / "round_01").exists()
        assert "Hello" in (destination / "baseline/page.html").read_text()
        assert (destination / "baseline/render.png").exists()
        assert (destination / "round_02/page.html").exists()
        assert (destination / "round_02/diff.png").exists()
        for label, reason, count, limit, decisions in (
            ("stop_first", "critic_stop", 1, 5, ["stop"]),
            ("stop_later", "critic_stop", 3, 5, ["continue", "continue", "stop"]),
            ("budget", "max_rounds", 3, 3, ["continue", "continue"]),
        ):
            destination = root / label
            destination.mkdir()
            client = Client(decisions=decisions)
            metrics = agent.run(client, root / "demo.png", destination, "full", limit,
                                adaptive=True, keep_baseline=True)
            assert metrics["round_policy"] == agent.ADAPTIVE_POLICY
            assert metrics["stop_reason"] == reason
            assert len(metrics["rounds"]) == count
            assert len(client.calls) == count + len(decisions)
            assert (metrics["rounds"][-1]["tokens"]["critic"] is None) == (reason == "max_rounds")
            if count > 1:
                third_round_coder = client.calls[4]
                assert third_round_coder[1] == ["target.png", "render.png", "diff.png", "crop_compare.png"]
                assert '"history":[{"round":1' in third_round_coder[0]
                assert baseline_html not in third_round_coder[0]
            assert (destination / "baseline/page.html").is_file() == (count > 1)
        destination = root / "unknown_usage"
        destination.mkdir()
        metrics = agent.run(Client(missing_usage=True), root / "demo.png",
                            destination, "baseline", 1)
        assert metrics["total_tokens"] is None
        destination = root / "invalid_response"
        destination.mkdir()
        bad_client = Client()
        bad_client.direct = lambda *args: SimpleNamespace(
            text="incomplete", usage=lambda: {"total_tokens": 3},
        )
        try:
            agent.run(bad_client, root / "demo.png", destination, "full", 2)
        except ValueError:
            result = json.loads((destination / "metrics.json").read_text())
            assert result["status"] == "failed"
            assert result["total_tokens"] == 3
        else:
            raise AssertionError("Invalid response should fail")

print("PASS: three modes, critic inputs and feedback, DOM matching, token metrics, partial failure")
