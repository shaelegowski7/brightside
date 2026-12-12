"""Morning scan: the sources that have produced buys, run side by side, with
one summary note in the Obsidian vault.

    python tools/daily_scan.py [--date YYYY-MM-DD] [--extras wide,lowvol,lego | --no-extras]
                               [--only ebay,deals,lego] [--summary-only] [--cloud]

Three lanes run at the same time, each a chain of the existing tools:

  ebay   Amazon stock-outs (approved brands, then toy brands) -> eBay hunt ->
         keyword pass on everything that passed. Mondays also the wide list,
         Thursdays the low-volume list. One lane only: ebay_calls.json, the
         daily eBay call counter, isn't safe for two processes at once.
  deals  B&Q, John Lewis and Home Bargains clearance crawls (the dashboard's
         crawl button, without its Discord pings), then deals_v2 (those deals
         plus live HotUKDeals) and hukd_posts (every live post).
  lego   Mondays and Thursdays: LEGO.com catalogue vs Amazon.

The wide and low-volume lists each cost about 3,000-3,500 eBay calls once
their cache has expired, so they get a day each: both on one day runs out of
the 4,800 (5 Dec: wide 3,456, low volume cut short). Keepa is shared between the lanes: the
keepa library waits for refill on a 429, so they just split the 60 tokens a
minute. Best run just after the eBay quota resets (about 08:00 UK).

Output: <vault>/Projects/Brightside/Scans/<date>-daily/, one log per step and
README.md with the buys (eBay, SellerAmp and Amazon links), window bets,
deals to check and new HotUKDeals posts that mention an approved brand.
--summary-only rewrites README.md from the files already there. The note also
lists the 15-20 products closest to being buys (Shae, 5 Dec: after every
scan); --closest FILE... prints that table for a one-off scan's output.

Cloud (12 Dec 2026, so the laptop needn't be on): the Railway cron service
runs `--cloud --only ebay` at 08:15 UTC (deploy/cloud-ebay-scan/README.md). It copies
earlier days' files down from the database (tools/scan_sync.py), runs the eBay
lane, saves the results back and posts the buys to Discord. With config.yaml
daily_scan.ebay_lane: cloud, the laptop's run skips the eBay lane unless
--only names it, and first pulls the cloud's results into the vault.
"""
import argparse
import html
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SCANS = Path(os.environ.get("BRIGHTSIDE_SCANS_DIR") or r"C:\Users\shael\brainz\Projects\Brightside\Scans")
APPROVED = SCANS / "2026-10-30-oa-criteria" / "approved_brands.json"
WIDE = SCANS / "2026-11-17-ebay-hunt" / "wide.json"
LOW_VOLUME = SCANS / "2026-11-28-ebay-hunt" / "low_volume.json"
LEGO_MAP = ROOT / "app" / "data" / "lego_set_asins.json"
EXTRAS_BY_DAY = {0: {"wide", "lego"}, 3: {"lowvol", "lego"}}   # Monday, Thursday
SKIP_DAYS = 14                # earlier eBay checks passed to --skip-failed
SEEN_DAYS = 7                 # an eBay listing found in this window is a "repeat"
MIN_ROI, MIN_PROFIT = 0.10, 300   # tools/oa_finder.py
NO_WINDOW = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW: no console pop-ups under pythonw

_log_lock = threading.Lock()


class Run:
    def __init__(self, day: date, out: Path):
        self.day, self.out = day, out
        self.steps: list[dict] = []
        self.log_file = out / "run.log"

    def log(self, msg: str) -> None:
        line = f"{datetime.now():%H:%M:%S} {msg}"
        with _log_lock:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            if sys.stdout:
                print(line, flush=True)

    def step(self, name: str, args: list, timeout_min: int = 90) -> bool:
        """Runs one tool as a subprocess, output to <name>.log. False on failure."""
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONUNBUFFERED": "1", "DISCORD_WEBHOOK_URL": ""}
        cmd = [sys.executable.replace("pythonw.exe", "python.exe"), "-X", "utf8", *[str(a) for a in args]]
        t0 = time.time()
        self.log(f"start {name}")
        try:
            with open(self.out / f"{name}.log", "w", encoding="utf-8") as f:
                rc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=f, stderr=subprocess.STDOUT,
                                    timeout=timeout_min * 60, creationflags=NO_WINDOW).returncode
            status = "ok" if rc == 0 else f"failed (exit {rc})"
        except subprocess.TimeoutExpired:
            status = f"stopped after {timeout_min} min"
        mins = (time.time() - t0) / 60
        self.steps.append({"step": name, "status": status, "minutes": round(mins, 1)})
        self.log(f"end {name}: {status}, {mins:.1f} min")
        return status == "ok"


