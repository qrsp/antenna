import asyncio
from types import SimpleNamespace

import pytest

from antenna.config import TwitterConfig
from antenna.services.twitter_service import TwitterService


class FakeTwitterService(TwitterService):
    def __init__(self, total):
        super().__init__(TwitterConfig())
        self.total = total
        self.closed = False

    def _create_app(self):
        total = self.total
        service = self

        class FakeApp:
            def iter_tweets(self, username, pages=50, wait_time=0):
                page_size = 20

                class FakeGenerator:
                    def __init__(self):
                        self.next_start = total

                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        if self.next_start <= 0:
                            raise StopAsyncIteration
                        start = self.next_start
                        self.next_start -= page_size
                        page = [
                            SimpleNamespace(
                                id=str(index),
                                created_at="2026-06-14T00:00:00+00:00",
                                urls=[],
                            )
                            for index in range(start, max(start - page_size, 0), -1)
                        ]
                        return object(), page

                    async def aclose(self):
                        service.closed = True

                return FakeGenerator()

        return FakeApp()


def test_fetch_tweets_stops_at_max_tweets_for_new_account():
    service = FakeTwitterService(total=150)

    tweets = service.fetch_tweets("new_account", max_tweets=100)

    assert len(tweets) == 100
    assert tweets[0].status_id == "150"
    assert tweets[-1].status_id == "51"
    assert service.closed is True


def test_fetch_tweets_without_max_tweets_keeps_all_newer_than_cutoff():
    service = FakeTwitterService(total=150)

    tweets = service.fetch_tweets("known_account", since_status_id="140")

    assert [tweet.status_id for tweet in tweets] == [str(index) for index in range(150, 140, -1)]


@pytest.mark.parametrize("home_result", ["usable", "missing_bundle", "request_error"])
def test_tweety_home_html_patch_uses_first_usable_page(monkeypatch, home_result):
    from tweety.http import Request

    original_get_home_html = Request.get_home_html

    async def fallback_get_home_html(self):
        raise AssertionError("Tweety's fallback ran despite a usable page")

    class FakeSession:
        def __init__(self):
            self.calls = []
            self.cookies = {"existing": "cookie"}

        async def request(self, **kwargs):
            self.calls.append({**kwargs, "cookies": dict(self.cookies)})
            if kwargs["url"] == "https://x.com/home":
                if home_result == "request_error":
                    raise RuntimeError("request failed")
                if home_result == "missing_bundle":
                    return SimpleNamespace(status_code=200, content=b'<script type="module"></script>')
            html = """
            <html>
              <head><meta name="twitter-site-verification" content="abc"></head>
              <body>
                <svg id="loading-x-anim-0"></svg>
                <script>0:"ondemand.s",0:"abc"</script>
              </body>
            </html>
            """
            return SimpleNamespace(status_code=200, content=html.encode())

    class FakeRequest:
        def __init__(self):
            self._session = FakeSession()

        def _get_request_headers(self):
            return {"authorization": "Bearer token", "x-test": "1"}

    TwitterService._tweety_patch_applied = False
    monkeypatch.setattr(Request, "get_home_html", fallback_get_home_html)
    try:
        TwitterService(TwitterConfig(cookies="auth_token=secret; ct0=value=with=equals"))._patch_tweety_home_html()
        request = FakeRequest()

        home_page = asyncio.run(Request.get_home_html(request))

        assert home_page.select_one("[name='twitter-site-verification']")
        expected_calls = [
            {
                "method": "GET",
                "url": "https://x.com/home",
                "headers": {"x-test": "1"},
                "cookies": {"auth_token": "secret", "ct0": "value=with=equals"},
            }
        ]
        if home_result != "usable":
            expected_calls.append(
                {
                    "method": "GET",
                    "url": "https://x.com/i/jf/",
                    "headers": {"x-test": "1"},
                    "cookies": {"existing": "cookie"},
                }
            )
        assert request._session.calls == expected_calls
        assert request._session.cookies == {"existing": "cookie"}
    finally:
        monkeypatch.setattr(Request, "get_home_html", original_get_home_html)
        TwitterService._tweety_patch_applied = False


def test_tweety_home_html_patch_restores_cookies_before_fallback(monkeypatch):
    from tweety.http import Request

    original_get_home_html = Request.get_home_html
    fallback_result = object()

    async def fallback_get_home_html(self):
        assert self._session.cookies == {"existing": "cookie"}
        assert self._session.urls == ["https://x.com/home", "https://x.com/i/jf/"]
        return fallback_result

    class FakeSession:
        def __init__(self):
            self.cookies = {"existing": "cookie"}
            self.urls = []

        async def request(self, **kwargs):
            self.urls.append(kwargs["url"])
            return SimpleNamespace(status_code=200, content=b"<html></html>")

    class FakeRequest:
        def __init__(self):
            self._session = FakeSession()

        def _get_request_headers(self):
            return {"authorization": "Bearer token"}

    TwitterService._tweety_patch_applied = False
    monkeypatch.setattr(Request, "get_home_html", fallback_get_home_html)
    try:
        TwitterService(TwitterConfig(cookies="auth_token=secret"))._patch_tweety_home_html()
        request = FakeRequest()

        result = asyncio.run(Request.get_home_html(request))

        assert result is fallback_result
        assert request._session.cookies == {"existing": "cookie"}
    finally:
        monkeypatch.setattr(Request, "get_home_html", original_get_home_html)
        TwitterService._tweety_patch_applied = False


def test_tweety_home_html_patch_restores_cookies_after_request_error(monkeypatch):
    from tweety.http import Request

    original_get_home_html = Request.get_home_html
    fallback_result = object()

    async def fallback_get_home_html(self):
        assert self._session.cookies == {"existing": "cookie"}
        return fallback_result

    class FakeSession:
        def __init__(self):
            self.cookies = {"existing": "cookie"}

        async def request(self, **kwargs):
            raise RuntimeError("request failed")

    class FakeRequest:
        def __init__(self):
            self._session = FakeSession()

        def _get_request_headers(self):
            return {"authorization": "Bearer token"}

    TwitterService._tweety_patch_applied = False
    monkeypatch.setattr(Request, "get_home_html", fallback_get_home_html)
    try:
        TwitterService(TwitterConfig(cookies="auth_token=secret"))._patch_tweety_home_html()
        request = FakeRequest()

        result = asyncio.run(Request.get_home_html(request))

        assert result is fallback_result
        assert request._session.cookies == {"existing": "cookie"}
    finally:
        monkeypatch.setattr(Request, "get_home_html", original_get_home_html)
        TwitterService._tweety_patch_applied = False
