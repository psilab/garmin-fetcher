"""PersonalApiClient against a mocked Garmin (httpx.MockTransport)."""

from datetime import date

import httpx
import pytest

from app import garmin
from app.garmin import (
    ACTIVITY_PAGE_SIZE,
    TOKEN_PATH,
    GarminApiError,
    NotAuthenticated,
    PersonalApiClient,
    chunked,
)


class FakeGarmin:
    """Routes requests to handlers and records them. ``token_status`` controls
    the key exchange; ``handler(request)`` answers every other GET."""

    def __init__(self, handler, token_status=200):
        self.handler = handler
        self.token_status = token_status
        self.tokens_issued = 0
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == TOKEN_PATH:
            assert request.headers["Authorization"] == "ApiKey secret-key"
            if self.token_status != 200:
                return httpx.Response(self.token_status, text="")
            self.tokens_issued += 1
            return httpx.Response(200, text=f"token-{self.tokens_issued}")
        return self.handler(request)

    def client(self) -> PersonalApiClient:
        http = httpx.Client(base_url=garmin.BASE_URL, transport=httpx.MockTransport(self))
        return PersonalApiClient("secret-key", http=http, sleep=lambda s: None)


def _ok(payload):
    return lambda request: httpx.Response(200, json=payload)


def test_token_is_exchanged_once_and_sent_as_bearer():
    fake = FakeGarmin(_ok({"calendarDate": "2026-12-18"}))
    client = fake.client()

    client.daily_summary("2026-12-18")
    client.daily_summary("2026-12-19")

    gets = [r for r in fake.requests if r.url.path != TOKEN_PATH]
    assert fake.tokens_issued == 1
    assert all(r.headers["Authorization"] == "Bearer token-1" for r in gets)
    assert gets[0].url.params["calendarDate"] == "2026-12-18"


def test_a_401_re_exchanges_the_key_once_and_retries():
    seen = []

    def handler(request):
        seen.append(request.headers["Authorization"])
        return httpx.Response(401) if len(seen) == 1 else httpx.Response(200, json={"ok": True})

    fake = FakeGarmin(handler)

    assert fake.client().user_settings() == {"ok": True}
    assert seen == ["Bearer token-1", "Bearer token-2"]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_rejected_key_raises_not_authenticated_with_the_fix(status):
    fake = FakeGarmin(_ok({}), token_status=status)

    with pytest.raises(NotAuthenticated, match="personalApiToken"):
        fake.client().check_auth()


def test_missing_key_raises_not_authenticated(monkeypatch):
    monkeypatch.delenv("GARMIN_PERSONAL_API_KEY", raising=False)

    with pytest.raises(NotAuthenticated, match="GARMIN_PERSONAL_API_KEY"):
        garmin.get_client()


def test_429_waits_and_retries():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) < 3:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(200, json=[])

    assert FakeGarmin(handler).client().sleep_range("2026-12-01", "2026-12-02") == []
    assert len(calls) == 3


def test_204_and_empty_body_mean_no_data():
    assert FakeGarmin(lambda r: httpx.Response(204)).client().fitness_age("2019-01-01") is None
    assert FakeGarmin(lambda r: httpx.Response(200, content=b"")).client().hrv_range("2019-01-01", "2019-01-02") == []


def test_other_errors_raise_garmin_api_error():
    with pytest.raises(GarminApiError, match="500"):
        FakeGarmin(lambda r: httpx.Response(500, text="boom")).client().daily_summary("2026-12-18")


def test_activities_pages_until_a_short_page():
    def handler(request):
        offset = int(request.url.params["start"])
        size = ACTIVITY_PAGE_SIZE if offset < 2 * ACTIVITY_PAGE_SIZE else 3
        return httpx.Response(200, json=[{"activityId": offset + i} for i in range(size)])

    fake = FakeGarmin(handler)

    acts = fake.client().activities("2021-01-01", "2026-12-19")

    assert len(acts) == 2 * ACTIVITY_PAGE_SIZE + 3
    pages = [r for r in fake.requests if r.url.path != TOKEN_PATH]
    assert [r.url.params["start"] for r in pages] == ["0", "100", "200"]
    assert pages[0].url.params["startDate"] == "2021-01-01"


def test_fit_download_sends_wildcard_accept():
    fake = FakeGarmin(lambda r: httpx.Response(200, content=b"PK\x03\x04", headers={"content-type": "application/x-zip-compressed"}))

    assert fake.client().activity_fit(42) == b"PK\x03\x04"
    assert fake.requests[-1].headers["Accept"] == "*/*"


def test_unwraps_range_payloads():
    fake = FakeGarmin(_ok({"hrvSummaries": [{"calendarDate": "2026-12-18"}], "userProfilePk": 1}))

    assert fake.client().hrv_range("2026-12-18", "2026-12-18") == [{"calendarDate": "2026-12-18"}]


def test_chunked_covers_the_span_inclusively():
    assert list(chunked(date(2026, 1, 1), date(2026, 3, 1), days=31)) == [
        (date(2026, 1, 1), date(2026, 1, 31)),
        (date(2026, 2, 1), date(2026, 3, 1)),
    ]
    assert list(chunked(date(2026, 1, 2), date(2026, 1, 1))) == []