def tool(name: str) -> Path:
    return ROOT / "tools" / name


def dated_dirs(before_or_on: date, exclude: Path) -> list[tuple[date, Path]]:
    out = []
    for d in SCANS.iterdir():
        m = re.match(r"(\d{4}-\d{2}-\d{2})-", d.name)
        if d.is_dir() and m and d != exclude:
            dd = date.fromisoformat(m.group(1))
            if dd <= before_or_on:
                out.append((dd, d))
    return sorted(out)


def latest(run: Run, name: str) -> Path | None:
    for _, d in reversed(dated_dirs(run.day, run.out)):
        if (d / name).exists():
            return d / name
    return None


def recent_ebay_outputs(run: Run, days: int, today_too: bool = True) -> list[Path]:
    since = run.day - timedelta(days=days)
    return [f for dd, d in dated_dirs(run.day, run.out) if dd >= since and (today_too or dd < run.day)
            for f in sorted(d.glob("ebay_hunt*.json"))]


def load(p: Path):
    return json.loads(p.read_text(encoding="utf-8")) if p and p.exists() else []


# ---------------------------------------------------------------- lanes

def ebay_lane(run: Run, extras: set[str]) -> None:
    T = run.out
    known = lambda n: ["--known", latest(run, n)] if latest(run, n) else []  # noqa: E731
    skip = recent_ebay_outputs(run, SKIP_DAYS)
    skip = ["--skip-failed", *skip] if skip else []
    toy_brands = latest(run, "toy_brands.json")
    if toy_brands and not (T / "toy_brands.json").exists():
        (T / "toy_brands.json").write_bytes(toy_brands.read_bytes())

    # Products we've already sold, first, so the quota can't run out before them
    # (5 Dec 2026: 19 of our 45 sold products had never been searched on eBay).
    # --unconfirmed-demand: our own sales are the demand evidence Keepa lacks.
    run.step("winners", [tool("winners_list.py"), T / "winners.json"])
    if (T / "winners.json").exists():
        run.step("ebay_hunt_winners", [tool("ebay_hunt.py"), T / "ebay_hunt_winners.json", T / "winners.json",
                                       "--unconfirmed-demand"])

    run.step("stockouts", [tool("stockout_finder.py"), APPROVED, T / "stockouts.json", 300, *known("stockouts.json")])
    if toy_brands:
        excl = ["--exclude", T / "stockouts.json"] if (T / "stockouts.json").exists() else []
        run.step("toys_stockouts", [tool("stockout_finder.py"), T / "toy_brands.json", T / "toys_stockouts.json", 300,
                                    *known("toys_stockouts.json"), *excl])
    lists = [p for p in (T / "stockouts.json", T / "toys_stockouts.json") if p.exists()]
    if lists:
        run.step("ebay_hunt", [tool("ebay_hunt.py"), T / "ebay_hunt.json", *lists, *skip])
    else:
        run.log("no stock-out lists, eBay hunt skipped")
    if "wide" in extras:
        run.step("ebay_hunt_wide", [tool("ebay_hunt.py"), T / "ebay_hunt_wide.json", WIDE, *skip])

    # Keyword pass: products that passed today or on the last run, searched by
    # brand + model code (finds listings with no barcode in them).
    from tools.ebay_hunt import REJECTED
    rows = {}
    prev = [latest(run, n) for n in ("ebay_hunt.json", "ebay_hunt_wide.json")]
    for f in [T / "ebay_hunt_winners.json", T / "ebay_hunt.json", T / "ebay_hunt_wide.json", *[p for p in prev if p]]:
        for r in load(f):
            if r.get("pass") and r.get("target") and r["asin"] not in REJECTED and not r.get("demand_unconfirmed"):
                rows.setdefault(r["asin"], r)
    (T / "passing.json").write_text(json.dumps(list(rows.values()), indent=1, default=str), encoding="utf-8")
    run.log(f"passing.json: {len(rows)} products")
    if rows:
        run.step("ebay_hunt_kw", [tool("ebay_hunt.py"), T / "ebay_hunt_kw.json", T / "passing.json", "--keyword"])
    if "lowvol" in extras:
        run.step("ebay_hunt_lowvol", [tool("ebay_hunt.py"), T / "ebay_hunt_lowvol.json", LOW_VOLUME,
                                      "--unconfirmed-demand", *skip])


