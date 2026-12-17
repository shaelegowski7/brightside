"""Shares scan files between the laptop and the Railway cron scan, through the
scan_files table (app/models.py ScanFile). The cron job's disk is wiped after
every run and it can't reach the Obsidian vault, so the database carries
what the eBay lane reads back from earlier days.

    python tools/scan_sync.py seed [--days 14]   laptop -> database: the brand lists, the
                                                 last 14 days of eBay results and stock-out
                                                 lists, and the eBay search cache
    python tools/scan_sync.py pull [--days 7]    database -> vault: the cron scan's results,
                                                 then each changed day's README.md is rebuilt

tools/daily_scan.py --cloud calls cloud_pull() before the eBay lane and
cloud_push() after it; the laptop's own daily scan calls laptop_pull() first.
"""
import argparse
import json
import re
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STATE = "_state/"
STATE_FILES = ("ebay_search_cache.json",)   # repo-root files the eBay hunt keeps between runs
# What the eBay lane reads back from earlier days (daily_scan.py latest() and
# recent_ebay_outputs()): skip and repeat lists, known stock-outs, toy brands.
CARRIED = re.compile(r"^(ebay_hunt[\w-]*\.json|stockouts\.json|toys_stockouts\.json|toy_brands\.json)$")
DATED = re.compile(r"^(\d{4}-\d{2}-\d{2})-")
KEEP_DAYS = 21          # the lane looks back 14 days at most
SEED_DAYS = 14
PULL_DAYS = 7


def seed_paths() -> list[str]:
    """The lists no daily run writes (daily_scan.py APPROVED, WIDE, WIDE_BRANDS,
    LOW_VOLUME), relative to the Scans folder. Never pruned. (Sunday's
    rebuild_wide writes a newer wide.json into its day folder; the lane uses
    the newest one, so the seeded WIDE is only the fallback.)"""
    from tools.daily_scan import APPROVED, LOW_VOLUME, SCANS, WIDE, WIDE_BRANDS
    return [p.relative_to(SCANS).as_posix() for p in (APPROVED, WIDE, WIDE_BRANDS, LOW_VOLUME)]


def _safe(rel: str) -> str:
    parts = rel.split("/")
    if rel.startswith(("/", "\\")) or ":" in rel or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"unsafe scan file path {rel!r}")
    return rel


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def ensure_table(db) -> None:
    """The cron scan deploys from a local upload and can run before migration
    0021 reaches main (where the web app runs `alembic upgrade head`), so the
    table is created here when it's missing. 0021 skips it if it exists."""
    from app.models import ScanFile
    ScanFile.__table__.create(bind=db.get_bind(), checkfirst=True)


def put(db, rel: str, text: str, origin: str) -> None:
    from app.models import ScanFile, utcnow
    db.merge(ScanFile(path=_safe(rel), content=text, origin=origin, updated_at=utcnow()))


def prune(db, today: date) -> int:
    """Drops dated folders' files older than KEEP_DAYS, except the seed lists."""
    from app.models import ScanFile
    db.flush()   # SessionLocal doesn't autoflush: see rows put() in this session
    keep, cutoff, n = set(seed_paths()), today - timedelta(days=KEEP_DAYS), 0
    for (rel,) in db.query(ScanFile.path).all():
        m = DATED.match(rel)
        if m and rel not in keep and date.fromisoformat(m.group(1)) < cutoff:
            db.query(ScanFile).filter(ScanFile.path == rel).delete()
            n += 1
    return n


# ---------------------------------------------------------------- cloud side

def cloud_pull(db, scans: Path, root: Path) -> int:
    """Every stored file onto the cron job's empty disk."""
    from app.models import ScanFile
    n = 0
    for f in db.query(ScanFile).all():
        rel = _safe(f.path)
        dest = root / rel[len(STATE):] if rel.startswith(STATE) else scans / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f.content, encoding="utf-8")
        n += 1
    return n


def cloud_push(db, root: Path, day_dir: Path, today: date) -> int:
    """Today's folder and the eBay cache back to the database, old days pruned."""
    n = 0
    for p in sorted(day_dir.iterdir()):
        if p.is_file():
            put(db, f"{day_dir.name}/{p.name}", _read(p), "cloud")
            n += 1
    for name in STATE_FILES:
        if (root / name).exists():
            put(db, STATE + name, _read(root / name), "cloud")
            n += 1
    prune(db, today)
    db.commit()
    return n


