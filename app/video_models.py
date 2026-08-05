from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final


@dataclass(frozen=True)
class VideoFamily:
    text_endpoint: str
    image_endpoint: str
    aspect_ratios: tuple[str, ...] | None = None
    resolutions: tuple[str, ...] | None = None
    durations: tuple[int, ...] | None = None
    duration_suffix: str = ""
    image_param_key: str = "image_url"
    audio: bool = False
    aspect_ratio_text_only: bool = False


DEFAULT_VIDEO_MODEL: Final = "pixverse-v6"
VIDEO_FAMILIES: Final[Mapping[str, VideoFamily]] = MappingProxyType(
    {
        "ltx-2.3": VideoFamily(
            text_endpoint="fal-ai/ltx-2.3-22b/text-to-video",
            image_endpoint="fal-ai/ltx-2.3-22b/image-to-video",
            audio=True,
        ),
        "pixverse-v6": VideoFamily(
            text_endpoint="fal-ai/pixverse/v6/text-to-video",
            image_endpoint="fal-ai/pixverse/v6/image-to-video",
            aspect_ratios=("16:9", "9:16"),
            resolutions=("360p", "540p", "720p", "1080p"),
            durations=(1, 15),
            audio=True,
            aspect_ratio_text_only=True,
        ),
        "veo3.1": VideoFamily(
            text_endpoint="fal-ai/veo3.1",
            image_endpoint="fal-ai/veo3.1/image-to-video",
            aspect_ratios=("16:9", "9:16"),
            resolutions=("720p", "1080p", "4k"),
            durations=(4, 6, 8),
            duration_suffix="s",
            audio=True,
        ),
        "seedance-2.0": VideoFamily(
            text_endpoint="bytedance/seedance-2.0/text-to-video",
            image_endpoint="bytedance/seedance-2.0/image-to-video",
            aspect_ratios=("21:9", "16:9", "4:3", "1:1", "3:4", "9:16"),
            resolutions=("480p", "720p", "1080p"),
            durations=(4, 15),
            audio=True,
        ),
        "kling-v3-4k": VideoFamily(
            text_endpoint="fal-ai/kling-video/v3/4k/text-to-video",
            image_endpoint="fal-ai/kling-video/v3/4k/image-to-video",
            aspect_ratios=("16:9", "9:16", "1:1"),
            durations=(3, 15),
            image_param_key="start_image_url",
            audio=True,
        ),
        "happy-horse": VideoFamily(
            text_endpoint="alibaba/happy-horse/text-to-video",
            image_endpoint="alibaba/happy-horse/image-to-video",
        ),
    }
)
SUPPORTED_VIDEO_MODELS: Final = tuple(VIDEO_FAMILIES)


def _is_duration_range(durations: tuple[int, ...]) -> bool:
    return len(durations) == 2 and durations[1] - durations[0] > 1


def _normalize_duration(family: VideoFamily, duration: int) -> int | None:
    durations = family.durations
    if durations is None:
        return None
    if _is_duration_range(durations):
        return max(durations[0], min(durations[1], duration))
    if duration in durations:
        return duration
    return min(durations, key=lambda candidate: abs(candidate - duration))


def build_video_request(
    model: str,
    *,
    prompt: str,
    image_url: str | None,
    duration: int,
    aspect_ratio: str,
    resolution: str,
    generate_audio: bool,
) -> tuple[str, dict[str, object]]:
    family = VIDEO_FAMILIES[model]
    endpoint = family.image_endpoint if image_url is not None else family.text_endpoint
    payload: dict[str, object] = {"prompt": prompt}

    if image_url is not None:
        payload[family.image_param_key] = image_url

    if family.aspect_ratios and aspect_ratio in family.aspect_ratios:
        if image_url is None or not family.aspect_ratio_text_only:
            payload["aspect_ratio"] = aspect_ratio

    if family.resolutions and resolution in family.resolutions:
        payload["resolution"] = resolution

    normalized_duration = _normalize_duration(family, duration)
    if normalized_duration is not None:
        payload["duration"] = f"{normalized_duration}{family.duration_suffix}"

    if family.audio:
        payload["generate_audio"] = generate_audio

    return endpoint, payload
