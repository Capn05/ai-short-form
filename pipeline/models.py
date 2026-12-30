"""Generation models shared by the CLI and Celery worker."""

import os
from typing import Literal

from openai import OpenAI
from openai.types.responses import ResponseUsage


TEXT_MODEL = "gpt-6.3-astra"
IMAGE_MODEL = "gpt-image-2.6-sunburst"
IMAGE_QUALITY = "max"
SEEDANCE_MODEL = "bytedance/seedance-2.6-flash"
SEEDANCE_RESOLUTION = os.getenv("SEEDANCE_RESOLUTION", "720p").strip().lower()
MAX_CLIP_SECONDS = 30


def generate_text(
    client: OpenAI,
    prompt: str,
    *,
    instructions: str | None = None,
    images: list[str] | None = None,
    json_output: bool = False,
    effort: Literal["low", "high"] = "low",
) -> tuple[str, ResponseUsage | None]:
    content = [{"type": "input_text", "text": prompt}]
    for url in images or []:
        content.append({"type": "input_image", "image_url": url, "detail": "auto"})

    response = client.responses.create(
        model=TEXT_MODEL,
        instructions=instructions,
        input=[{"role": "user", "content": content}],
        reasoning={"effort": effort},
        # The budget includes reasoning, even when the answer is a single index.
        max_output_tokens=25_000 if effort == "high" else 8_192,
        text={"format": {"type": "json_object" if json_output else "text"}},
        store=False,
    )
    if response.status != "completed":
        reason = response.incomplete_details.reason if response.incomplete_details else response.status
        raise RuntimeError(f"{TEXT_MODEL} did not complete the response ({reason})")
    text = response.output_text.strip()
    if not text:
        raise RuntimeError(f"{TEXT_MODEL} returned no text")
    return text, response.usage
