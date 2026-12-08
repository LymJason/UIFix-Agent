"""CLI entry point for UI-Fixer."""

import argparse
from hashlib import sha256
import logging
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
DEFAULT_INPUT = ROOT / "inputs/demo.png"
DEFAULT_SAMPLE_SHA256 = "a40d1031d3ef71de7104b58aa95110af1d3add4467607d4f232ee3c5f1a4ee71"
DEFAULT_ROUNDS = 3
STOP_LABELS = {
    "critic_stop": "VLM 判断可以停止修复",
    "target_reached": "已达到目标 SSIM",
    "no_meaningful_gain": "连续两轮未显著改善",
    "max_rounds": "已达到轮数上限",
    "fixed_rounds": "已完成指定轮数",
}


def positive_int(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("轮数必须大于或等于 1")
    return number


def add_round_options(parser):
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--rounds", type=positive_int,
                         help=f"固定生成轮数，默认 {DEFAULT_ROUNDS}")
    options.add_argument("--max-rounds", type=positive_int,
                         help="启用自适应轮数并指定上限")


def main():
    parser = argparse.ArgumentParser(description="UI-Fixer 网页设计截图还原智能体")
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT,
                        help="目标 PNG/JPEG，默认使用 inputs/demo.png")
    add_round_options(parser)
    parser.add_argument("--keep-intermediate", action="store_true",
                        help="保留每轮产物，供配对消融或调试使用")
    parser.add_argument("--task", help="输出任务名，默认使用图片文件名")
    parser.add_argument("--interactive", action="store_true",
                        help="静态还原后自动推理交互语义、注入 JS 并执行 Playwright 交互测试自修复")
    parser.add_argument("--generate-only", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    adaptive = args.max_rounds is not None
    limit = args.max_rounds if adaptive else (args.rounds or DEFAULT_ROUNDS)
    source = args.input.resolve()
    if not source.is_file():
        parser.error(f"目标图片不存在: {source}")
    if (limit > 1 and source == DEFAULT_INPUT.resolve() and args.task is None
            and not args.keep_intermediate and not args.generate_only
            and not args.interactive
            and sha256(source.read_bytes()).hexdigest() == DEFAULT_SAMPLE_SHA256):
        return subprocess.run(
            [sys.executable, "-B", "-m", "experiments.design2code_official_eval",
             "--max-rounds" if adaptive else "--rounds", str(limit)], cwd=ROOT, check=False,
        ).returncode
    mode = "baseline" if limit == 1 else "full"
    task = args.task or re.sub(r"[^\w-]+", "_", source.stem).strip("_") or "task"
    if not re.fullmatch(r"[\w-]{1,80}", task):
        parser.error("任务名须为 1–80 个字母、数字、下划线或连字符")

    try:
        from src.agent import run
        from src.llm_client import LLMClient
        from openai import APIError
        from playwright.sync_api import Error as PlaywrightError
    except ModuleNotFoundError as error:
        parser.exit(1, f"缺少依赖 {error.name}。请先在 .venv 中安装 requirements.txt。\n")

    try:
        client = LLMClient(ROOT / ".env")
    except ValueError as error:
        parser.exit(1, f"{error}\n")

    destination = ROOT / "outputs" / task / mode
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    log_path = destination / "run.log"
    log_file = logging.FileHandler(log_path, encoding="utf-8")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[log_file, logging.StreamHandler()],
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.info("%s %d 轮，模型 %s，输出目录 %s",
                 "自适应上限" if adaptive else "固定轮数", limit, client.model, destination)
    try:
        metrics = run(client, source, destination, mode, limit, adaptive=adaptive,
                      keep_intermediate=args.keep_intermediate, keep_baseline=limit > 1)
    except APIError as error:
        status = getattr(error, "status_code", None)
        detail = f"HTTP {status}" if status else type(error).__name__
        message = getattr(error, "message", "") or str(error)
        first_line = message.splitlines()[0] if message else ""
        logging.error("模型请求失败（%s）：%s", detail, first_line)
        return 1
    except PlaywrightError as error:
        logging.error("浏览器运行失败：%s", error)
        return 1
    except (OSError, ValueError, RuntimeError) as error:
        logging.error("任务失败：%s", error)
        return 1
    logging.info("实际生成 %d 轮，%s，总 Token %s", len(metrics["rounds"]),
                 STOP_LABELS[metrics["stop_reason"]], metrics["total_tokens"])
    if not args.keep_intermediate:
        logging.getLogger().removeHandler(log_file)
        log_file.close()
        log_path.unlink()
    reference_html = source.with_suffix(".html")
    if limit > 1 and not args.generate_only and reference_html.is_file():
        subprocess.run(
            [sys.executable, "-B", "-m", "experiments.design2code_official_eval",
             "--full-run-dir", str(destination), "--reference", str(reference_html)],
            cwd=ROOT, check=False,
        )
    if args.interactive:
        from src.interactivity import make_interactive
        final_round = destination / metrics["rounds"][-1]["artifact_dir"]
        base_page = destination / "baseline/page.html"
        static_html = (final_round / "page.html").read_text(encoding="utf-8")
        base_html = base_page.read_text(encoding="utf-8") if base_page.is_file() else static_html
        vp = metrics.get("viewport") or {"width": 1280, "height": 860}
        report = make_interactive(
            client, static_html, destination / "interactive",
            baseline_html=base_html, viewport=(vp["width"], vp["height"]),
        )
        b = report["baseline_interaction"]
        f = report["interactive_result"]
        logging.info("动态交互通过率：静态基线 %d/%d (%.1f%%) -> 动态版 %d/%d (%.1f%%)，JS 报错 %d，产物 %s",
                     b["passed"], b["total"], b["pass_rate"] * 100,
                     f["passed"], f["total"], f["pass_rate"] * 100,
                     f["js_errors"], report["interactive_html"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
