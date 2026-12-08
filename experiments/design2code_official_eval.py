"""Score the UI-Fixer initial draft and final revision with Design2Code."""

import argparse
import json
import os
from pathlib import Path
from shutil import copyfile, copytree
import subprocess
import sys
from hashlib import sha256
from tempfile import TemporaryDirectory

from dotenv import dotenv_values

from main import DEFAULT_INPUT, DEFAULT_SAMPLE_SHA256, STOP_LABELS, add_round_options
from src.agent import ADAPTIVE_POLICY, DIRECT_PROMPT_ID, FEEDBACK_VERSION, INITIAL_PROMPT_ID, compact_placeholder
from src.renderer import PROJECT_ROOT, Renderer

METRICS = ("Block-Match", "Text", "Position", "Color", "CLIP")
ASSET = PROJECT_ROOT / "assets" / "rick.jpg"
DEFAULT_REFERENCE = PROJECT_ROOT / "inputs/design2code/10612.html"
DEFAULT_TASK = "design2code_official_10612"
DEFAULT_UPSTREAM = PROJECT_ROOT / "vendor/design2code"
FULL_ROUNDS = 3


def read_run(run_dir, mode, *, allow_single_adaptive=False):
    metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
    minimum_rounds = 1 if mode == "baseline" else 2
    if allow_single_adaptive and metrics.get("round_policy") == ADAPTIVE_POLICY:
        minimum_rounds = 1
    rounds = metrics.get("rounds", [])
    if metrics.get("initial_prompt") not in (DIRECT_PROMPT_ID, INITIAL_PROMPT_ID):
        raise ValueError(f"{run_dir.name} 的首轮提示词标识无效，请重新生成")
    if (metrics.get("status") != "completed" or metrics.get("mode") != mode
            or not metrics.get("input_sha256") or len(rounds) < minimum_rounds
            or (mode == "baseline" and len(rounds) != 1)):
        raise ValueError(f"{run_dir.name} 不是新版独立 {mode} 实验")
    selected_round = metrics.get("selected_round", rounds[-1]["round"])
    page = run_dir / f"round_{selected_round:02d}" / "page.html"
    if not page.is_file():
        raise ValueError(f"缺少最终 HTML：{page}")
    return metrics, page


def shared_baseline_page(run_dir):
    for relative in ("baseline/page.html", "round_01/page.html"):
        page = run_dir / relative
        if page.is_file():
            return page
    raise ValueError(f"{run_dir.name} 缺少首轮 HTML，请使用新版入口生成")


def find_completed_default_run(input_hash, model, rounds=FULL_ROUNDS, *, adaptive=False):
    policy = ADAPTIVE_POLICY if adaptive else {"type": "fixed"}
    task_dir = PROJECT_ROOT / "outputs" / DEFAULT_TASK
    candidates = [task_dir / "full", *sorted(task_dir.glob("full_*"), reverse=True)]
    for run_dir in candidates:
        if not run_dir.is_dir():
            continue
        try:
            metrics, _ = read_run(run_dir, "full", allow_single_adaptive=adaptive)
            shared_baseline_page(run_dir)
        except (OSError, ValueError, KeyError):
            continue
        if (metrics.get("planned_rounds") == rounds
                and metrics.get("feedback_version") == FEEDBACK_VERSION
                and metrics.get("round_policy", {"type": "fixed"}) == policy
                and (adaptive or len(metrics["rounds"]) == rounds)
                and metrics["model"] == model and metrics["input_sha256"] == input_hash):
            return run_dir
    return None


def ensure_default_run(input_hash, model, rounds, *, adaptive=False):
    run_dir = find_completed_default_run(input_hash, model, rounds, adaptive=adaptive)
    if run_dir is not None:
        print(f"复用同一次 UI-Fixer 运行的首轮和最终结果：{run_dir}", flush=True)
        return run_dir
    subprocess.run([
        sys.executable, "-B", str(PROJECT_ROOT / "main.py"),
        "--input", str(DEFAULT_INPUT), "--task", DEFAULT_TASK,
        "--max-rounds" if adaptive else "--rounds", str(rounds), "--generate-only",
    ], cwd=PROJECT_ROOT, check=True)
    run_dir = find_completed_default_run(input_hash, model, rounds, adaptive=adaptive)
    if run_dir is None:
        raise ValueError("没有找到新生成的 Full 和首轮 Baseline")
    return run_dir


