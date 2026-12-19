from datetime import timedelta
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient

from antenna.app import create_app
from antenna.config import AppConfig, ListsConfig, Settings
from antenna.db import Database, dt_to_db, utcnow
from antenna.models import YoutubeMetadata
from antenna.services.scan_service import ScanAlreadyRunningError


def make_app(tmp_path, *, follow=None):
    settings = Settings(
        lists=ListsConfig(follow=follow or []),
        app=AppConfig(
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            thumbnail_dir=str(tmp_path / "thumbnails"),
        ),
    )
    return create_app(settings)


class RecordingScanner:
    def __init__(self):
        self.calls = []
        self.cancelled = False

    def start(self, *, force=False, limit_accounts=None):
        self.calls.append({"force": force, "limit_accounts": limit_accounts})
        return {"id": 1, "status": "running", "stats": {}}

    def cancel(self):
        self.cancelled = True
        return {"id": 1, "status": "running", "message": "Cancelling scan", "stats": {}}

    def is_running(self):
        return False


class BusyScanner(RecordingScanner):
    def start(self, *, force=False, limit_accounts=None):
        self.calls.append({"force": force, "limit_accounts": limit_accounts})
        raise ScanAlreadyRunningError({"id": 7, "status": "running", "stats": {}})

    def is_running(self):
        return True


