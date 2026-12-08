"""Coordinate generation, measurement, critique, and directed repair."""

import json
import logging
import os
import re
import shutil
from hashlib import sha256
from pathlib import Path

from PIL import Image, ImageOps

from .diff_analyzer import diff_map, draw_crop_compare, draw_regions, locate_regions, read_rgb
from .llm_client import image_data_url
from .patch_engine import apply_patches, extract_patches, inject_anchors
from .prompts import (
    CODER_PATCH_SYSTEM,
    CODER_SYSTEM,
    CRITIC_DECISION,
    CRITIC_SYSTEM,
    FULL_CRITIC,
    VISUAL_CRITIC,
)
from .renderer import PROJECT_ROOT, Renderer

MODES = ("baseline", "visual_only", "full")
DIRECT_PROMPT_ID = "design2code_direct"
INITIAL_PROMPT_ID = "ui_fixer_initial_v1"
FEEDBACK_VERSION = "dual_scale_patch_v7"
ADAPTIVE_POLICY = {"type": "adaptive", "decision_by": "vlm_critic"}
PLACEHOLDER = PROJECT_ROOT / "assets/rick.jpg"
PLACEHOLDER_URL = re.compile(r"""(?P<prefix>["'(=])(?:\./)?rick\.jpg(?=["')\s>])""")


def inline_placeholder(html: str) -> str:
    if not PLACEHOLDER_URL.search(html):
        return html
    data = image_data_url(PLACEHOLDER)
    return PLACEHOLDER_URL.sub(lambda match: match["prefix"] + data, html)


def compact_placeholder(html: str) -> str:
    if "data:image/jpeg;base64," in html:
        return html.replace(image_data_url(PLACEHOLDER), "rick.jpg")
    return html


def write_json(path: Path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def extract_html(text: str, *, allow_fragment=False, finish_reason=None):
    match = re.search(r"(?:<!doctype\s+html\s*>\s*)?<html\b[^>]*>.*?</html\s*>",
                      text, re.IGNORECASE | re.DOTALL)
    if match is not None:
        html = match.group()
    elif finish_reason == "length":
        raise ValueError("模型触及输出上限，HTML 尚未生成完整")
    elif allow_fragment:
        fenced = re.fullmatch(r"```(?:html)?[^\S\n]*\n(.*?)\n?```", text.strip(),
                              re.IGNORECASE | re.DOTALL)
        markup = fenced.group(1).strip() if fenced else text.strip()
        markup = re.sub(r"^<!doctype\s+html\s*>\s*", "", markup, flags=re.IGNORECASE)
        starts_with_markup = re.match(
            r"^<(?:html|head|body|meta|link|title|style|main|section|article|header|footer|"
            r"div|span|nav|aside|form|table|ul|ol|p|h[1-6]|img|svg|button)\b",
            markup, re.IGNORECASE,
        )
        has_page_content = re.search(
            r"<(?:body|main|section|article|header|footer|div|span|nav|aside|form|table|"
            r"ul|ol|p|h[1-6]|img|svg|button)\b", markup, re.IGNORECASE,
        )
        if not starts_with_markup or not has_page_content:
            raise ValueError("Coder 返回的内容没有可渲染的页面 HTML")
        if re.match(r"^<html\b", markup, re.IGNORECASE):
            html = markup + "\n</html>"
        else:
            html = "<html>\n" + markup + "\n</html>"
    else:
        raise ValueError("Coder 返回的内容缺少完整的 <html> 文档")
    if not html.lower().startswith("<!doctype"):
        html = "<!doctype html>\n" + html
    return html + "\n"


def prepare_target(source, destination):
    with Image.open(source) as image:
        if image.format not in {"PNG", "JPEG"}:
            raise ValueError("目标设计图须为 PNG 或 JPEG")
        image = ImageOps.exif_transpose(image).convert("RGBA")
    if min(image.size) < 3:
        raise ValueError("目标设计图宽高至少为 3 像素")
    background = Image.new("RGBA", image.size, "white")
    Image.alpha_composite(background, image).convert("RGB").save(destination)
    return image.size


def update_token_metrics(metrics):
    for record in metrics["rounds"]:
        calls = [usage for usage in record["tokens"].values() if usage is not None]
        totals = [usage["total_tokens"] for usage in calls]
        record["total_tokens"] = sum(totals) if totals and None not in totals else None
    totals = [record["total_tokens"] for record in metrics["rounds"]]
    metrics["total_tokens"] = sum(totals) if totals and None not in totals else None


def critique_decision(text):
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text.strip(), re.DOTALL | re.IGNORECASE)
    try:
        decision = json.loads(fenced.group(1) if fenced else text)
    except ValueError:
        return {"decision": "continue", "reason": "模型返回了非 JSON 反馈", "feedback": text}
    if (not isinstance(decision, dict) or decision.get("decision") not in ("continue", "stop")
            or not isinstance(decision.get("feedback"), (str, list))
            or not isinstance(decision.get("reason"), str)):
        return {"decision": "continue", "reason": "模型返回的决策格式不完整", "feedback": text}
    return decision