def stage_upstream(upstream, workspace):
    package = upstream / "Design2Code"
    for name in ("metrics", "data_utils"):
        copytree(package / name, workspace / "Design2Code" / name,
                 ignore=lambda _, names: [n for n in names if not n.endswith(".py")])
    staged = workspace / "Design2Code"
    copyfile(package / "__init__.py", staged / "__init__.py")

    visual = staged / "metrics" / "visual_score.py"
    code = visual.read_text(encoding="utf-8")
    # The public snapshot has malformed indentation in its two empty-block branches.
    anchor = "    for k, predict_blocks in enumerate(predict_blocks_list):\n"
    start = code.index(anchor) + len(anchor)
    end = code.index("\n        if debug:", start)
    branch = code[start:end]
    if branch.startswith("         if len(predict_blocks) == 0:"):
        lines = branch.splitlines(keepends=True)
        lines[0] = lines[0][1:]
        lines[1:] = [line[4:] if line.startswith("            ") else line
                     for line in lines[1:]]
        code = code[:start] + "".join(lines) + code[end:]
    code = code.replace('clip.load("ViT-B/32", device=device)',
                        'clip.load("ViT-B/32", device=device, download_root=os.environ["D2C_CLIP_CACHE"])')
    # Upstream's repetition detector can mistake recurring CSS for repeated page content.
    # Keep its cleanup when the page text survives, otherwise score the original HTML.
    original_preprocess = "        pre_process(predict_html)\n"
    guarded_preprocess = """        page = Path(predict_html)
        original_html_text = page.read_text(encoding="utf-8")
        original_body = BeautifulSoup(original_html_text, "html.parser").body
        pre_process(predict_html)
        cleaned_body = BeautifulSoup(page.read_text(encoding="utf-8"), "html.parser").body
        if original_body and original_body.get_text(strip=True) and (
            not cleaned_body or original_body.get_text(strip=True) != cleaned_body.get_text(strip=True)
        ):
            print("[Warning] Repetition cleanup changed the page text; scoring original HTML:", page.name)
            page.write_text(original_html_text, encoding="utf-8")
"""
    if original_preprocess not in code:
        raise ValueError("上游预处理入口已变更，无法应用文字保留检查")
    code = code.replace(original_preprocess, guarded_preprocess, 1)
    block_guard = """    if not original_blocks or not any(predict_blocks_list):
        raise RuntimeError("Reference or both predictions have no detected text blocks; scores are invalid.")
"""
    code = code.replace("    # Consider context similarity for block matching\n",
                        block_guard + "\n    # Consider context similarity for block matching\n", 1)
    visual.write_text(code, encoding="utf-8")

    # Keep upstream rendering and metrics, but surface failures instead of scoring white fallback images.
    screenshot = staged / "metrics" / "screenshot_single.py"
    code = screenshot.read_text(encoding="utf-8")
    begin = code.index("    except Exception as e:")
    end = code.index('\nif __name__ == "__main__":', begin)
    code = code[:begin] + "    except Exception:\n        raise\n\n" + code[end:]
    screenshot.write_text(code, encoding="utf-8")
    for file in (visual, staged / "metrics" / "ocr_free_utils.py"):
        code = file.read_text(encoding="utf-8")
        code = code.replace("import os\n", "import os\nimport shlex\nimport subprocess\n", 1)
        lines = []
        for line in code.splitlines():
            needle = 'os.system(f"python3 '
            if needle in line:
                before, _, command = line.partition(needle)
                assert command.endswith('")')
                args = command[:-2]
                line = before + 'subprocess.run(["python3", *shlex.split(f"' + args + '")], check=True)'
            lines.append(line)
        code = "\n".join(lines) + "\n"
        compile(code, str(file), "exec")
        file.write_text(code, encoding="utf-8")
    return staged


