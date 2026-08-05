from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    url_prefix: str
    api_key: str
    poll_interval_seconds: float = 5.0
    retention_hours: int = 48
    max_queued_jobs: int = 5
    max_upload_bytes: int = 10 * 1024 * 1024
    max_video_bytes: int = 200 * 1024 * 1024
    max_image_bytes: int = 20 * 1024 * 1024
    image_tool_url: str | None = None
    image_tool_api_key: str | None = None
    image_tool_ca_cert: Path | None = None
    image_tool_timeout_seconds: float = 600.0

    def __post_init__(self) -> None:
        if self.poll_interval_seconds <= 0:
            raise ValueError("poll_interval_seconds must be positive")
        if self.retention_hours <= 0:
            raise ValueError("retention_hours must be positive")
        if self.max_queued_jobs <= 0:
            raise ValueError("max_queued_jobs must be positive")
        if self.max_upload_bytes <= 0 or self.max_video_bytes <= 0 or self.max_image_bytes <= 0:
            raise ValueError("byte limits must be positive")
        if self.image_tool_timeout_seconds <= 0:
            raise ValueError("image_tool_timeout_seconds must be positive")
        if bool(self.image_tool_url) != bool(self.image_tool_api_key):
            raise ValueError("image_tool_url and image_tool_api_key must be configured together")
        if self.image_tool_ca_cert is not None and self.image_tool_url is None:
            raise ValueError("image_tool_ca_cert requires image_tool_url")
        if self.image_tool_api_key is not None and len(self.image_tool_api_key) < 32:
            raise ValueError("image_tool_api_key must contain at least 32 characters")

    @classmethod
    def from_env(cls) -> Settings:
        prefix = os.environ.get("BRIDGE_URL_PREFIX", "").strip().strip("/")
        api_key = os.environ.get("BRIDGE_API_KEY", "").strip()
        if len(prefix) < 24 or any(
            ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_" for ch in prefix
        ):
            raise RuntimeError("BRIDGE_URL_PREFIX must be at least 24 URL-safe characters")
        if len(api_key) < 24:
            raise RuntimeError("BRIDGE_API_KEY must be at least 24 characters")
        return cls(
            data_dir=Path(os.environ.get("BRIDGE_DATA_DIR", "/config")).resolve(),
            url_prefix=prefix,
            api_key=api_key,
            poll_interval_seconds=float(os.environ.get("BRIDGE_POLL_INTERVAL_SECONDS", "5")),
            retention_hours=int(os.environ.get("BRIDGE_RETENTION_HOURS", "48")),
            max_queued_jobs=int(os.environ.get("BRIDGE_MAX_QUEUED_JOBS", "5")),
            max_image_bytes=int(os.environ.get("BRIDGE_MAX_IMAGE_BYTES", str(20 * 1024 * 1024))),
            image_tool_url=os.environ.get("IMAGE_TOOL_URL", "").strip() or None,
            image_tool_api_key=os.environ.get("IMAGE_TOOL_API_KEY", "").strip() or None,
            image_tool_ca_cert=(
                Path(os.environ["IMAGE_TOOL_CA_CERT"]).resolve()
                if os.environ.get("IMAGE_TOOL_CA_CERT", "").strip()
                else None
            ),
            image_tool_timeout_seconds=float(os.environ.get("IMAGE_TOOL_TIMEOUT_SECONDS", "600")),
        )
