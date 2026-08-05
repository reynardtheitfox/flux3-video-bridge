from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from .workflow import WorkflowError

_ALLOWED_ASPECT_RATIOS = frozenset({"landscape", "square", "portrait"})
_ALLOWED_INPUTS = frozenset({"prompt", "aspect_ratio", "width", "height"})
_ALLOWED_OPENAI_FIELDS = frozenset(
    {"prompt", "model", "n", "size", "response_format", "output_format", "background", "quality"}
)
_DECIMAL_INTEGER = re.compile(r"[0-9]+")
_OPENAI_SIZE = re.compile(r"([0-9]+)x([0-9]+)")


@dataclass(frozen=True)
class ImageRequest:
    prompt: str
    aspect_ratio: str
    kind: str = "image"


def _dimension(value: object, name: str) -> int:
    if isinstance(value, bool):
        raise WorkflowError(f"Hermes image workflow requires numeric {name}")
    if isinstance(value, int):
        dimension = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        dimension = int(value)
    elif isinstance(value, str) and _DECIMAL_INTEGER.fullmatch(value):
        dimension = int(value)
    else:
        raise WorkflowError(f"Hermes image workflow requires numeric {name}")
    if not 64 <= dimension <= 8192:
        raise WorkflowError("Hermes image dimensions must be between 64 and 8192")
    return dimension


def _aspect_from_dimensions(width: object, height: object) -> str:
    parsed_width = _dimension(width, "width")
    parsed_height = _dimension(height, "height")
    ratio = parsed_width / parsed_height
    if ratio > 1.12:
        return "landscape"
    if ratio < 0.88:
        return "portrait"
    return "square"


def parse_image_workflow(workflow: object) -> ImageRequest:
    if not isinstance(workflow, dict) or len(workflow) != 1:
        raise WorkflowError("Hermes image workflow must contain exactly one node")
    node = next(iter(workflow.values()))
    if not isinstance(node, dict) or node.get("class_type") != "HermesImageGenerate":
        raise WorkflowError("Unsupported Hermes image workflow node")
    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        raise WorkflowError("Hermes image workflow inputs are required")
    unknown = set(inputs) - _ALLOWED_INPUTS
    if unknown:
        raise WorkflowError("Hermes image workflow contains unsupported inputs")

    prompt = inputs.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise WorkflowError("Hermes image prompt is required")
    prompt = prompt.strip()
    if len(prompt) > 20_000:
        raise WorkflowError("Hermes image prompt exceeds 20000 characters")

    aspect_ratio = inputs.get("aspect_ratio")
    if aspect_ratio is None:
        aspect_ratio = _aspect_from_dimensions(inputs.get("width"), inputs.get("height"))
    if not isinstance(aspect_ratio, str) or aspect_ratio not in _ALLOWED_ASPECT_RATIOS:
        raise WorkflowError("Hermes image aspect_ratio must be landscape, square, or portrait")

    return ImageRequest(prompt=prompt, aspect_ratio=aspect_ratio)


def parse_openai_image_request(payload: dict[str, Any]) -> ImageRequest:
    unknown = sorted(set(payload) - _ALLOWED_OPENAI_FIELDS)
    if unknown:
        raise WorkflowError(f"unsupported image generation fields: {', '.join(unknown)}")

    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise WorkflowError("prompt must be a non-empty string")
    prompt = prompt.strip()
    if len(prompt) > 20_000:
        raise WorkflowError("prompt exceeds 20000 characters")

    model = payload.get("model")
    if model is not None and (not isinstance(model, str) or not model.strip() or len(model) > 200):
        raise WorkflowError("model must be a non-empty string of at most 200 characters")

    count = payload.get("n", 1)
    if isinstance(count, bool) or count != 1:
        raise WorkflowError("n must be 1")

    size = payload.get("size", "1024x1024")
    match = _OPENAI_SIZE.fullmatch(size) if isinstance(size, str) else None
    if match is None:
        raise WorkflowError("size must use WIDTHxHEIGHT")
    width = _dimension(match.group(1), "width")
    height = _dimension(match.group(2), "height")

    if payload.get("response_format", "b64_json") != "b64_json":
        raise WorkflowError("response_format must be b64_json")
    if payload.get("output_format", "png") != "png":
        raise WorkflowError("output_format must be png")
    background = payload.get("background", "auto")
    if not isinstance(background, str) or background not in {"auto", "opaque"}:
        raise WorkflowError("background must be auto or opaque")
    if payload.get("quality", "auto") != "auto":
        raise WorkflowError("quality must be auto")

    return ImageRequest(prompt=prompt, aspect_ratio=_aspect_from_dimensions(width, height))


def image_request_from_dict(payload: dict[str, Any]) -> ImageRequest:
    if payload.get("kind") != "image":
        raise WorkflowError("Stored image job has an invalid kind")
    prompt = payload.get("prompt")
    aspect_ratio = payload.get("aspect_ratio")
    if not isinstance(prompt, str) or not isinstance(aspect_ratio, str):
        raise WorkflowError("Stored image job is invalid")
    return ImageRequest(prompt=prompt, aspect_ratio=aspect_ratio)
