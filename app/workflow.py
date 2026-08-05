from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .video_models import DEFAULT_VIDEO_MODEL, VIDEO_FAMILIES


class WorkflowError(ValueError):
    """The submitted workflow is not a valid bridge workflow."""


@dataclass(frozen=True)
class Flux3Request:
    prompt: str
    duration: int
    aspect_ratio: str
    resolution: str
    generate_audio: bool
    grounding: bool
    image_name: str | None
    model: str = DEFAULT_VIDEO_MODEL

    @property
    def mode(self) -> str:
        return "image_to_video" if self.image_name else "text_to_video"


def parse_flux3_workflow(workflow: object) -> Flux3Request:
    if not isinstance(workflow, dict):
        raise WorkflowError("Workflow must be a JSON object")

    node: dict[str, Any] | None = None
    accepted_node_types = {"HermesVideoGenerate", "HermesFlux3Video"}
    for candidate in workflow.values():
        if isinstance(candidate, dict) and candidate.get("class_type") in accepted_node_types:
            node = candidate
            break
    if node is None:
        raise WorkflowError("Workflow must contain a HermesVideoGenerate node")

    inputs = node.get("inputs")
    if not isinstance(inputs, dict):
        raise WorkflowError("HermesVideoGenerate inputs must be an object")

    prompt = inputs.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        raise WorkflowError("prompt must be a non-empty string")
    if len(prompt.encode("utf-8")) > 2_048:
        raise WorkflowError("prompt must not exceed 2048 UTF-8 bytes")

    duration_raw = inputs.get("duration_seconds", inputs.get("duration", 10))
    if isinstance(duration_raw, str) and duration_raw.strip().isdigit():
        duration_raw = int(duration_raw.strip())
    if (
        isinstance(duration_raw, bool)
        or not isinstance(duration_raw, (int, float))
        or (isinstance(duration_raw, float) and not duration_raw.is_integer())
    ):
        raise WorkflowError("duration_seconds must be a number between 5 and 15")
    duration = int(duration_raw)
    if duration < 5 or duration > 15:
        raise WorkflowError("duration_seconds must be between 5 and 15")

    aspect_ratio = inputs.get("aspect_ratio", "16:9")
    if aspect_ratio not in {"16:9", "9:16"}:
        raise WorkflowError("aspect_ratio must be 16:9 or 9:16")

    resolution = inputs.get("resolution", "720p")
    if resolution != "720p":
        raise WorkflowError("resolution must be 720p")

    image_name = inputs.get("image") or inputs.get("input_image")
    if image_name == "%reference_image_name%":
        image_name = None
    if image_name is not None and (not isinstance(image_name, str) or not image_name.strip()):
        raise WorkflowError("image must be a non-empty uploaded filename")

    generate_audio = inputs.get("generate_audio", True)
    grounding = inputs.get("grounding", True)
    if not isinstance(generate_audio, bool) or not isinstance(grounding, bool):
        raise WorkflowError("generate_audio and grounding must be booleans")

    model = inputs.get("model", DEFAULT_VIDEO_MODEL)
    if not isinstance(model, str) or not model.strip() or len(model) > 200:
        raise WorkflowError("video model must be a non-empty string of at most 200 characters")
    model = model.strip()
    if model not in VIDEO_FAMILIES:
        raise WorkflowError(f"unsupported video model: {model}")

    return Flux3Request(
        prompt=prompt.strip(),
        duration=duration,
        aspect_ratio=aspect_ratio,
        resolution=resolution,
        generate_audio=generate_audio,
        grounding=grounding,
        image_name=image_name.strip() if isinstance(image_name, str) else None,
        model=model,
    )
