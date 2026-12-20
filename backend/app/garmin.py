"""Client for Garmin's official Personal API.

Auth (Garmin's Personal API FAQ): the user creates a Personal API key in
Garmin Connect (https://connect.garmin.com/app/settings/personalApiToken) and
picks its lifetime: 30, 90 or 180 days, or one year. We exchange the key
for an access token that lives 24 h, with no refresh token, and then send
``Authorization: Bearer`` to ``personal.connectapi.garmin.com``. There is no
password, MFA or token store here: the key is the only secret
(``GARMIN_PERSONAL_API_KEY``).

Every method returns the parsed JSON payload, or ``None`` for an empty
response (204, or a 200 with an empty body). The shapes are documented in the
Personal API Swagger and pinned by the fixtures in ``tests/fixtures/``.

Range limits found against the live API (2026-12-20). Callers chunk below them:
sleep and body-battery ranges fail with 400 past ~31-59 days, so we request
31 days at a time. HRV and weight ranges accepted 366 days.
"""

from __future__ import annotations

import os
import time
from datetime import date, timedelta

import httpx

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
KEY_SETTINGS_URL = "https://connect.garmin.com/app/settings/personalApiToken"

# Re-exchange the key a little before the 24 h token runs out.
_TOKEN_TTL_S = 23 * 3600
# Range endpoints that reject long spans: request at most this many days per call.
RANGE_CHUNK_DAYS = 31
# Activity list page size (the API accepted 200 and failed at 500).
ACTIVITY_PAGE_SIZE = 100
_MAX_RATE_LIMIT_RETRIES = 3


class NotAuthenticated(RuntimeError):
    """The Personal API key is missing, expired or revoked."""


class GarminApiError(RuntimeError):
    """Garmin answered with an unexpected HTTP status."""


def chunked(start: date, end: date, days: int = RANGE_CHUNK_DAYS):
    """Yield inclusive ``(chunk_start, chunk_end)`` pairs covering ``[start, end]``."""
    cur = start
    while cur <= end:
        chunk_end = min(cur + timedelta(days=days - 1), end)
        yield cur, chunk_end
        cur = chunk_end + timedelta(days=1)


