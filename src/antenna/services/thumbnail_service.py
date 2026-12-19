from __future__ import annotations

import re
from pathlib import Path

import httpx

from antenna.config import Settings


class ThumbnailService:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.directory = settings.app.thumbnail_path
        self.directory.mkdir(parents=True, exist_ok=True)

    def _target(self, video_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", video_id):
            raise ValueError("invalid thumbnail video ID")
        return self.directory / f"{video_id}.jpg"

    def remove(self, video_id: str) -> None:
        self._target(video_id).unlink(missing_ok=True)

    def download(self, video_id: str, thumbnail_url: str | None) -> str | None:
        if not thumbnail_url:
            return None
        target = self._target(video_id)
        if target.exists() and target.stat().st_size > 0:
            return self._static_path(target)
        try:
            response = httpx.get(thumbnail_url, timeout=20)
            response.raise_for_status()
        except httpx.HTTPError:
            return None
        if not response.content:
            return None
        target.write_bytes(response.content)
        return self._static_path(target)

    def _static_path(self, path: Path) -> str:
        return f"static/thumbnails/{path.name}"
