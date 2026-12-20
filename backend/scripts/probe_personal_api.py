"""Probe Garmin's official Personal API with a real key (migration discovery).

Answers one question before we move the sync off the unofficial SSO client:
which endpoints answer for this account, and do their payloads carry the fields
our sync maps today (resting HR, sleep score, HRV, SpO2, respiration, VO2max,
weight, per-activity training load, strength sets)?

Auth (per Garmin's Personal API FAQ): POST the key as ``Authorization: ApiKey``
to the token endpoint, get a 24 h access token (no refresh token), then call
``https://personal.connectapi.garmin.com`` with ``Authorization: Bearer``.

The key is read from ``GARMIN_PERSONAL_API_KEY`` (``backend/.env``, which the dev
compose loads). Neither the key nor the token is ever printed or written.

Run:

    docker compose -f docker-compose.dev.yml run --rm backend \
        python -m scripts.probe_personal_api [--date 2026-12-19] [--days 7]

Redacted payloads go to ``backend/data/personal_api_probe/`` (gitignored).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

import httpx


# Account-identifying keys stripped before a payload is written to disk.
PII_KEYS = {
    "userProfilePK", "userProfilePk", "userProfileId", "userProfileNumber", "ownerId",
    "ownerDisplayName", "ownerFullName", "ownerProfileImageUrlSmall", "ownerProfileImageUrlMedium",
    "ownerProfileImageUrlLarge", "email", "userName", "displayName", "displayname", "fullName",
    "fullname", "profileId", "userDailySummaryId", "deviceId", "uuid", "profileImageUrlLarge", "profileImageUrlMedium", "profileImageUrlSmall",
}


def redact(obj):
    """Recursively strip account-identifying keys from a payload."""
    if isinstance(obj, dict):
        return {k: redact(v) for k, v in obj.items() if k not in PII_KEYS}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj

BASE = "https://personal.connectapi.garmin.com"
TOKEN_URL = f"{BASE}/personalapitoken-service/personal-api/personal-api-key/token"
OUT_DIR = Path(__file__).resolve().parent.parent / "data" / "personal_api_probe"

# Fields the current sync maps (or the migration would need). A probe "finds" a
# field when the key appears anywhere in the payload with a non-null value.
WATCH = {
    "daily_summary": ["restingHeartRate", "totalSteps", "averageStressLevel", "averageSpo2",
                      "lowestSpo2", "avgWakingRespirationValue", "bodyBatteryHighestValue"],
    "daily_summaries_range": ["restingHeartRate", "totalSteps", "averageStressLevel"],
    "sleep_day": ["sleepTimeSeconds", "sleepScores", "averageSpO2Value", "lowestSpO2Value",
                  "averageRespirationValue", "avgOvernightHrv", "restingHeartRate"],
    "sleep_range": ["sleepTimeSeconds", "sleepScores"],
    "hrv_day": ["hrvSummary", "weeklyAvg", "lastNightAvg", "status"],
    "hrv_range": ["hrvSummaries", "lastNightAvg"],
    "body_battery": ["bodyBatteryHighestValue", "bodyBatteryLowestValue", "charged", "drained"],
    "stress_range": ["stress", "overallStressLevel"],
    "steps_range": ["totalSteps"],
    "weight_range": ["weight", "bodyFat", "muscleMass", "bmi"],
    "maxmet_range": ["vo2MaxPreciseValue", "vo2MaxValue", "fitnessAge"],
    "fitness_age": ["fitnessAge", "chronologicalAge"],
    "activities": ["activityId", "activityType", "activityTrainingLoad", "averageHR",
                   "aerobicTrainingEffect", "summarizedExerciseSets", "lastUpdated"],
    "activity_detail": ["activityTrainingLoad", "summarizedExerciseSets", "lastUpdated"],
    "strength_detail": ["summarizedExerciseSets", "totalExerciseReps", "activeSets"],
    "strength_workouts": ["exerciseName", "exerciseWeightValue"],
}


def find_values(obj, key):
    """All non-null values stored under ``key`` anywhere in ``obj``."""
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == key and v is not None:
                found.append(v)
            found.extend(find_values(v, key))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(find_values(v, key))
    return found


def shape(payload) -> str:
    if isinstance(payload, list):
        return f"list[{len(payload)}]"
    if isinstance(payload, dict):
        return f"dict({len(payload)} keys)"
    return type(payload).__name__


def get_token(key: str) -> str:
    resp = httpx.post(TOKEN_URL, headers={"Authorization": f"ApiKey {key}"}, timeout=30)
    if resp.status_code != 200:
        # The body is an error message, never a token, so it is safe to show.
        sys.exit(f"Token exchange failed: HTTP {resp.status_code} {resp.text[:300]}")
    try:
        body = resp.json()
    except ValueError:
        body = resp.text.strip()
    if isinstance(body, dict):
        for k in ("access_token", "accessToken", "token"):
            if body.get(k):
                print(f"Token OK (response keys: {sorted(body)})")
                return body[k]
        sys.exit(f"Token response has no recognised token field; keys: {sorted(body)}")
    if isinstance(body, str) and body:
        print("Token OK (plain-text response)")
        return body
    sys.exit("Token response was empty")


def probe(client: httpx.Client, name: str, path: str, params: dict | None = None, accept: str | None = None):
    t0 = time.monotonic()
    try:
        resp = client.get(path, params=params, headers={"Accept": accept} if accept else None)
    except httpx.HTTPError as exc:
        print(f"  {name:<22} ERROR {exc!r}")
        return None
    ms = int((time.monotonic() - t0) * 1000)
    limits = {k: v for k, v in resp.headers.items() if "ratelimit" in k.lower() or k.lower() == "retry-after"}
    if resp.status_code != 200:
        print(f"  {name:<22} HTTP {resp.status_code} {ms}ms {resp.text[:150]!r} {limits or ''}")
        return None
    if not resp.content:
        print(f"  {name:<22} 200 {ms}ms (empty body)")
        return None
    ctype = resp.headers.get("content-type", "")
    if "json" not in ctype:
        print(f"  {name:<22} 200 {ms}ms {ctype} {len(resp.content)} bytes")
        return resp.content
    payload = resp.json()
    (OUT_DIR / f"{name}.json").write_text(json.dumps(redact(payload), indent=1, default=str))
    report = []
    for field in WATCH.get(name, []):
        vals = find_values(payload, field)
        report.append(f"{field}={'✓' if vals else '✗'}")
    print(f"  {name:<22} 200 {ms}ms {shape(payload):<16} {' '.join(report)} {limits or ''}")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    yesterday = dt.date.today() - dt.timedelta(days=1)
    parser.add_argument("--date", default=yesterday.isoformat(), help="day to probe (default: yesterday)")
    parser.add_argument("--days", type=int, default=7, help="range length for range endpoints")
    args = parser.parse_args()

    key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if not key:
        sys.exit("GARMIN_PERSONAL_API_KEY is not set (add it to backend/.env)")

    day = dt.date.fromisoformat(args.date)
    start = (day - dt.timedelta(days=args.days - 1)).isoformat()
    d = day.isoformat()
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    token = get_token(key)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    print(f"Probing {BASE} for {d} (ranges {start}..{d})\n")

    with httpx.Client(base_url=BASE, headers=headers, timeout=60) as c:
        probe(c, "user_settings", "/userprofile-service/userprofile/settings")
        probe(c, "daily_summary", "/usersummary-service/usersummary/daily", {"calendarDate": d})
        probe(c, "daily_summaries_range", "/usersummary-service/v2/dailysummaries", {"startDate": start, "endDate": d})
        probe(c, "sleep_day", "/sleep-service/sleep/dailySleep", {"date": d})
        probe(c, "sleep_range", "/sleep-service/sleep/dailySleepSummariesByDate", {"startDate": start, "endDate": d})
        probe(c, "hrv_day", f"/hrv-service/hrv/{d}")
        probe(c, "hrv_range", f"/hrv-service/hrv/daily/{start}/{d}")
        probe(c, "body_battery", "/wellness-service/wellness/bodyBattery/reports/daily", {"startDate": start, "endDate": d})
        probe(c, "heart_rate_day", "/wellness-service/wellness/dailyHeartRate", {"date": d})
        probe(c, "stress_range", f"/usersummary-service/stats/stress/daily/{start}/{d}")
        probe(c, "steps_range", f"/usersummary-service/stats/steps/daily/{start}/{d}")
        probe(c, "weight_range", f"/weight-service/weight/range/{start}/{d}", {"includeAll": "true"})
        probe(c, "maxmet_range", f"/metrics-service/metrics/maxmet/daily/{start}/{d}")
        probe(c, "fitness_age", f"/fitnessage-service/fitnessage/v2/{d}")

        acts = probe(c, "activities", "/activitylist-service/activities/search/activities", {"start": 0, "limit": 50})
        acts = acts if isinstance(acts, list) else []
        if acts:
            latest = acts[0]["activityId"]
            probe(c, "activity_detail", f"/activity-service/activity/{latest}")
            # Only Accept: */* works; application/json, octet-stream and zip all get 406.
            fit = probe(c, "activity_fit", f"/download-service/files/activity/{latest}", accept="*/*")
            if isinstance(fit, bytes):
                (OUT_DIR / f"activity_{latest}.zip").write_bytes(fit)
        strength = next((a for a in acts if "strength" in ((a.get("activityType") or {}).get("typeKey") or "")), None)
        if strength:
            sid = strength["activityId"]
            print(f"\n  strength activity: {sid} ({strength.get('startTimeLocal')})")
            probe(c, "strength_detail", f"/activity-service/activity/{sid}")
            probe(c, "strength_workouts", f"/activity-service/activity/{sid}/workouts")
        else:
            print("\n  no strength activity among the last 50")

        # Missing from the Swagger: confirm they really are closed for a personal token.
        print("\nNot in the Swagger (expect 401/403/404):")
        probe(c, "x_training_readiness", f"/metrics-service/metrics/trainingreadiness/{d}")
        probe(c, "x_training_status", f"/metrics-service/metrics/trainingstatus/aggregated/{d}")
        probe(c, "x_spo2", f"/wellness-service/wellness/daily/spo2/{d}")
        probe(c, "x_respiration", f"/wellness-service/wellness/daily/respiration/{d}")
        if strength:
            probe(c, "x_exercise_sets", f"/activity-service/activity/{strength['activityId']}/exerciseSets")

    print(f"\nRedacted payloads: {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
