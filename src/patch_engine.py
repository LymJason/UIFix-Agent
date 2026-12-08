"""DOM anchoring (data-uid) and deterministic atomic JSON UI-Patch engine."""

import json
import re
from bs4 import BeautifulSoup, Tag

SKIP_TAGS = {"script", "style", "noscript", "template", "svg", "path", "circle", "rect",
             "line", "polyline", "polygon", "g", "defs", "lineargradient", "stop", "text"}


def inject_anchors(html: str) -> str:
    """Assign stable short data-uid anchors (u1, u2, ...) to body elements."""
    soup = BeautifulSoup(html, "html.parser")
    body = soup.body
    if body is None:
        return html
    existing = set()
    for tag in body.find_all(True):
        uid = tag.get("data-uid")
        if uid:
            existing.add(uid)
    counter = 1
    for tag in body.find_all(True):
        if tag.name and tag.name.lower() in SKIP_TAGS:
            continue
        if tag.find_parent("svg") is not None:
            continue
        if not tag.get("data-uid"):
            while f"u{counter}" in existing:
                counter += 1
            uid = f"u{counter}"
            tag["data-uid"] = uid
            existing.add(uid)
            counter += 1
    return str(soup)


def strip_anchors(html: str) -> str:
    """Remove data-uid attributes for clean export."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(attrs={"data-uid": True}):
        del tag["data-uid"]
    return str(soup)


def extract_patches(text: str):
    """Extract a list of atomic JSON patch dicts from model output, or return None."""
    stripped = text.strip()
    fenced = re.search(r"```(?:json)?\s*(\[.*?\]|\{.*?\})\s*```", stripped, re.DOTALL | re.IGNORECASE)
    candidate = fenced.group(1) if fenced else stripped
    try:
        parsed = json.loads(candidate)
    except ValueError:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("patches"), list):
        parsed = parsed["patches"]
    if not isinstance(parsed, list):
        return None
    valid = [item for item in parsed if isinstance(item, dict) and isinstance(item.get("op"), str)]
    return valid if valid or parsed == [] else None


def _merge_inline_style(existing: str, updates: dict) -> str:
    props = {}
    for chunk in (existing or "").split(";"):
        if ":" not in chunk:
            continue
        key, value = chunk.split(":", 1)
        key = key.strip()
        if key:
            props[key] = value.strip()
    for key, value in updates.items():
        if value is None or value == "":
            props.pop(str(key).strip(), None)
        else:
            props[str(key).strip()] = str(value).strip()
    return "; ".join(f"{k}: {v}" for k, v in props.items())


def _append_style_rule(soup: BeautifulSoup, selector: str, declarations: dict):
    lines = [f"  {str(k).strip()}: {str(v).strip()};" for k, v in declarations.items() if v is not None]
    if not lines:
        return False
    rule = f"\n{selector} {{\n" + "\n".join(lines) + "\n}\n"
    patch_style = soup.find("style", id="ui-fixer-patches")
    if patch_style is None:
        patch_style = soup.new_tag("style", id="ui-fixer-patches")
        if soup.head is not None:
            soup.head.append(patch_style)
        elif soup.html is not None:
            soup.html.insert(0, patch_style)
        else:
            soup.insert(0, patch_style)
    patch_style.string = (patch_style.string or "") + rule
    return True


def _find_target(soup: BeautifulSoup, patch: dict):
    uid = patch.get("uid")
    if uid:
        node = soup.find(attrs={"data-uid": str(uid)})
        if node is not None:
            return node
    selector = patch.get("selector")
    if selector:
        try:
            matches = soup.select(selector)
            if matches:
                return matches[0]
        except Exception:
            return None
    return None


def apply_patches(html: str, patches: list):
    """Apply atomic JSON UI patches deterministically without rewriting untouched HTML."""
    soup = BeautifulSoup(html, "html.parser")
    applied = 0
    failed = []

    for idx, patch in enumerate(patches):
        op = patch.get("op", "").strip().lower()
        try:
            if op == "style_rule":
                selector = str(patch.get("selector", "")).strip()
                props = patch.get("set") or patch.get("css") or {}
                if not selector or not isinstance(props, dict) or not props:
                    failed.append({"index": idx, "op": op, "reason": "missing selector or set"})
                    continue
                if _append_style_rule(soup, selector, props):
                    applied += 1
                else:
                    failed.append({"index": idx, "op": op, "reason": "empty declarations"})
                continue

            node = _find_target(soup, patch)
            if node is None:
                failed.append({"index": idx, "op": op, "target": patch.get("uid") or patch.get("selector"), "reason": "target not found"})
                continue

            if op == "css":
                props = patch.get("set") or patch.get("css") or {}
                if not isinstance(props, dict) or not props:
                    failed.append({"index": idx, "op": op, "reason": "missing css dict"})
                    continue
                node["style"] = _merge_inline_style(node.get("style", ""), props)
                applied += 1
            elif op == "set_attr":
                attr = str(patch.get("attr", "")).strip()
                if not attr:
                    failed.append({"index": idx, "op": op, "reason": "missing attr"})
                    continue
                val = patch.get("value")
                if val is None:
                    node.attrs.pop(attr, None)
                else:
                    node[attr] = str(val)
                applied += 1
            elif op == "set_text":
                node.string = str(patch.get("value", ""))
                applied += 1
            elif op == "remove":
                node.decompose()
                applied += 1
            elif op == "insert_html":
                markup = str(patch.get("html", "")).strip()
                position = str(patch.get("position", "beforeend")).lower()
                if not markup:
                    failed.append({"index": idx, "op": op, "reason": "empty html"})
                    continue
                frag = BeautifulSoup(markup, "html.parser")
                nodes = [child for child in list(frag.contents) if isinstance(child, Tag) or str(child).strip()]
                if position == "beforebegin":
                    for child in nodes:
                        node.insert_before(child)
                elif position == "afterend":
                    for child in reversed(nodes):
                        node.insert_after(child)
                elif position == "afterbegin":
                    for child in reversed(nodes):
                        node.insert(0, child)
                else:
                    for child in nodes:
                        node.append(child)
                applied += 1
            else:
                failed.append({"index": idx, "op": op, "reason": f"unsupported op {op}"})
        except Exception as error:
            failed.append({"index": idx, "op": op, "reason": str(error)})

    result_html = inject_anchors(str(soup))
    if not result_html.lstrip().lower().startswith("<!doctype"):
        result_html = "<!doctype html>\n" + result_html
    return result_html, {"patch_count": len(patches), "applied": applied, "failed": failed}