CRAWL = ("from tools.scan_asin_list import _use_local_db; _use_local_db(); "
         "from app import scheduler; print('[DAILY] new/changed:', scheduler.{fn}())")


def deals_lane(run: Run) -> None:
    D = run.out
    for key, fn in (("bq", "poll_bq_clearance"), ("johnlewis", "poll_johnlewis_outlet"),
                    ("homebargains", "poll_homebargains_clearance")):
        run.step(f"crawl_{key}", ["-c", CRAWL.format(fn=fn)], timeout_min=40)
    run.step("deals_v2", [tool("deals_v2.py"), D / "deals_v2.json", "--days", 2, "--brands", APPROVED])
    if (D / "deals_v2.json").exists():
        run.step("hukd_posts", [tool("hukd_posts.py"), D / "deals_v2.json", D / "hukd_posts.json"], timeout_min=20)


def lego_lane(run: Run) -> None:
    L = run.out
    if run.step("lego_com_fetch", [tool("lego_com_fetch.py"), L / "lego_com.txt"], timeout_min=30):
        run.step("lego_com_check", [tool("lego_com_check.py"), L / "lego_com.txt", LEGO_MAP, L / "lego_com_check.json"])


# ---------------------------------------------------------------- summary

def g(p) -> str:
    return "-" if p is None else f"{'−' if p < 0 else ''}£{abs(p) / 100:.2f}"


def prof(target, cost):
    return target + max(MIN_PROFIT, MIN_ROI * target) - cost if target else None


def links(asin: str, cost: int) -> str:
    return (f"[SellerAmp](https://sas.selleramp.com/sas/lookup?search_term={asin}&asin={asin}"
            f"&sas_cost_price={cost / 100:.2f}), [Amazon](https://www.amazon.co.uk/dp/{asin})")


def cell(s: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(s or "").replace("|", "/")).strip()


def ebay_finds(run: Run) -> list[dict]:
    """Today's eBay buys and window bets, the best listing per product, most
    profit first. Shared by the vault note and the Discord post."""
    from tools.ebay_hunt import REJECTED   # turned down since the hunt ran
    seen = set()
    for f in recent_ebay_outputs(run, SEEN_DAYS, today_too=False):
        for r in load(f):
            for e in r.get("ebay") or []:
                seen.add(str(e.get("item")))
    best = {}
    for f in ("ebay_hunt_winners.json", "ebay_hunt.json", "ebay_hunt_wide.json", "ebay_hunt_kw.json",
              "ebay_hunt_lowvol.json"):
        for r in load(run.out / f):
            if (r.get("verdict") in ("BUY", "BUY?") and (r.get("listing") or {}).get("total")
                    and r["asin"] not in REJECTED):
                if r["asin"] not in best or r["profit"] > best[r["asin"]]["profit"]:
                    best[r["asin"]] = r
    finds = []
    for r in best.values():
        lst = r["listing"]
        cost = lst["total"]
        e = next((e for e in r.get("ebay") or [] if e.get("total") == cost), (r.get("ebay") or [{}])[0])
        is_window = bool(r.get("window")) and (r.get("safe_max") or 0) < cost
        seller = (f"{e.get('seller')} ({e.get('feedback')}, {'business' if lst.get('account') == 'BUSINESS' else 'private'}"
                  f"{', returns' if lst.get('returns') else ', no returns'}{', %s left' % lst['qty'] if lst.get('qty') else ''})")
        notes = []
        if r.get("demand_unconfirmed") or r["verdict"] == "BUY?":
            notes.append("sales unconfirmed: check SellerAmp")
        if r.get("hazmat"):
            notes.append("dangerous goods")
        if lst.get("condition_note"):
            notes.append(cell(lst["condition_note"])[:60])
        finds.append({"r": r, "cost": cost, "e": e, "window": is_window, "seller": seller, "notes": notes,
                      "new": str(e.get("item")) not in seen})
    return sorted(finds, key=lambda f: -f["r"]["profit"])