def publish_latest(baseline_page, full_page, report, destination):
    destination.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".latest-", dir=destination) as folder:
        staging = Path(folder)
        for name, source in {
            "baseline.html": baseline_page,
            "full.html": full_page,
            "comparison.json": report,
        }.items():
            copyfile(source, staging / name)
        for name in ("baseline.html", "full.html", "comparison.json"):
            (staging / name).replace(destination / name)


def run_evaluation(baseline_dir, full_dir, reference, upstream, output):
    full_metrics, full_page = read_run(full_dir, "full")
    if baseline_dir is None:
        baseline_dir = full_dir
        baseline_page = shared_baseline_page(full_dir)
        baseline_metrics = full_metrics
        initial = full_metrics["rounds"][0]
        baseline_tokens = initial["tokens"]["coder"]["total_tokens"]
        protocol = "shared_first_round"
    else:
        baseline_metrics, baseline_page = read_run(baseline_dir, "baseline")
        for key in ("model", "input_sha256", "viewport"):
            if baseline_metrics.get(key) != full_metrics.get(key):
                raise ValueError(f"Baseline 与 Full 的 {key} 不一致")
        initial = baseline_metrics["rounds"][0]
        baseline_tokens = baseline_metrics["total_tokens"]
        protocol = "external_direct"
    for path in (reference, ASSET):
        if not path.is_file():
            raise ValueError(f"缺少文件 {path}")

    with TemporaryDirectory(prefix="design2code-eval-") as folder:
        work = Path(folder).resolve()
        staged = stage_upstream(upstream, work)
        # Fail before CLIP setup if the current process cannot start Chromium.
        with Renderer():
            pass
        paths = {}
        for name, source in (("baseline", baseline_page), ("full", full_page), ("reference", reference)):
            directory = work / name
            directory.mkdir()
            path = directory / reference.name
            if name == "reference":
                copyfile(source, path)
            else:
                html = source.read_text(encoding="utf-8")
                path.write_text(compact_placeholder(html), encoding="utf-8")
            copyfile(ASSET, directory / ASSET.name)
            paths[name] = str(path)
        raw = work / "scores.json"
        environment = os.environ.copy()
        environment["PATH"] = str(Path(sys.executable).parent) + os.pathsep + environment["PATH"]
        environment["PYTHONPATH"] = str(work)
        environment["MPLBACKEND"] = "Agg"
        environment.setdefault("MPLCONFIGDIR", str(PROJECT_ROOT / ".venv/matplotlib"))
        environment["D2C_CLIP_CACHE"] = str(PROJECT_ROOT / ".venv/clip")
        runner = """
import json
import sys
from Design2Code.metrics.visual_score import visual_eval_v3_multi

scores = visual_eval_v3_multi([[sys.argv[1], sys.argv[2]], sys.argv[3]])
assert len(scores) == 2
with open(sys.argv[4], "w") as output:
    json.dump([[float(value) for value in entry[2]] for entry in scores], output, allow_nan=False)
"""
        subprocess.run(
            [sys.executable, "-B", "-c", runner, paths["baseline"], paths["full"],
             paths["reference"], str(raw)], cwd=staged, env=environment, check=True,
        )
        baseline, full = json.loads(raw.read_text(encoding="utf-8"))

    report = {
        "sample": reference.stem,
        "model": full_metrics["model"],
        "protocol": protocol,
        "round_policy": full_metrics.get("round_policy", {"type": "fixed"}),
        "stop_reason": full_metrics.get("stop_reason"),
        "runs": {
            "baseline": {
                "directory": baseline_dir.name, "html": str(baseline_page.relative_to(baseline_dir)),
                "initial_prompt": baseline_metrics["initial_prompt"], "rounds": 1,
                "total_tokens": baseline_tokens,
            },
            "full": {
                "directory": full_dir.name, "html": str(full_page.relative_to(full_dir)),
                "initial_prompt": full_metrics["initial_prompt"], "rounds": len(full_metrics["rounds"]),
                "total_tokens": full_metrics["total_tokens"],
            },
        },
        "baseline": dict(zip(METRICS, baseline)),
        "full": dict(zip(METRICS, full)),
        "delta": dict(zip(METRICS, [last - first for first, last in zip(baseline, full)])),
    }
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if protocol == "shared_first_round":
        publish_latest(baseline_page, full_page, output, PROJECT_ROOT / "outputs")
    print_report(report, output)