def run(client, source: Path, destination: Path, mode: str, rounds: int, *,
        keep_intermediate: bool = False, keep_baseline: bool = False,
        adaptive: bool = False):
    if mode not in MODES or rounds < 1:
        raise ValueError("运行模式无效或轮数小于 1")
    effective_rounds = 1 if mode == "baseline" else rounds
    metrics = {
        "mode": mode, "model": client.model, "input": source.name,
        "input_sha256": sha256(source.read_bytes()).hexdigest(),
        "planned_rounds": effective_rounds,
        "round_policy": dict(ADAPTIVE_POLICY) if adaptive else {"type": "fixed"},
        "initial_prompt": DIRECT_PROMPT_ID,
        "feedback_version": FEEDBACK_VERSION,
        "status": "running", "rounds": [],
    }
    metrics_path = destination / "metrics.json"
    target_path = destination / "target.png"
    write_json(metrics_path, metrics)
    try:
        width, height = prepare_target(source, target_path)
        target = read_rgb(target_path)
        metrics["viewport"] = {"width": width, "height": height}
        html, feedback = "", ""
        history = []
        shared_context = None
        with Renderer() as renderer:
            for number in range(1, effective_rounds + 1):
                folder = destination / f"round_{number:02d}"
                folder.mkdir()
                html_path, screenshot = folder / "page.html", folder / "render.png"
                is_initial = number == 1
                if is_initial:
                    logging.info("第 %d/%d 轮 Design2Code Direct（基线）", number, effective_rounds)
                    answer = client.direct(source)
                else:
                    logging.info("第 %d/%d 轮 Coder %s", number, effective_rounds,
                                 "JSON Patch 定向修复" if mode == "full" else "修订")
                    prompt = f"按目标设计图还原网页。视口为 {width}×{height} CSS 像素。"
                    if shared_context is not None:
                        context_text, images = shared_context
                        prompt += f"\n\n{context_text}"
                    else:
                        images = [("目标设计稿", target_path)]
                        prompt += f"\n\n本轮修复建议：\n{feedback}\n\n当前完整 HTML：\n{html}"
                    coder_sys = CODER_PATCH_SYSTEM if mode == "full" else CODER_SYSTEM
                    answer = client.complete(coder_sys, prompt, images)
                record = {
                    "round": number,
                    "tokens": {"coder": answer.usage(), "critic": None},
                    "artifact_dir": folder.name,
                }
                metrics["rounds"].append(record)
                finish_reason = getattr(answer, "finish_reason", None)
                if finish_reason is not None:
                    record["finish_reason"] = finish_reason
                if not is_initial and mode == "full":
                    patches = extract_patches(answer.text)
                    if patches is not None:
                        html, patch_stats = apply_patches(html, patches)
                        write_json(folder / "patches.json", patches)
                        record["patch_stats"] = patch_stats
                        logging.info("第 %d 轮应用 %d/%d 条 JSON Patch",
                                     number, patch_stats["applied"], patch_stats["patch_count"])
                    else:
                        try:
                            html = inject_anchors(
                                extract_html(answer.text, allow_fragment=False,
                                             finish_reason=finish_reason)
                            )
                        except ValueError as error:
                            raw = folder / "coder_response.txt"
                            raw.write_text(answer.text, encoding="utf-8")
                            raise ValueError(
                                f"{error}（finish_reason={finish_reason or 'unknown'}，原始响应见 {raw}）"
                            ) from error
                else:
                    try:
                        html = extract_html(answer.text, allow_fragment=is_initial,
                                            finish_reason=finish_reason)
                    except ValueError as error:
                        raw = folder / "coder_response.txt"
                        raw.write_text(answer.text, encoding="utf-8")
                        raise ValueError(
                            f"{error}（finish_reason={finish_reason or 'unknown'}，原始响应见 {raw}）"
                        ) from error
                    if mode == "full":
                        html = inject_anchors(html)
                html_path.write_text(inline_placeholder(html), encoding="utf-8")
                elements = renderer.render(html_path, screenshot, (width, height),
                                           collect_dom=mode == "full")
                overflow = getattr(renderer, "last_overflow", None)
                rendered = read_rgb(screenshot)
                error_map = diff_map(target, rendered)
                stop_reason = None
                if number == effective_rounds:
                    stop_reason = "max_rounds" if adaptive else "fixed_rounds"
                critic_prompt = VISUAL_CRITIC
                critic_images = [("目标设计稿", target_path), ("当前原始渲染", screenshot)]
                region_summaries = []
                if mode == "full":
                    visible = [element for element in elements
                               if element.get("visibility", "in_viewport") in ("in_viewport", "occluded")]
                    regions = locate_regions(error_map, visible, top_k=8)
                    critic_image = folder / "diff.png"
                    draw_regions(rendered, regions, critic_image, target=target)
                    crop_image = folder / "crop_compare.png"
                    has_crop = draw_crop_compare(target, rendered, regions, crop_image, top_n=3)
                    write_json(folder / "regions.json", regions)
                    region_summaries = [
                        {**{key: value for key, value in region.items() if key != "dom"},
                         "uids": [node["uid"] for node in region["dom"] if node.get("uid")],
                         "selectors": [node["selector"] for node in region["dom"]]}
                        for region in regions
                    ]
                    payload = {
                        "viewport": metrics["viewport"], "round": number,
                        "remaining_revisions": effective_rounds - number, "html": html,
                        "dom": elements, "history": history,
                        "regions": region_summaries,
                    }
                    if overflow and overflow.get("overflow_x", 0) > 8:
                        payload["page_overflow"] = overflow
                    critic_prompt = FULL_CRITIC + json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    )
                    critic_images = [
                        *critic_images,
                        ("当前差异标注（含100px标尺与目标残影）", critic_image),
                    ]
                    if has_crop:
                        critic_images.append(("局部 1:1 高清放大对照（左目标 vs 右渲染）", crop_image))
                    logging.info("第 %d 轮定位 %d 个差异区域", number, len(regions))
                if stop_reason is None:
                    critique = client.complete(
                        CRITIC_SYSTEM,
                        critic_prompt + ("\n" + CRITIC_DECISION if adaptive else ""),
                        critic_images,
                    )
                    record["tokens"]["critic"] = critique.usage()
                    decision = critique_decision(critique.text) if adaptive else None
                    suggested = decision["feedback"] if decision else critique.text
                    feedback = (json.dumps(suggested, ensure_ascii=False, separators=(",", ":"))
                                if isinstance(suggested, list) and suggested else suggested or "")
                    if decision:
                        record["decision"] = decision
                        logging.info("Critic 决策 %s：%s", decision["decision"], decision["reason"])
                        if decision["decision"] == "stop":
                            stop_reason = "critic_stop"
                    if not feedback and stop_reason is None:
                        raise ValueError("Critic 返回了空反馈")
                    (folder / "critique.md").write_text(critique.text + "\n", encoding="utf-8")
                    if mode == "full" and stop_reason is None:
                        abnormal_dom = [
                            element for element in elements
                            if element.get("visibility", "in_viewport") != "in_viewport"
                        ]
                        coder_payload = {
                            "viewport": metrics["viewport"], "round": number,
                            "html": html,
                            "regions": region_summaries,
                            "abnormal_dom": abnormal_dom,
                            "history": history,
                        }
                        if overflow and overflow.get("overflow_x", 0) > 8:
                            coder_payload["page_overflow"] = overflow
                        context_text = (
                            "第一张图是目标，第二张图是当前未经标注的渲染，第三张图是差异标注"
                            "（含 25% 目标图残影、100px 像素标尺和编号红框）。\n"
                            + json.dumps(coder_payload, ensure_ascii=False, separators=(",", ":"))
                        )
                        if decision:
                            context_text += "\n本轮 Critic 判断：" + json.dumps(
                                decision, ensure_ascii=False, separators=(",", ":")
                            )
                        else:
                            context_text += "\n本轮修复建议：\n" + feedback
                        shared_context = (context_text, critic_images)
                        history.append({
                            "round": number,
                            "review": decision if decision else feedback,
                        })
                update_token_metrics(metrics)
                if stop_reason is not None:
                    metrics["stop_reason"] = stop_reason
                write_json(metrics_path, metrics)
                if stop_reason is not None:
                    break
        if not keep_intermediate:
            if keep_baseline and len(metrics["rounds"]) > 1:
                initial = destination / metrics["rounds"][0]["artifact_dir"]
                baseline = destination / "baseline"
                baseline.mkdir()
                for filename in ("page.html", "render.png"):
                    shutil.copyfile(initial / filename, baseline / filename)
            for record in metrics["rounds"][:-1]:
                shutil.rmtree(destination / record["artifact_dir"])
                record["artifact_dir"] = None
        metrics["status"] = "completed"
    except Exception:
        metrics["status"] = "failed"
        raise
    finally:
        update_token_metrics(metrics)
        write_json(metrics_path, metrics)
    return metrics