def ebay_section(run: Run) -> list[str]:
    safe, window = [], []
    for f in ebay_finds(run):
        r, cost, e, seller, notes, is_window = f["r"], f["cost"], f["e"], f["seller"], f["notes"], f["window"]
        new = "**new**" if f["new"] else "repeat"
        name = cell(r.get("title"))[:60]
        row = (f"| {new} | {name} | [£{cost / 100:.2f}]({e.get('url')}) | {g(r['profit'])} ({r['roi']:.0%}) | "
               f"{r.get('monthly') or 0:.0f}/mo | {cell(seller)} | {links(r['asin'], cost)} |")
        if is_window:
            loss = prof(r.get("safe_max") or 0, cost)
            row += f" {g(loss)} | {r.get('amazon_bb_pct') or 0:.0f}% |"
        row += f" {'; '.join(notes)} |"
        (window if is_window else safe).append(row)
    out = ["## eBay", ""]
    head = "| | Product | eBay (delivered) | Profit (ROI) | Sales | Seller | Check |"
    if safe:
        out += ["### Buys", "", head + " Notes |", "|---|---|---|---|---|---|---|---|"]
        out += safe
    else:
        out += ["No safe buys."]
    if window:
        out += ["", "### Window bets (profit only while Amazon is out of stock)", "",
                head + " If Amazon restocks | Amazon's buy-box share (90 days) | Notes |",
                "|---|---|---|---|---|---|---|---|---|---|"]
        out += window
    return out + [""]