def print_report(report, output):
    print("指标              baseline       full       差值")
    for key in METRICS:
        print(f"{key:<14} {report['baseline'][key]:>9.4f} {report['full'][key]:>10.4f} "
              f"{report['delta'][key]:>+10.4f}")
    b_avg = sum(report["baseline"].values()) / len(METRICS)
    f_avg = sum(report["full"].values()) / len(METRICS)
    print(f"{'Overall':<14} {b_avg:>9.4f} {f_avg:>10.4f} {f_avg - b_avg:>+10.4f}")
    print(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    add_round_options(parser)
    parser.add_argument("--run-dir", "--full-run-dir", dest="full_run_dir", type=Path,
                        help="指定已有的 UI-Fixer Full 实验目录")
    parser.add_argument("--baseline-run-dir", type=Path, help="外部对照时指定已有的论文 Direct 实验目录")
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE,
                        help="官方参考 HTML，默认为样本 10612")
    parser.add_argument("--upstream", type=Path, default=DEFAULT_UPSTREAM,
                        help="自定义 Design2Code 源码目录")
    args = parser.parse_args()
    try:
        reference = args.reference.resolve()
        upstream = args.upstream.resolve()
        for path in (reference, upstream / "Design2Code/metrics/visual_score.py"):
            if not path.is_file():
                raise ValueError(f"缺少文件 {path}")
        baseline_dir = args.baseline_run_dir.resolve() if args.baseline_run_dir else None
        if args.full_run_dir:
            full_dir = args.full_run_dir.resolve()
        elif baseline_dir:
            raise ValueError("比较外部论文 Direct 时，请同时指定 --full-run-dir")
        else:
            adaptive = args.max_rounds is not None
            limit = args.max_rounds if adaptive else (args.rounds or FULL_ROUNDS)
            if limit < 2:
                raise ValueError("首末轮比较至少需要 2 轮；单轮请运行 main.py --rounds 1")
            input_hash = sha256(DEFAULT_INPUT.read_bytes()).hexdigest()
            if reference == DEFAULT_REFERENCE and input_hash != DEFAULT_SAMPLE_SHA256:
                raise ValueError("inputs/demo.png 已更换，不能使用样本 10612 的参考网页评分")
            configured = dotenv_values(PROJECT_ROOT / ".env")
            model = (os.environ.get("MODEL_NAME", configured.get("MODEL_NAME")) or "").strip()
            if not model:
                raise ValueError("请先在 .env 中配置 MODEL_NAME")
            full_dir = ensure_default_run(input_hash, model, limit, adaptive=adaptive)
        if baseline_dir is None:
            metrics, page = read_run(full_dir, "full", allow_single_adaptive=True)
            if len(metrics["rounds"]) == 1:
                reason = STOP_LABELS.get(metrics.get("stop_reason"), "达到停止条件")
                print(f"仅生成首轮，{reason}，没有修订版可比较：{page}")
                return
        filename = ("design2code_direct_comparison.json" if baseline_dir
                    else "design2code_shared_baseline_metrics.json")
        run_evaluation(baseline_dir, full_dir, reference, upstream, full_dir / filename)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"评估未完成：{error}\n")
    except Exception as error:
        parser.exit(1, f"评估未完成：{str(error).splitlines()[0]}\n")


if __name__ == "__main__":
    main()
