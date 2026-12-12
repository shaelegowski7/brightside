"""Uploads the cloud eBay scan to its Railway cron service.

    python tools/deploy_cloud_scan.py [--service daily-scan-ebay] [--check]

Sets the service's start command, restart policy and cron schedule with
`railway environment edit`, then copies the working tree (tracked files plus
new ones git doesn't ignore, so no .env, caches or scratch output) into a
temporary folder and runs `railway up` on it.

The bundle's Procfile is replaced by the scan command and the web app's
nixpacks.toml is left out. 12 Dec 2026: the first upload carried a
railway.json that Railway read but didn't apply, so it fell back to the web
Procfile, started a second copy of the web app and ran `alembic upgrade
head` on the live database. With the Procfile swapped, the fallback is the
scan itself. No railway.json at the repo root, ever: the web service
deploys from this repo too.

--check deploys a one-off check: it gets an eBay token and a Keepa status,
then rebuilds today's note from the database and posts it to Discord, without
spending eBay or Keepa searches. It only runs straight away on a service with
no cron schedule (Railway starts a scheduled service at its next slot), so it
was used before the schedule was first set. Deploy without --check after it.
"""
import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEAVE_OUT = ("pwa/", "tests/", "deploy/")
CHECK = "python -X utf8 tools/deploy_cloud_scan.py --run-check"


def run_check() -> None:
    """On Railway: the credentials the eBay lane needs, then a summary-only cloud run."""
    import subprocess as sp
    import sys
    sys.path.insert(0, str(ROOT))
    from tools.ebay_hunt import ebay_token
    ebay_token()
    print("[CHECK] eBay token ok", flush=True)
    from app import keepa_client
    print("[CHECK] Keepa ok, tokens left:", keepa_client._get_client().tokens_left, flush=True)
    # A dummy day: run for today, the check pushed today's laptop files back
    # labelled as cloud ones and the laptop's next pull would have put those
    # older copies over its own (12 Dec 2026). 2000-01-01 is never pulled
    # (older than PULL_DAYS) and the next real run prunes it.
    sp.run([sys.executable, "-X", "utf8", str(ROOT / "tools" / "daily_scan.py"), "--cloud", "--only", "ebay",
            "--summary-only", "--date", "2000-01-01"], cwd=ROOT, check=True)
    print("[CHECK] done", flush=True)


def bundle(dest: Path, start: str) -> int:
    files = subprocess.run(["git", "ls-files", "-co", "--exclude-standard"], cwd=ROOT, check=True,
                           capture_output=True, text=True).stdout.splitlines()
    n = 0
    for rel in files:
        src = ROOT / rel
        if rel.startswith(LEAVE_OUT) or rel in ("nixpacks.toml", "railway.json", "railway.toml") or not src.is_file():
            continue
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / rel)
        n += 1
    (dest / "Procfile").write_text(f"web: {start}\n", encoding="utf-8")
    return n


def _railway() -> str:
    return shutil.which("railway") or "railway"   # railway.cmd on Windows


def _service_id(service: str) -> str:
    out = subprocess.run([_railway(), "service", "list", "--json"], cwd=ROOT, check=True,
                         capture_output=True, text=True).stdout
    rows = json.loads(out)
    rows = rows if isinstance(rows, list) else rows.get("services", [])
    for r in rows:
        if service in (r.get("name"), r.get("id")):
            return r["id"]
    raise SystemExit(f"no Railway service called {service!r}")


def configure(service: str, start: str, cron: str | None) -> None:
    """The patch goes in as JSON on stdin: `environment edit --service-config`
    reports "No changes to apply" when stdin isn't a terminal (CLI 5.81,
    12 Dec 2026). cronSchedule None leaves the schedule as it is."""
    deploy = {"startCommand": start, "restartPolicyType": "NEVER"}
    if cron:
        deploy["cronSchedule"] = cron
    patch = json.dumps({"services": {_service_id(service): {"deploy": deploy}}})
    subprocess.run([_railway(), "environment", "edit", "--json", "--message", "cloud eBay scan settings"],
                   cwd=ROOT, input=patch, text=True, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--service", default="daily-scan-ebay")
    ap.add_argument("--check", action="store_true", help="one-off check run instead of the schedule")
    ap.add_argument("--run-check", action="store_true", help=argparse.SUPPRESS)   # what --check runs on Railway
    args = ap.parse_args()
    if args.run_check:
        run_check()
        return
    cfg = json.loads((ROOT / "deploy" / "cloud-ebay-scan" / "settings.json").read_text(encoding="utf-8"))["deploy"]
    start, cron = (CHECK, None) if args.check else (cfg["startCommand"], cfg["cronSchedule"])
    configure(args.service, start, cron)
    with tempfile.TemporaryDirectory() as tmp:
        n = bundle(Path(tmp), start)
        print(f"[DEPLOY] {n} files bundled{' (check run)' if args.check else ''}", flush=True)
        subprocess.run([_railway(), "up", tmp, "--path-as-root", "--service", args.service, "--detach",
                        "--message", "cloud eBay scan" + (" check" if args.check else "")], cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