class PersonalApiClient:
    def __init__(self, api_key: str, http: httpx.Client | None = None, sleep=time.sleep):
        if not api_key:
            raise NotAuthenticated(_missing_key_message())
        self._key = api_key
        self._http = http or httpx.Client(base_url=BASE_URL, timeout=60)
        self._sleep = sleep
        self._token: str | None = None
        self._token_expires = 0.0

    # --- auth -------------------------------------------------------------

    def _fetch_token(self) -> str:
        resp = self._http.post(TOKEN_PATH, headers={"Authorization": f"ApiKey {self._key}"})
        if resp.status_code in (400, 401, 403):
            raise NotAuthenticated(
                f"Garmin rejected the Personal API key (HTTP {resp.status_code}). It has probably "
                f"expired or been deleted: create a new one at {KEY_SETTINGS_URL} and put it in "
                "GARMIN_PERSONAL_API_KEY."
            )
        if resp.status_code != 200:
            raise GarminApiError(f"token exchange failed: HTTP {resp.status_code} {resp.text[:200]}")
        # Garmin answers with the bare token as text; tolerate a JSON wrapper too.
        body = resp.text.strip()
        if body.startswith("{"):
            data = resp.json()
            body = data.get("access_token") or data.get("accessToken") or data.get("token") or ""
        if not body:
            raise GarminApiError("token exchange returned an empty token")
        return body

    def _bearer(self, force: bool = False) -> str:
        if force or self._token is None or time.monotonic() >= self._token_expires:
            self._token = self._fetch_token()
            self._token_expires = time.monotonic() + _TOKEN_TTL_S
        return self._token

    def check_auth(self) -> None:
        """Exchange the key now; raises ``NotAuthenticated`` if it is no longer valid."""
        self._bearer(force=True)

    # --- transport ----------------------------------------------------------

    def _get(self, path: str, params: dict | None = None, accept: str = "application/json"):
        refreshed = False
        rate_limited = 0
        while True:
            resp = self._http.get(
                path,
                params=params,
                headers={"Authorization": f"Bearer {self._bearer()}", "Accept": accept},
            )
            if resp.status_code == 401 and not refreshed:
                self._bearer(force=True)  # token revoked or expired early
                refreshed = True
                continue
            if resp.status_code == 429 and rate_limited < _MAX_RATE_LIMIT_RETRIES:
                rate_limited += 1
                self._sleep(_retry_after(resp, default=10 * rate_limited))
                continue
            break
        if resp.status_code == 204 or (resp.status_code == 200 and not resp.content):
            return None
        if resp.status_code != 200:
            raise GarminApiError(f"GET {path} -> HTTP {resp.status_code} {resp.text[:200]}")
        if accept != "application/json":
            return resp.content
        return resp.json()

    # --- endpoints ----------------------------------------------------------

    def user_settings(self) -> dict | None:
        return self._get("/userprofile-service/userprofile/settings")

    def daily_summary(self, cdate: str) -> dict | None:
        """Flat per-day summary: steps, resting HR, stress, SpO2, respiration,
        intensity minutes, body battery high/low."""
        return self._get("/usersummary-service/usersummary/daily", {"calendarDate": cdate})

    def sleep_range(self, start: str, end: str) -> list:
        """Per-night sleep summaries, at most ``RANGE_CHUNK_DAYS`` days per call."""
        return self._get(
            "/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": start, "endDate": end}
        ) or []

    def hrv_range(self, start: str, end: str) -> list:
        payload = self._get(f"/hrv-service/hrv/daily/{start}/{end}") or {}
        return payload.get("hrvSummaries") or []

    def body_battery_range(self, start: str, end: str) -> list:
        """Per-day body-battery reports, at most ``RANGE_CHUNK_DAYS`` days per call."""
        return self._get(
            "/wellness-service/wellness/bodyBattery/reports/daily",
            {"startDate": start, "endDate": end},
        ) or []

    def weight_range(self, start: str, end: str) -> dict:
        return self._get(
            f"/weight-service/weight/range/{start}/{end}", {"includeAll": "true"}
        ) or {}

    def max_metrics_range(self, start: str, end: str) -> list:
        """VO2max readings: only the days the watch recalculated one."""
        return self._get(f"/metrics-service/metrics/maxmet/daily/{start}/{end}") or []

    def fitness_age(self, cdate: str) -> dict | None:
        return self._get(f"/fitnessage-service/fitnessage/v2/{cdate}")

    def activities(self, start: str, end: str) -> list:
        """Every activity whose start falls in ``[start, end]``, newest first.

        Pages through the list endpoint. Each item carries the summary fields,
        ``activityTrainingLoad`` and, for strength sessions,
        ``summarizedExerciseSets``.
        """
        out: list = []
        offset = 0
        while True:
            page = self._get(
                "/activitylist-service/activities/search/activities",
                {"start": offset, "limit": ACTIVITY_PAGE_SIZE, "startDate": start, "endDate": end},
            ) or []
            out.extend(page)
            if len(page) < ACTIVITY_PAGE_SIZE:
                return out
            offset += ACTIVITY_PAGE_SIZE

    def activity_fit(self, activity_id: int) -> bytes | None:
        """The original upload as a zip holding the .FIT file. Garmin answers
        406 to any Accept value other than ``*/*``."""
        return self._get(f"/download-service/files/activity/{activity_id}", accept="*/*")


def _retry_after(resp: httpx.Response, default: float) -> float:
    try:
        return min(float(resp.headers.get("Retry-After", default)), 120.0)
    except ValueError:
        return default


def _missing_key_message() -> str:
    return (
        "GARMIN_PERSONAL_API_KEY is not set. Create a Personal API key at "
        f"{KEY_SETTINGS_URL} and add it to the backend environment."
    )


def get_client() -> PersonalApiClient:
    """Return a client for the key in ``GARMIN_PERSONAL_API_KEY``.

    Raises ``NotAuthenticated`` if the key is not set. A key that Garmin has
    expired or revoked raises ``NotAuthenticated`` on first use.
    """
    return PersonalApiClient(os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip())
