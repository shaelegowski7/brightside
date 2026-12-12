# Cloud eBay scan (Railway cron)

The eBay lane of `tools/daily_scan.py`, run by the Railway service
`daily-scan-ebay` at 08:15 UTC every day, so the laptop needn't be on. That's
just after eBay's daily quota resets (midnight Pacific is 08:00 UTC in
winter, 07:00 in summer).

Each run copies earlier days' files down from the `scan_files` table, runs
`daily_scan.py --cloud --only ebay`, saves today's folder back and posts the
buys, window bets and closest misses to Discord. The laptop's own daily scan
pulls those files into the vault (`config.yaml` `daily_scan.ebay_lane: cloud`
makes it skip the eBay lane), or run `python tools/scan_sync.py pull`.

## Deploy (from the laptop, Railway CLI logged in)

    python tools/scan_sync.py seed          # once, or after editing the brand lists
    python tools/deploy_cloud_scan.py       # after code changes

`deploy_cloud_scan.py` sets the start command, restart policy (never: a
crashed run must not repeat and spend the eBay quota again) and the cron
schedule from `settings.json`, then uploads the working tree. It is a local
upload, not a GitHub deploy, so it runs whatever is on the laptop's branch.

Two things that went wrong on 12 Dec 2026, and what stops them now:

- A `railway.json` in the upload was read but not applied, so Railway fell
  back to the web `Procfile`, started a second copy of the web app and ran
  `alembic upgrade head` on the live database. The bundle's `Procfile` is now
  the scan command and `nixpacks.toml` is left out. Never put a
  `railway.json` at the repo root: the web service deploys from this repo.
- `railway environment edit --service-config ...` said "No changes to apply"
  when stdin wasn't a terminal. The script sends the patch as JSON on stdin.

The cron job never runs migrations. `tools/scan_sync.py` creates `scan_files`
itself if it's missing, and migration 0021 skips it when it exists, so the
order of the cron upload and the web app's next deploy from `main` doesn't
matter.

## Service variables

`DATABASE_URL` (from Postgres), `KEEPA_API_KEY` and `DISCORD_WEBHOOK_URL`
(from the brightside service), `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`
(search only; the selling token stays on the laptop),
`BRIGHTSIDE_SCANS_DIR=/tmp/scans`, `PYTHONUTF8=1`, and placeholder
`SUPABASE_URL` / `SUPABASE_SERVICE_KEY` (app/config.py requires them; the
scan doesn't use them).