def deals_section(run: Run) -> list[str]:
    rows = [r for r in load(run.out / "deals_v2.json") if r.get("verdict") in ("BUY", "NEEDS_APPROVAL")]
    out = ["## Shops (HotUKDeals and clearance crawls)", ""]
    if not rows:
        return out + ["Nothing passed.", ""]
    out += ["| Product | Shop | Price | Profit | Sales | Check | Notes |", "|---|---|---|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: -(r.get("profit") or 0)):
        notes = []
        if r["verdict"] == "NEEDS_APPROVAL":
            notes.append("brand not approved")
        if r.get("window") and (r.get("safe_max") or 0) < r["price"]:
            notes.append(f"window bet: {g(prof(r.get('safe_max') or 0, r['price']))} if Amazon restocks")
        if "title_search" in (r.get("match") or ""):
            notes.append("matched by title: check it's the same product and price")
        if r.get("hazmat"):
            notes.append("dangerous goods")
        out.append(f"| {cell(r.get('title'))[:60]} | [{cell(r.get('retailer'))}]({r.get('url')}) | {g(r['price'])} | "
                   f"{g(r.get('profit'))} | {r.get('monthly') or 0:.0f}/mo | {links(r['asin'], r['price'])} | {'; '.join(notes)} |")
    return out + [""]


def lego_section(run: Run) -> list[str]:
    if not (run.out / "lego_com_check.json").exists():
        return []
    slugs = {}
    for line in open(run.out / "lego_com.txt", encoding="utf-8"):
        p = line.rstrip("\n").split("|")
        if len(p) >= 8:
            slugs[p[0]] = p[7]
    rows = [r for r in load(run.out / "lego_com_check.json") if r.get("verdict") in ("SAFE", "WINDOW")]
    out = ["## LEGO.com", ""]
    if not rows:
        return out + ["Nothing passed.", ""]
    out += ["| Set | LEGO.com | Profit | Sales | Check | Notes |", "|---|---|---|---|---|---|"]
    for r in rows:
        p = r["profit_safe"] if r["verdict"] == "SAFE" else r["profit_window"]
        notes = [f"limit {r['max']}" if r.get("max") else "", r.get("avail") or ""]
        if r["verdict"] == "WINDOW":
            notes.append(f"window bet: {g(r.get('profit_safe'))} if Amazon restocks")
        out.append(f"| {r['code']} {cell(r.get('name'))} | [{g(r['price'])}](https://www.lego.com/en-gb/product/{slugs.get(r['code'], '')}) | "
                   f"{g(p)} | {r.get('monthly') or 0:.0f}/mo | {links(r['asin'], r['price'])} | {'; '.join(n for n in notes if n)} |")
    return out + [""]


def posts_section(run: Run) -> list[str]:
    posts = load(run.out / "hukd_posts.json")
    if not posts:
        return []
    prev = latest(run, "hukd_posts.json")
    old = {p["url"] for p in load(prev)} if prev else set()
    brands = sorted({b.strip().lower() for b in load(APPROVED) if len(b.strip()) >= 4}, key=len, reverse=True)
    pat = re.compile(r"\b(" + "|".join(re.escape(b) for b in brands) + r")\b", re.I) if brands else None
    new = [p for p in posts if p["url"] not in old and not p.get("matched")]
    hits = [p for p in new if pat and pat.search(p["title"])]
    out = ["## New HotUKDeals posts to look at", "",
           f"{len(new)} new posts weren't matched to Amazon automatically; these {len(hits)} name an approved brand.", ""]
    for p in sorted(hits, key=lambda p: p["price"])[:40]:
        out.append(f"- {g(p['price'])} {cell(p.get('retailer'))}: [{cell(p['title'])[:90]}]({p['url']})")
    return out + [""]


CLOSE_LIMIT = 20
CLOSE_OVER_MAX = 0.25   # an otherwise-passing product counts as close up to 25% over its max
MIN_DROPS = 5           # sales-rank drops in 30 days for a "no sales badge" product to count (low-volume rule)


def _near_miss(r: dict, src: str, slugs: dict) -> dict | None:
    """One row of any scan output (ebay_hunt, deals_v2, lego_com_check,
    hukd_title_search) in a common shape, or None if it isn't a near miss."""
    from tools.ebay_hunt import REJECTED
    asin = r.get("asin")
    if not asin or asin in REJECTED or r.get("verdict") in ("BUY", "BUY?", "SAFE", "WINDOW", "NEEDS_APPROVAL"):
        return None
    if r.get("listing"):                                   # ebay_hunt
        cost = r["listing"].get("total")
        e = next((e for e in r.get("ebay") or [] if e.get("total") == cost), (r.get("ebay") or [{}])[0])
        shop, url, name = f"eBay {e.get('seller', '')}", e.get("url"), r.get("title")
    elif "code" in r and "profit_safe" in r:               # lego_com_check
        cost, shop, name = r.get("price"), "LEGO.com", f"{r['code']} {r.get('name')}"
        url = f"https://www.lego.com/en-gb/product/{slugs.get(r['code'], '')}"
    elif "term" in r:                                      # hukd_title_search (Argos etc.)
        cost, shop, name = r.get("price"), r.get("shop"), r.get("ktitle")
        m = re.fullmatch(r"Argos (\d+)", shop or "")
        url = f"https://www.argos.co.uk/product/{m.group(1)}" if m else None
    else:                                                  # deals_v2
        cost, shop, url, name = r.get("price"), r.get("retailer"), r.get("url"), r.get("title") or r.get("shop_title")
    window_max = r.get("window_max") if r.get("window") else None
    mx = r.get("target") or max(r.get("safe_max") or 0, window_max or 0)
    if not cost or not mx:
        return None
    why = [w for w in r.get("why") or []]
    gap = cost / mx - 1
    drops = r.get("drops30") or 0
    if not why and 0 < gap <= CLOSE_OVER_MAX:
        tier, fix = 1, f"{gap:.0%} over the max ({g(mx)})"
    elif gap <= 0 and why == ["demand 0/mo"] and drops >= MIN_DROPS:
        # Keepa shows no "bought in past month" badge (under 50/mo or unknown),
        # but the rank moves: the 5+/mo low-volume rule (28 Nov) may pass it.
        tier, fix = 0, "no sales badge: check Est. Sales in SellerAmp"
    elif gap <= 0 and why:
        tier, fix = 2, "fails " + ", ".join(why)
    else:
        return None
    if window_max and cost > (r.get("safe_max") or 0):
        fix += "; window only (pays while Amazon is out)"
    if tier == 1 and (r.get("listing") or {}).get("best_offer"):
        fix += f"; **takes offers: offer so it's {g(mx)} or less with postage**"
    return {"asin": asin, "name": name, "shop": shop, "url": url, "cost": cost, "max": mx, "gap": gap,
            "tier": tier, "fix": fix, "monthly": r.get("monthly") or 0, "drops": drops, "src": src}


def closest_rows(sources: list[tuple[str, list]], slugs: dict | None = None, limit: int = CLOSE_LIMIT) -> list[dict]:
    """The products nearest to being buys. Tier 0 fails only on Keepa's
    missing sales figure (SellerAmp can settle it), tier 1 passes every rule
    but is a little over the max, tier 2 is cheap enough but fails a rule."""
    best = {}
    for src, rows in sources:
        for r in rows:
            n = _near_miss(r, src, slugs or {})
            if n and (n["asin"] not in best or (n["tier"], n["gap"]) < (best[n["asin"]]["tier"], best[n["asin"]]["gap"])):
                best[n["asin"]] = n
    by_tier = {t: [] for t in (0, 1, 2)}
    for n in best.values():
        by_tier[n["tier"]].append(n)
    by_tier[0].sort(key=lambda n: (-n["drops"], n["gap"]))      # most rank movement first
    by_tier[1].sort(key=lambda n: n["gap"])                      # nearest the max first
    by_tier[2].sort(key=lambda n: n["gap"])
    # Up to half from each actionable group, then fill from whatever is left.
    rows = by_tier[0][:limit // 2] + by_tier[1][:limit // 2]
    rest = by_tier[0][limit // 2:] + by_tier[1][limit // 2:] + by_tier[2]
    return rows + rest[:max(0, limit - len(rows))]


def closest(sources: list[tuple[str, list]], slugs: dict | None = None, limit: int = CLOSE_LIMIT) -> list[str]:
    """Markdown table of closest_rows()."""
    rows = closest_rows(sources, slugs, limit)
    out = [f"## Closest to buys ({len(rows)})", ""]
    if not rows:
        return out + ["None.", ""]
    out += ["| Product | Where | Price | Max | What's missing | Sales | Check |", "|---|---|---|---|---|---|---|"]
    for n in rows:
        where = f"[{cell(n['shop'])}]({n['url']})" if n["url"] else cell(n["shop"])
        sales = f"{n['monthly']:.0f}/mo" if n["monthly"] else f"{n['drops']} rank drops/30d"
        out.append(f"| {cell(n['name'])[:60]} | {where} | {g(n['cost'])} | {g(n['max'])} | {n['fix']} | "
                   f"{sales} | {links(n['asin'], n['cost'])} |")
    return out + [""]


def closest_section(run: Run) -> list[str]:
    return closest(*_closest_sources(run))


def _closest_sources(run: Run) -> tuple[list, dict]:
    slugs = {}
    if (run.out / "lego_com.txt").exists():
        for line in open(run.out / "lego_com.txt", encoding="utf-8"):
            p = line.rstrip("\n").split("|")
            if len(p) >= 8:
                slugs[p[0]] = p[7]
    files = ("ebay_hunt_winners.json", "ebay_hunt.json", "ebay_hunt_wide.json", "ebay_hunt_kw.json",
             "ebay_hunt_lowvol.json", "deals_v2.json", "lego_com_check.json")
    return [(f, load(run.out / f)) for f in files], slugs


def write_summary(run: Run, extras: set[str], lanes: list[str]) -> None:
    # The cloud run leaves its own count in the day's folder.
    calls = load(run.out / "ebay_calls.json") or load(ROOT / "ebay_calls.json") or {}
    # A later run of one lane (e.g. --only deals) keeps the other lanes' steps.
    rerun = {s["step"] for s in run.steps}
    steps = [s for s in load(run.out / "steps.json") if s["step"] not in rerun] + run.steps
    (run.out / "steps.json").write_text(json.dumps(steps, indent=1), encoding="utf-8")
    failed = [s for s in steps if s["status"] != "ok"]
    md = ["---", f"date: {run.day}", "type: scan-result", "project: brightside", "---", "",
          f"# Daily scan, {run.day:%a %d %b}", "",
          "Back to [[Index]]. Criteria: [[OA Criteria v2]]. Run by `tools/daily_scan.py` "
          f"(lanes: {', '.join(lanes)}{'; extras: ' + ', '.join(sorted(extras)) if extras else ''}).", ""]
    if failed:
        md += ["**Failed steps:** " + ", ".join(f"{s['step']} ({s['status']})" for s in failed) + ". See their logs.", ""]
    md += ebay_section(run) + deals_section(run) + lego_section(run) + closest_section(run) + posts_section(run)
    md += ["## Run", "", f"eBay calls today: {calls.get('used', '?')} of 4,800 ({calls.get('day', '?')}).", "",
           "| Step | Status | Minutes |", "|---|---|---|"]
    md += [f"| {s['step']} | {s['status']} | {s['minutes']} |" for s in steps]
    md += ["", "Not automated: Vinted and SellerAmp (they need Chrome), and title searches of unmatched posts.", ""]
    (run.out / "README.md").write_text("\n".join(md), encoding="utf-8")
    run.log(f"summary written: {run.out / 'README.md'}")


# ---------------------------------------------------------------- cloud

DISCORD_DESC = 3900   # Discord caps an embed's description at 4,096 characters
DISCORD_CLOSEST = 10


def _sa(asin: str, cost: int) -> str:
    return (f"[SellerAmp](https://sas.selleramp.com/sas/lookup?search_term={asin}&asin={asin}"
            f"&sas_cost_price={cost / 100:.2f})")


def _embed(title: str, lines: list[str], colour: int) -> dict:
    desc, shown = "", 0
    for ln in lines:
        if len(desc) + len(ln) + 60 > DISCORD_DESC:
            break
        desc += ln + "\n"
        shown += 1
    if shown < len(lines):
        desc += f"…and {len(lines) - shown} more in the vault note."
    return {"title": title, "description": desc or "None.", "color": colour}


def discord_embeds(run: Run) -> list[dict]:
    """The eBay buys, window bets and closest misses, as Discord embeds. Every
    line carries the listing and a SellerAmp link with the delivered cost."""
    finds = ebay_finds(run)
    buys, bets = [f for f in finds if not f["window"]], [f for f in finds if f["window"]]

    def line(f: dict, window: bool) -> str:
        r, cost, e = f["r"], f["cost"], f["e"]
        name = cell(r.get("title"))[:55]
        money = (f"**{g(r['profit'])}** while Amazon is out, {g(prof(r.get('safe_max') or 0, cost))} if it restocks"
                 if window else f"**{g(r['profit'])}** ({r['roi']:.0%})")
        extra = "; ".join(["new" if f["new"] else "repeat", *f["notes"]])
        return (f"{money} · {name} · [eBay £{cost / 100:.2f}]({e.get('url')}) · {_sa(r['asin'], cost)} · "
                f"{r.get('monthly') or 0:.0f}/mo · {extra}")

    near = closest_rows(*_closest_sources(run), limit=DISCORD_CLOSEST)
    near_lines = [f"{cell(n['name'])[:55]} · £{n['cost'] / 100:.2f} vs max {g(n['max'])} · {n['fix']} · "
                  + (f"[{cell(n['shop'])}]({n['url']})" if n["url"] else cell(n["shop"]))
                  + f" · {_sa(n['asin'], n['cost'])}" for n in near]
    failed = [s for s in run.steps if s["status"] != "ok"]
    head = f"eBay scan, {run.day:%a %d %b}: {len(buys)} buy{'s' * (len(buys) != 1)}, {len(bets)} window bet{'s' * (len(bets) != 1)}"
    if failed:
        head += " (failed: " + ", ".join(s["step"] for s in failed) + ")"
    return [_embed(head, [line(f, False) for f in buys], 0x2E7D32),
            _embed("Window bets (pay only while Amazon is out of stock)", [line(f, True) for f in bets], 0xF9A825),
            _embed("Closest to buys", near_lines, 0x546E7A)]


def post_discord(run: Run) -> None:
    from app.discord_notifier import send_ping
    url = os.environ.get("DISCORD_WEBHOOK_URL")
    if not url:
        run.log("no DISCORD_WEBHOOK_URL, nothing posted")
        return
    sent = sum(send_ping(url, e) for e in discord_embeds(run))
    run.log(f"posted {sent} Discord messages")


def ebay_lane_in_cloud() -> bool:
    from app.config import get_config
    return ((get_config().get("daily_scan") or {}).get("ebay_lane")) == "cloud"


def _from_steps(steps: list[dict]) -> tuple[list[str], set[str]]:
    """Lanes and extras a day's note covers, from the steps that ran (cloud and laptop)."""
    names = {s["step"] for s in steps}
    lanes = [lane for lane, hit in (("ebay", any(n.startswith(("winners", "stockouts", "toys_", "ebay_")) for n in names)),
                                    ("deals", any(n.startswith(("crawl_", "deals_v2", "hukd_")) for n in names)),
                                    ("lego", any(n.startswith("lego_com") for n in names))) if hit]
    extras = {x for x, n in (("wide", "ebay_hunt_wide"), ("lowvol", "ebay_hunt_lowvol"), ("lego", "lego_com_fetch"))
              if n in names}
    return lanes, extras


def rebuild_summary(day: date) -> None:
    """Rewrites one day's README.md from its files (after a cloud pull)."""
    out = SCANS / f"{day}-daily"
    run = Run(day, out)
    lanes, extras = _from_steps(load(out / "steps.json"))
    write_summary(run, extras, lanes)


def pull_cloud(run: Run) -> None:
    """Laptop: the cron scan's results for the last week into the vault.
    Never stops the run: a database hiccup just means no cloud results."""
    try:
        from tools import scan_sync
        db = scan_sync.open_db()
        try:
            days = scan_sync.laptop_pull(db, SCANS, run.day)
        finally:
            db.close()
    except Exception as e:
        run.log(f"cloud pull failed: {type(e).__name__}: {e}")
        return
    run.log(f"cloud results pulled for {', '.join(map(str, days)) or 'no new days'}")
    for d in days:
        if d != run.day:
            rebuild_summary(d)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", type=date.fromisoformat, default=date.today())
    ap.add_argument("--extras", help="comma list of wide,lowvol,lego to run today instead of the weekday's own")
    ap.add_argument("--no-extras", action="store_true")
    ap.add_argument("--only", help="comma list of ebay,deals,lego (default all; the laptop leaves out ebay "
                                   "when config.yaml daily_scan.ebay_lane is cloud)")
    ap.add_argument("--summary-only", action="store_true")
    ap.add_argument("--cloud", action="store_true",
                    help="Railway cron: files from and back to the database, buys posted to Discord")
    ap.add_argument("--closest", nargs="+", type=Path, metavar="JSON",
                    help="print the closest-to-buys table for any scan outputs (one-off scans) and exit")
    args = ap.parse_args()
    if args.closest:
        slugs = {}
        for d in {p.parent for p in args.closest}:
            if (d / "lego_com.txt").exists():
                for line in open(d / "lego_com.txt", encoding="utf-8"):
                    p = line.rstrip("\n").split("|")
                    if len(p) >= 8:
                        slugs[p[0]] = p[7]
        print("\n".join(closest([(p.name, load(p)) for p in args.closest], slugs)))
        return
    db = None
    if args.cloud:
        from tools import scan_sync
        SCANS.mkdir(parents=True, exist_ok=True)
        db = scan_sync.open_db()
        n = scan_sync.cloud_pull(db, SCANS, ROOT)
    out = SCANS / f"{args.date}-daily"
    out.mkdir(parents=True, exist_ok=True)
    run = Run(args.date, out)
    if args.cloud:
        run.log(f"cloud: {n} files from the database")
    elif not args.summary_only:
        pull_cloud(run)
    extras = set(args.extras.split(",")) if args.extras else EXTRAS_BY_DAY.get(args.date.weekday(), set())
    extras = set() if args.no_extras else extras
    only = args.only.split(",") if args.only else ["ebay", "deals", "lego"]
    if not args.only and not args.cloud and ebay_lane_in_cloud():
        only.remove("ebay")
        run.log("eBay lane runs on Railway (config.yaml daily_scan.ebay_lane: cloud), skipped here")
    lanes = [x for x in only if x in ("ebay", "deals", "lego") and (x != "lego" or "lego" in extras)]
    if args.summary_only:
        if not args.only:
            lanes, extras = _from_steps(load(out / "steps.json"))
    else:
        run.log(f"daily scan {args.date}: lanes {lanes}, extras {sorted(extras)}")
        jobs = {"ebay": lambda: ebay_lane(run, extras), "deals": lambda: deals_lane(run), "lego": lambda: lego_lane(run)}
        with ThreadPoolExecutor(len(lanes) or 1) as ex:
            futs = {ex.submit(jobs[k]): k for k in lanes}
            for f, k in futs.items():
                try:
                    f.result()
                except Exception as e:   # one lane's bug must not lose the others' summary
                    run.log(f"lane {k} crashed: {type(e).__name__}: {e}")
                    run.steps.append({"step": f"lane {k}", "status": f"crashed: {e}", "minutes": 0})
    if args.cloud and (ROOT / "ebay_calls.json").exists():
        (out / "ebay_calls.json").write_bytes((ROOT / "ebay_calls.json").read_bytes())
    if not args.cloud:
        # The note covers every lane that ran today, here or in the cloud.
        lanes = sorted(set(lanes) | set(_from_steps(load(out / "steps.json"))[0]), key=["ebay", "deals", "lego"].index)
    write_summary(run, extras, lanes)
    if args.cloud:
        run.log(f"cloud: {scan_sync.cloud_push(db, ROOT, out, args.date)} files saved to the database")
        post_discord(run)
        db.close()


if __name__ == "__main__":
    main()
