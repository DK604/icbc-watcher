# ICBC road test watcher

Checks every Surrey + Richmond ICBC location every ~2 minutes (a self-restarting GitHub Actions job that loops ~5.5h, with an hourly cron as backup) for road-test openings on `TARGET_DATES` and pushes an alert to your phone via ntfy. Optional auto-book (`AUTO_BOOK=true` + Gmail app password to read ICBC's emailed code).

Secrets (Settings → Secrets and variables → Actions → Secrets): `ICBC_LAST_NAME`, `ICBC_LICENCE`, `ICBC_KEYWORD`, `NTFY_TOPIC`, optional `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`.
Variables (same page → Variables): optional `EXAM_CLASS` (5 or 7, default 5), `TARGET_DATES` (default `2026-12-29,2026-12-30`), `AUTO_BOOK`.

Disable the workflow (Actions tab → ICBC watch → ⋯ → Disable) once you're booked.
