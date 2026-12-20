# Garmin Fetcher: backend

Python / FastAPI service that syncs your Garmin Connect data into SQLite through
Garmin's official **Personal API**, serves dashboards over REST and exposes the
coach tools over MCP. Everything runs in Docker, and nothing is installed on the host.

## Auth: Personal API key

1. Create a key at <https://connect.garmin.com/app/settings/personalApiToken>
   (pick the longest lifetime, one year). Garmin shows it once.
2. Put it in `backend/.env` for dev, or in the host environment for prod:

   ```
   GARMIN_PERSONAL_API_KEY=...
   ```

The client (`app/garmin.py`) exchanges the key for a 24 h access token as
needed. There is no password, MFA or token volume. Garmin emails about a week
before the key expires. Until it is replaced, the nightly sync logs one clear
error and skips the run, and `GET /api/garmin/status` returns 401 with the fix.

To see what the API returns for your account, run
`python -m scripts.probe_personal_api`. It writes redacted payloads to
`data/personal_api_probe/`.

## Sync

The in-app scheduler runs every domain daily at 04:00: workouts first, then
sleep, daily health, body composition and longevity. An empty table is
backfilled in full. Manual runs:

```bash
docker compose -f docker-compose.dev.yml run --rm backend python -m app.sync backfill-all
```

What comes from where:

| Domain | Personal API source | Notes |
|---|---|---|
| Workouts | activity list (paged) | 30-day re-sync window catches later edits. Strength exercises (sets, reps, max weight) go to `workout_exercises` |
| Sleep | sleep, HRV and body-battery ranges (31-day chunks) | Training readiness and status are not in the Personal API: kept for old rows, NULL from Dec 2026 |
| Daily health | daily summary, per day | Steps, resting HR, stress, SpO2, respiration, intensity minutes |
| Body composition | weight range | Keyed on measurement time (`measured_at_ms`) |
| Longevity | VO2max range, fitness age | `training_load` = **our** acute load: 7-day sum of per-activity training load |

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Liveness check |
| GET | `/api/garmin/status` | Is the Personal API key still accepted? |
| GET | `/api/metrics/{name}` | Trend series for the dashboards |
| GET | `/api/workouts/daily` | Daily workout rollup for the dashboards |
| — | `/mcp` | Coach tools (bearer-protected) |

Interactive API docs: http://localhost:8000/docs
