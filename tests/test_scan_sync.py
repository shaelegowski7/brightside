"""tools/scan_sync.py and the cloud parts of tools/daily_scan.py: the files the
Railway cron scan shares with the laptop through the scan_files table."""
import json
from datetime import date

import pytest

from app.models import ScanFile
from tools import daily_scan, scan_sync

TODAY = date(2026, 12, 12)


def _write(p, text):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def _vault(tmp_path):
    scans, root = tmp_path / "Scans", tmp_path / "repo"
    for rel in scan_sync.seed_paths():
        _write(scans / rel, f"seed {rel}")
    _write(scans / "2026-12-11-daily" / "ebay_hunt.json", "[1]")
    _write(scans / "2026-12-11-daily" / "stockouts.json", "[2]")
    _write(scans / "2026-12-11-daily" / "crawl_bq.log", "not carried")
    _write(scans / "2026-11-01-daily" / "ebay_hunt.json", "too old")
    _write(root / "ebay_search_cache.json", "{}")
    return scans, root


def test_seed_then_cloud_pull_recreates_what_the_ebay_lane_reads(tmp_path, db_session):
    scans, root = _vault(tmp_path)
    scan_sync.seed(db_session, scans, root, TODAY)

    cloud_scans, cloud_root = tmp_path / "cloud" / "Scans", tmp_path / "cloud" / "repo"
    scan_sync.cloud_pull(db_session, cloud_scans, cloud_root)
    for rel in scan_sync.seed_paths():
        assert (cloud_scans / rel).read_text(encoding="utf-8") == f"seed {rel}"
    assert (cloud_scans / "2026-12-11-daily" / "ebay_hunt.json").read_text(encoding="utf-8") == "[1]"
    assert (cloud_scans / "2026-12-11-daily" / "stockouts.json").exists()
    assert not (cloud_scans / "2026-12-11-daily" / "crawl_bq.log").exists()   # not something the lane reads
    assert not (cloud_scans / "2026-11-01-daily").exists()                     # older than the 14 days
    assert (cloud_root / "ebay_search_cache.json").read_text(encoding="utf-8") == "{}"


def test_cloud_push_saves_today_and_prunes_old_days_but_not_seeds(tmp_path, db_session):
    scans, root = _vault(tmp_path)
    scan_sync.seed(db_session, scans, root, TODAY)
    scan_sync.put(db_session, "2026-11-01-daily/ebay_hunt.json", "old", "cloud")
    day = tmp_path / "cloud" / "2026-12-12-daily"
    _write(day / "ebay_hunt.json", "[3]")
    _write(day / "README.md", "# note")

    scan_sync.cloud_push(db_session, root, day, TODAY)
    paths = {p for (p,) in db_session.query(ScanFile.path)}
    assert {"2026-12-12-daily/ebay_hunt.json", "2026-12-12-daily/README.md"} <= paths
    assert "2026-11-01-daily/ebay_hunt.json" not in paths
    assert set(scan_sync.seed_paths()) <= paths   # 2026-10-30-oa-criteria/... is dated but kept
    assert db_session.get(ScanFile, "2026-12-12-daily/ebay_hunt.json").origin == "cloud"


