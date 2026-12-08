"""OpenAI-compatible Chat Completions with local image inputs."""

import base64
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Sequence, Tuple

from dotenv import load_dotenv
from openai import OpenAI
from PIL import Image

from .prompts import DESIGN2CODE_DIRECT, INITIAL_CODER_PROMPT


@dataclass
class Completion:
    text: str
    prompt_tokens: Optional[int]
    completion_tokens: Optional[int]
    total_tokens: Optional[int]
    finish_reason: Optional[str] = None

    def usage(self):
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
        }


def image_data_url(path: Path) -> str:
    with Image.open(path) as image:
        media_type = {"PNG": "image/png", "JPEG": "image/jpeg"}.get(image.format)
    if media_type is None:
        raise ValueError(f"当前仅支持 PNG/JPEG 图片: {path}")
    data = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{media_type};base64,{data}"


class LLMClient:
    def __init__(self, env_path: Path):
        load_dotenv(env_path, override=True)
        names = ("API_KEY", "BASE_URL", "MODEL_NAME")
        values = {name: os.getenv(name, "").strip() for name in names}
        missing = [name for name in names if not values[name]]
        if missing:
            raise ValueError(f"请在 {env_path} 配置 {', '.join(missing)}")
        self.model = values["MODEL_NAME"]
        self.base_url = values["BASE_URL"]
        self._extra_body = (
            {"enable_thinking": False}
            if ("dashscope" in self.base_url.lower() or "aliyuncs.com" in self.base_url.lower())
            else None
        )
        self.client = OpenAI(
            api_key=values["API_KEY"], base_url=self.base_url, timeout=180,
        )

    def direct(self, image: Path) -> Completion:
        kwargs = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": DESIGN2CODE_DIRECT},
                {"type": "image_url", "image_url": {"url": image_data_url(image), "detail": "high"}},
            ]}],
            "temperature": 0.0,
            "seed": 2024,
        }
        if self._extra_body is not None:
            kwargs["extra_body"] = self._extra_body
        response = self.client.with_options(max_retries=0).chat.completions.create(**kwargs)
        return self._read_completion(response)

    def complete(
        self, system: str, prompt: str, images: Sequence[Tuple[str, Path]]
    ) -> Completion:
        content = [{"type": "text", "text": prompt}]
        for label, path in images:
            content.extend([
                {"type": "text", "text": label},
                {"type": "image_url", "image_url": {"url": image_data_url(path)}},
            ])
        kwargs = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "temperature": 0.1,
        }
        if self._extra_body is not None:
            kwargs["extra_body"] = self._extra_body
        response = self.client.chat.completions.create(**kwargs)
        return self._read_completion(response)

    @staticmethod
    def _read_completion(response) -> Completion:
        if not response.choices:
            raise RuntimeError("模型响应没有返回候选结果")
        choice = response.choices[0]
        usage = response.usage
        return Completion(
            text=(choice.message.content or "").strip(),
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            total_tokens=getattr(usage, "total_tokens", None),
            finish_reason=choice.finish_reason,
        )
