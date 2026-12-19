from __future__ import annotations

import sqlite3

from antenna.db import Database
from antenna.logging_util import get_logger
from antenna.models import LIBRARY_ARCHIVED, LIBRARY_NEW, YoutubeMetadata
from antenna.services.thumbnail_service import ThumbnailService
from antenna.services.youtube_service import YoutubeService


class LibraryService:
    def __init__(self, db: Database, youtube: YoutubeService, thumbnails: ThumbnailService):
        self.db = db
        self.youtube = youtube
        self.thumbnails = thumbnails
        self.logger = get_logger("antenna.library")

    def list_videos(self, state: str, *, limit: int | None = None, offset: int = 0) -> list[dict]:
        return self.db.list_videos(state, limit=limit, offset=offset)

    def save_video(self, item: YoutubeMetadata) -> None:
        if self.db.save_youtube(item, None) == LIBRARY_NEW:
            self._download(item.url, item.video_id, item.thumbnail_url)

    def update_state(self, urls: list[str], state: str) -> int:
        return self._sync_thumbnails(self.db.change_video_state(state, urls=urls), state)

    def update_all(self, from_state: str, to_state: str) -> int:
        return self._sync_thumbnails(self.db.change_video_state(to_state, from_state=from_state), to_state)

    def _sync_thumbnails(self, rows: list[sqlite3.Row], state: str) -> int:
        if state == LIBRARY_ARCHIVED:
            self._remove_unused({row["video_id"] for row in rows})
        else:
            for row in rows:
                if row["thumbnail_path"]:
                    continue
                try:
                    metadata = self.youtube.fetch_metadata(row["url"])
                except Exception as exc:
                    self.logger.warning("cannot restore thumbnail for %s: %s", row["video_id"], exc)
                    continue
                self._download(row["url"], row["video_id"], metadata.thumbnail_url)
        return len(rows)

    def _download(self, url: str, video_id: str, thumbnail_url: str | None) -> None:
        try:
            path = self.thumbnails.download(video_id, thumbnail_url)
        except (OSError, ValueError) as exc:
            self.logger.warning("cannot save thumbnail for %s: %s", video_id, exc)
            return
        # An archive may have committed while the network request was in flight.
        if path and not self.db.attach_thumbnail(url, video_id, path):
            self._remove_unused({video_id})

    def _remove_unused(self, video_ids: set[str]) -> None:
        if not video_ids:
            return
        # Serialize the final ownership check and unlink with concurrent Mark new requests.
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for video_id in video_ids:
                if conn.execute(
                    "SELECT 1 FROM youtube WHERE video_id = ? AND library_state = ?", (video_id, LIBRARY_NEW)
                ).fetchone():
                    continue
                try:
                    self.thumbnails.remove(video_id)
                except (OSError, ValueError) as exc:
                    self.logger.warning("cannot delete thumbnail for %s: %s", video_id, exc)