# ---------------------------------------------------------------- laptop side

def seed(db, scans: Path, root: Path, today: date, days: int = SEED_DAYS) -> int:
    n = 0
    for rel in seed_paths():
        if (scans / rel).exists():
            put(db, rel, _read(scans / rel), "laptop")
            n += 1
    since = today - timedelta(days=days)
    for d in sorted(scans.iterdir()):
        m = DATED.match(d.name)
        if d.is_dir() and m and since <= date.fromisoformat(m.group(1)) <= today:
            for p in sorted(d.iterdir()):
                if p.is_file() and CARRIED.match(p.name):
                    put(db, f"{d.name}/{p.name}", _read(p), "laptop")
                    n += 1
    for name in STATE_FILES:
        if (root / name).exists():
            put(db, STATE + name, _merged_cache(db, STATE + name, _read(root / name)), "laptop")
            n += 1
    db.commit()
    return n


def _merged_cache(db, rel: str, laptop_text: str) -> str:
    """The laptop's search cache merged into the cloud's, the newer answer per
    search winning. The laptop never pulls the cloud's cache, so writing its
    own over it would make the next cron run pay again for a week of searches."""
    from app.models import ScanFile
    db.flush()   # SessionLocal doesn't autoflush (see prune())
    row = db.get(ScanFile, rel)
    try:
        cloud = json.loads(row.content) if row else {}
        laptop = json.loads(laptop_text)
    except (ValueError, TypeError):
        return laptop_text
    if not isinstance(cloud, dict) or not isinstance(laptop, dict):
        return laptop_text
    merged = dict(cloud)
    for k, v in laptop.items():
        if k not in merged or (v or {}).get("at", 0) > (merged[k] or {}).get("at", 0):
            merged[k] = v
    return json.dumps(merged)


def _merge_steps(local: list, cloud: list) -> list:
    names = {s["step"] for s in cloud}
    return [s for s in local if s["step"] not in names] + cloud


def laptop_pull(db, scans: Path, today: date, days: int = PULL_DAYS) -> list[date]:
    """The cron scan's files for the last `days` days into the vault. Its
    README.md is left out (the day's note is rebuilt from the merged files),
    its run.log lands as cloud_run.log, and its steps.json is merged with the
    laptop's. Returns the days that changed."""
    from app.models import ScanFile
    since, touched = today - timedelta(days=days), set()
    rows = (db.query(ScanFile).filter(ScanFile.origin == "cloud", ScanFile.path.like("%-daily/%"))
            .order_by(ScanFile.path).all())
    for f in rows:
        folder, _, name = _safe(f.path).partition("/")
        m = DATED.match(folder)
        if not m or "/" in name or name == "README.md" or date.fromisoformat(m.group(1)) < since:
            continue
        name = "cloud_run.log" if name == "run.log" else name
        dest = scans / folder / name
        text = f.content
        if name == "steps.json":
            local = json.loads(_read(dest)) if dest.exists() else []
            text = json.dumps(_merge_steps(local, json.loads(f.content)), indent=1)
        if dest.exists() and _read(dest) == text:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
        touched.add(date.fromisoformat(m.group(1)))
    return sorted(touched)


def open_db():
    from tools.scan_asin_list import _use_local_db
    _use_local_db()
    from app.database import SessionLocal
    db = SessionLocal()
    ensure_table(db)
    return db


def main() -> None:
    from tools import daily_scan
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=("seed", "pull"))
    ap.add_argument("--days", type=int)
    args = ap.parse_args()
    db, today = open_db(), date.today()
    if args.cmd == "seed":
        n = seed(db, daily_scan.SCANS, ROOT, today, args.days or SEED_DAYS)
        print(f"[SYNC] seeded {n} files")
    else:
        days = laptop_pull(db, daily_scan.SCANS, today, args.days or PULL_DAYS)
        for d in days:
            daily_scan.rebuild_summary(d)
        print(f"[SYNC] cloud results pulled for {', '.join(map(str, days)) or 'no new days'}")


if __name__ == "__main__":
    main()