def test_laptop_pull_merges_steps_renames_the_log_and_skips_the_readme(tmp_path, db_session):
    scans = tmp_path / "Scans"
    day = scans / "2026-12-12-daily"
    _write(day / "steps.json", json.dumps([{"step": "crawl_bq", "status": "ok", "minutes": 3}]))
    _write(day / "README.md", "laptop note")
    _write(day / "run.log", "laptop log")
    cloud_steps = [{"step": "ebay_hunt", "status": "ok", "minutes": 40}]
    for name, text in (("steps.json", json.dumps(cloud_steps)), ("README.md", "cloud note"),
                       ("run.log", "cloud log"), ("ebay_hunt.json", "[4]")):
        scan_sync.put(db_session, f"2026-12-12-daily/{name}", text, "cloud")
    scan_sync.put(db_session, "2026-12-11-daily/ebay_hunt.json", "laptop's own", "laptop")
    db_session.commit()

    assert scan_sync.laptop_pull(db_session, scans, TODAY) == [TODAY]
    assert [s["step"] for s in json.loads((day / "steps.json").read_text(encoding="utf-8"))] == ["crawl_bq", "ebay_hunt"]
    assert (day / "README.md").read_text(encoding="utf-8") == "laptop note"
    assert (day / "run.log").read_text(encoding="utf-8") == "laptop log"
    assert (day / "cloud_run.log").read_text(encoding="utf-8") == "cloud log"
    assert (day / "ebay_hunt.json").read_text(encoding="utf-8") == "[4]"
    assert not (scans / "2026-12-11-daily").exists()   # laptop-origin rows aren't pulled back
    assert scan_sync.laptop_pull(db_session, scans, TODAY) == []   # nothing new the second time


@pytest.mark.parametrize("bad", ["../x.json", "/etc/passwd", "C:/x", "a//b", "a/./b"])
def test_unsafe_paths_are_refused(db_session, bad):
    with pytest.raises(ValueError):
        scan_sync.put(db_session, bad, "x", "cloud")


def test_lanes_and_extras_come_from_the_steps_that_ran():
    steps = [{"step": s} for s in ("winners", "ebay_hunt", "ebay_hunt_wide", "crawl_bq", "deals_v2")]
    assert daily_scan._from_steps(steps) == (["ebay", "deals"], {"wide"})


def _buy(asin, profit, window=False):
    return {"asin": asin, "title": f"Thing {asin}", "verdict": "BUY", "profit": profit, "roi": 0.5, "monthly": 50,
            "window": window, "safe_max": 1000 if window else 3000,
            "listing": {"total": 2000, "account": "INDIVIDUAL", "returns": False, "qty": 1},
            "ebay": [{"item": f"1{asin[-3:]}", "total": 2000, "url": f"https://www.ebay.co.uk/itm/1{asin[-3:]}",
                      "seller": "s", "feedback": 10}]}


def test_discord_post_has_a_selleramp_link_with_the_delivered_cost_on_every_find(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_scan, "SCANS", tmp_path)
    run = daily_scan.Run(TODAY, tmp_path / "2026-12-12-daily")
    run.out.mkdir()
    (run.out / "ebay_hunt.json").write_text(json.dumps([_buy("B0TEST0001", 900), _buy("B0TEST0002", 1500, window=True)]),
                                            encoding="utf-8")
    buys, bets, near = daily_scan.discord_embeds(run)
    assert buys["title"].startswith("eBay scan, Sat 12 Dec: 1 buy, 1 window bet")
    assert "search_term=B0TEST0001&asin=B0TEST0001&sas_cost_price=20.00" in buys["description"]
    assert "[eBay £20.00](https://www.ebay.co.uk/itm/1001)" in buys["description"]
    assert "B0TEST0002" in bets["description"] and "if it restocks" in bets["description"]
    assert near["description"] == "None."
    assert all(len(e["description"]) <= 4096 for e in (buys, bets, near))


def test_seed_merges_the_search_cache_instead_of_overwriting_the_clouds(tmp_path, db_session):
    scans, root = _vault(tmp_path)
    cloud = {"a": {"at": 200, "items": ["cloud newer"]}, "b": {"at": 100, "items": []}}
    scan_sync.put(db_session, scan_sync.STATE + "ebay_search_cache.json", json.dumps(cloud), "cloud")
    _write(root / "ebay_search_cache.json",
           json.dumps({"a": {"at": 150, "items": ["laptop older"]}, "c": {"at": 300, "items": ["laptop only"]}}))

    scan_sync.seed(db_session, scans, root, TODAY)
    merged = json.loads(db_session.get(ScanFile, scan_sync.STATE + "ebay_search_cache.json").content)
    assert merged == {"a": {"at": 200, "items": ["cloud newer"]}, "b": {"at": 100, "items": []},
                      "c": {"at": 300, "items": ["laptop only"]}}