def test_dashboard_latest_scan_uses_local_time(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    scan_id = app.state.db.create_scan()
    app.state.db.finish_scan(scan_id, "success", None, {})

    response = client.get("/")

    assert response.status_code == 200
    assert "Next Auto Scan" in response.text
    assert "Rate Limit Pause" not in response.text
    assert "data-local-time" in response.text
    assert "timeZoneName" not in response.text


def test_app_startup_cleans_stale_running_scans(tmp_path):
    settings = Settings(
        app=AppConfig(
            database_url=f"sqlite:///{tmp_path / 'test.db'}",
            thumbnail_dir=str(tmp_path / "thumbnails"),
        ),
    )
    db = Database(settings)
    db.initialize()
    scan_id = db.create_scan()

    app = create_app(settings)

    scan = app.state.db.get_scan(scan_id)
    assert scan["status"] == "failed"
    assert scan["message"] == "Scan interrupted by application restart"


def test_dashboard_has_force_scan_button(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)

    response = client.get("/")

    assert response.status_code == 200
    assert 'action="/scans/force"' in response.text
    assert "Force Scan" in response.text


def test_scan_forms_start_regular_and_force_scans(tmp_path):
    app = make_app(tmp_path)
    app.state.scanner = RecordingScanner()
    client = TestClient(app)

    regular = client.post("/scans", follow_redirects=False)
    forced = client.post("/scans/force", follow_redirects=False)

    assert regular.status_code == 303
    assert regular.headers["location"] == "/"
    assert forced.status_code == 303
    assert forced.headers["location"] == "/"
    assert app.state.scanner.calls == [
        {"force": False, "limit_accounts": None},
        {"force": True, "limit_accounts": None},
    ]


def test_scan_api_returns_conflict_when_scan_is_running(tmp_path):
    app = make_app(tmp_path)
    app.state.scanner = BusyScanner()
    client = TestClient(app)

    response = client.post("/api/scans", json={"force": True})

    assert response.status_code == 409
    assert response.json()["detail"]["error"] == "scan_in_progress"
    assert response.json()["detail"]["scan"]["id"] == 7


def test_cancel_scan_api_requests_cancellation(tmp_path):
    app = make_app(tmp_path)
    scanner = RecordingScanner()
    app.state.scanner = scanner
    client = TestClient(app)

    response = client.post("/api/scans/cancel")

    assert response.status_code == 200
    assert response.json()["message"] == "Cancelling scan"
    assert scanner.cancelled is True


def test_archived_page_paginates_and_archive_all_updates_new_queue(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)

    for index in range(25):
        video_id = f"video{index}"
        app.state.db.save_youtube(
            YoutubeMetadata(
                url=f"https://www.youtube.com/watch?v={video_id}",
                video_id=video_id,
                title=f"Video {index}",
                channel_id=None,
                channel_name=None,
                start_at=utcnow() - timedelta(minutes=index),
                media_type=None,
                status="public",
                thumbnail_url=None,
            ),
            None,
        )

    archive_all = client.post("/videos/archive-all", follow_redirects=False)
    assert archive_all.status_code == 303
    assert archive_all.headers["location"] == "/videos?state=new"
    assert app.state.db.count_videos("new") == 0
    assert app.state.db.count_videos("archived") == 25

    page = client.get("/videos?state=archived&page=2")
    assert page.status_code == 200
    assert "Page 2 / 2" in page.text


def test_new_page_paginates_and_times_use_local_time(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)

    for index in range(25):
        video_id = f"new{index}"
        app.state.db.save_youtube(
            YoutubeMetadata(
                url=f"https://www.youtube.com/watch?v={video_id}",
                video_id=video_id,
                title=f"New {index}",
                channel_id=None,
                channel_name=None,
                start_at=utcnow() - timedelta(minutes=index),
                media_type=None,
                status="public",
                thumbnail_url=None,
            ),
            None,
        )

    page = client.get("/videos?state=new&page=2")

    assert page.status_code == 200
    assert "Page 2 / 2" in page.text
    assert "data-local-time" in page.text


def test_new_page_lazy_loads_thumbnails(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    app.state.db.save_youtube(
        YoutubeMetadata(
            url="https://www.youtube.com/watch?v=thumbed",
            video_id="thumbed",
            title="Thumbed",
            channel_id=None,
            channel_name=None,
            start_at=utcnow(),
            media_type=None,
            status="public",
            thumbnail_url=None,
        ),
        "static/thumbnails/thumbed.jpg",
    )

    page = client.get("/videos?state=new")

    assert page.status_code == 200
    assert 'loading="lazy"' in page.text
    assert 'decoding="async"' in page.text


def test_settings_rate_limit_pause_uses_local_time(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    pause_until = utcnow() + timedelta(hours=1)
    app.state.db.set_runtime_value("twitter_pause_until", dt_to_db(pause_until))

    response = client.get("/settings")

    assert response.status_code == 200
    assert "data-local-time" in response.text
    assert "Pause until" in response.text


def test_accounts_page_lists_scan_state_and_scan_button(tmp_path):
    app = make_app(tmp_path, follow=["example_user"])
    client = TestClient(app)
    now = utcnow()
    app.state.db.upsert_account_state(
        "example_user",
        last_scan_at=now - timedelta(hours=2),
        last_tweet_at=now - timedelta(days=2, hours=3),
        last_status_id="12345",
        last_status="success",
    )

    response = client.get("/accounts")

    assert response.status_code == 200
    assert "example_user" in response.text
    assert "Tweet age" in response.text
    assert "Latest status ID" in response.text
    assert "12345" in response.text
    assert "Next account scan" in response.text
    assert "Updated" not in response.text
    assert "<td>2</td>" in response.text
    assert 'action="/accounts/scan"' in response.text
    assert "Scan" in response.text
    assert "data-local-time" in response.text


def test_accounts_page_sorts_by_selected_field(tmp_path):
    app = make_app(tmp_path, follow=["older_user", "recent_user", "never_user"])
    client = TestClient(app)
    now = utcnow()
    app.state.db.upsert_account_state(
        "older_user",
        last_scan_at=now - timedelta(hours=3),
        last_tweet_at=now - timedelta(days=5),
        last_status_id="100",
        last_status="success",
    )
    app.state.db.upsert_account_state(
        "recent_user",
        last_scan_at=now - timedelta(hours=1),
        last_tweet_at=now - timedelta(hours=2),
        last_status_id="200",
        last_status="success",
    )

    response = client.get("/accounts?sort=last_tweet_at&direction=desc")

    assert response.status_code == 200
    assert 'option value="last_tweet_at" selected' in response.text
    assert 'option value="desc" selected' in response.text
    assert response.text.index("<td>recent_user</td>") < response.text.index("<td>older_user</td>")
    assert response.text.index("<td>older_user</td>") < response.text.index("<td>never_user</td>")


def test_single_account_scan_form_redirects_to_dashboard(tmp_path):
    app = make_app(tmp_path, follow=["target_user"])
    app.state.scanner = RecordingScanner()
    client = TestClient(app)

    response = client.post(
        "/accounts/scan",
        data={
            "username": "target_user",
            "return_sort": "last_tweet_at",
            "return_direction": "desc",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert app.state.scanner.calls == [
        {"force": True, "limit_accounts": ["target_user"]},
    ]


def test_single_account_scan_form_forces_limited_scan(tmp_path):
    app = make_app(tmp_path, follow=["target_user"])
    app.state.scanner = RecordingScanner()
    client = TestClient(app)

    response = client.post(
        "/accounts/scan",
        data={"username": "target_user"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    assert app.state.scanner.calls == [
        {"force": True, "limit_accounts": ["target_user"]},
    ]


def test_mark_archived_stays_on_new_page(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    url = "https://www.youtube.com/watch?v=staynew"
    app.state.db.save_youtube(
        YoutubeMetadata(
            url=url,
            video_id="staynew",
            title="Stay New",
            channel_id=None,
            channel_name=None,
            start_at=utcnow(),
            media_type=None,
            status="public",
            thumbnail_url=None,
        ),
        None,
    )

    response = client.post(
        "/videos/state",
        data={"state": "archived", "return_state": "new", "urls": [url]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/videos?state=new"
    assert app.state.db.count_videos("new") == 0
    assert app.state.db.count_videos("archived") == 1


def test_video_counts_api(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    app.state.db.save_youtube(
        YoutubeMetadata(
            url="https://www.youtube.com/watch?v=countme",
            video_id="countme",
            title="Count Me",
            channel_id=None,
            channel_name=None,
            start_at=utcnow(),
            media_type=None,
            status="public",
            thumbnail_url=None,
        ),
        None,
    )

    response = client.get("/api/videos/counts")

    assert response.status_code == 200
    assert response.json() == {"new": 1, "archived": 0}


def test_new_page_renders_archive_this_page_and_no_checkboxes(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    for index in range(2):
        app.state.db.save_youtube(
            YoutubeMetadata(
                url=f"https://www.youtube.com/watch?v=vid{index}",
                video_id=f"vid{index}",
                title=f"Video {index}",
                channel_id=None,
                channel_name=None,
                start_at=utcnow(),
                media_type=None,
                status="public",
                thumbnail_url=None,
            ),
            None,
        )

    response = client.get("/videos?state=new")

    assert response.status_code == 200
    assert "Archive this page" in response.text
    assert "Archive all 2 finds" in response.text
    assert "Select all" not in response.text
    assert "Mark archived" not in response.text
    assert '<input type="checkbox" name="urls"' not in response.text
    assert '<input type="hidden" name="urls"' in response.text


def test_archived_page_still_renders_mark_new_and_checkboxes(tmp_path):
    app = make_app(tmp_path)
    client = TestClient(app)
    url = "https://www.youtube.com/watch?v=archivedvid"
    app.state.db.save_youtube(
        YoutubeMetadata(
            url=url,
            video_id="archivedvid",
            title="Archived Video",
            channel_id=None,
            channel_name=None,
            start_at=utcnow(),
            media_type=None,
            status="public",
            thumbnail_url=None,
        ),
        None,
    )
    app.state.library.update_state([url], "archived")

    response = client.get("/videos?state=archived")

    assert response.status_code == 200
    assert "Mark new" in response.text
    assert 'class="video-list"' in response.text
    assert 'class="thumb"' not in response.text
    assert "No cover" not in response.text
    assert "Archived Video" in response.text
    assert '<input type="checkbox" name="urls"' in response.text
    assert "Archive this page" not in response.text
    assert "Archive all" not in response.text


def add_video(app, video_id):
    item = YoutubeMetadata(
        url=f"https://www.youtube.com/watch?v={video_id}",
        video_id=video_id,
        title=f"Video {video_id}",
        channel_id=None,
        channel_name="Channel",
        start_at=utcnow(),
        media_type=None,
        status="public",
        thumbnail_url=f"https://example.com/{video_id}.jpg",
    )
    path = app.state.library.thumbnails.directory / f"{video_id}.jpg"
    path.write_bytes(b"original")
    app.state.db.save_youtube(item, f"static/thumbnails/{path.name}")
    return item, path


@pytest.mark.parametrize("action", ["single", "bulk", "page", "all"])
def test_archive_removes_only_selected_thumbnails(tmp_path, action):
    app = make_app(tmp_path)
    client = TestClient(app)
    first, first_file = add_video(app, "first")
    second, second_file = add_video(app, "second")
    _, third_file = add_video(app, "third")
    urls = [first.url, second.url]
    if action == "single":
        response = client.patch(f"/api/videos/{quote(first.url, safe='')}/state", json={"state": "archived"})
        assert response.json() == {"updated": 1}
    elif action == "bulk":
        response = client.patch("/api/videos/state", json={"state": "archived", "urls": urls})
        assert response.json() == {"updated": 2}
    elif action == "page":
        response = client.post("/videos/state", data={"urls": urls, "state": "archived"})
        assert response.status_code == 200
    else:
        response = client.post("/videos/archive-all")
        assert response.status_code == 200

    assert not first_file.exists()
    assert second_file.exists() == (action == "single")
    assert third_file.exists() == (action != "all")
    rows = client.get("/api/videos?state=archived").json()
    assert len(rows) == {"single": 1, "bulk": 2, "page": 2, "all": 3}[action]
    assert all(row["thumbnail_path"] is None for row in rows)
    assert all(row["thumbnail_path"] for row in app.state.db.list_videos("new"))


@pytest.mark.parametrize("failure", [None, "metadata", "download"])
def test_mark_new_restores_cover_when_available(tmp_path, monkeypatch, failure):
    app = make_app(tmp_path)
    item, path = add_video(app, "restore")
    path.unlink()
    app.state.library.update_state([item.url], "archived")

    def fetch(url):
        assert url == item.url
        if failure == "metadata":
            raise RuntimeError("video unavailable")
        return item

    def get(url, timeout):
        assert url == item.thumbnail_url
        return httpx.Response(404 if failure else 200, content=b"restored", request=httpx.Request("GET", url))

    monkeypatch.setattr(app.state.library.youtube, "fetch_metadata", fetch)
    monkeypatch.setattr(httpx, "get", get)
    response = TestClient(app).post("/videos/state", data={"state": "new", "urls": [item.url]})
    assert response.status_code == 200
    row = app.state.db.list_videos("new")[0]
    if failure:
        assert not path.exists()
        assert row["thumbnail_path"] is None
        assert "No cover" in response.text
    else:
        assert path.read_bytes() == b"restored"
        assert row["thumbnail_path"] == "static/thumbnails/restore.jpg"


def test_scan_does_not_restore_archived_thumbnail(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    item, path = add_video(app, "race")
    path.unlink()
    library = app.state.library

    def archive_during_request(url, timeout):
        library.update_state([item.url], "archived")
        return httpx.Response(200, content=b"late", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", archive_during_request)
    library.save_video(item)
    assert not path.exists()
    monkeypatch.setattr(library.thumbnails, "download", lambda *_: pytest.fail("archived download"))
    library.save_video(item)
    assert app.state.db.list_videos("archived")[0]["thumbnail_path"] is None
    assert not path.exists()


def test_archive_commits_before_failed_delete(tmp_path, monkeypatch, caplog):
    app = make_app(tmp_path)
    item, _ = add_video(app, "failed")

    def fail_remove(video_id):
        assert app.state.db.list_videos("archived")[0]["thumbnail_path"] is None
        raise PermissionError("cannot unlink")

    monkeypatch.setattr(app.state.library.thumbnails, "remove", fail_remove)
    assert app.state.library.update_state([item.url], "archived") == 1
    assert "cannot delete thumbnail" in caplog.text
