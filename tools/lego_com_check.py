"""LEGO.com catalogue vs Amazon on OA criteria v2.

python lego_com_check.py lego_com.txt lego_set_asins.json out.json
lego_com.txt lines: code|price_pence|list_pence|avail|max|flags|name
"""
import json
import re
import sys
from pathlib import Path
from dataclasses import replace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.scan_asin_list import _use_local_db  # noqa: E402
from tools.oa_finder import assess, MIN_ROI, MIN_PROFIT  # noqa: E402

_use_local_db()
from app import candidate_finder, keepa_client  # noqa: E402
from app.config import get_config  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.decision.engine import DecisionConfig, cost_breakdown  # noqa: E402
from app.pricing.fees import SizeDims, build_fee_provider  # noqa: E402

db = SessionLocal()
app_cfg = get_config()
cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
fees = build_fee_provider(db, app_cfg)
client = keepa_client._get_client()
g = lambda v: f"£{v / 100:.2f}" if v else "-"  # noqa: E731

sets = []
for line in open(sys.argv[1], encoding="utf-8"):
    parts = line.rstrip("\n").split("|")
    if len(parts) < 7 or not parts[1].isdigit():
        continue
    code, price, lst, avail, mx, flags, name = parts[:7]
    sets.append({"code": code, "price": int(price), "list": int(lst) if lst.isdigit() else None,
                 "avail": avail, "max": mx, "flags": flags, "name": name})
known = json.load(open(sys.argv[2], encoding="utf-8"))
print(f"{len(sets)} LEGO.com sets; {sum(s['code'] in known for s in sets)} already mapped to an ASIN", flush=True)

# 1. Map unmapped sets with a brand-filtered Keepa search (~10 tokens each). Only sets that are on
# sale, exclusive or retiring (full-price regular sets are almost always cheaper on Amazon), unless
# --all. The map is saved after every search so an interrupted run loses nothing.
ALL = "--all" in sys.argv


def priority(s):
    return (s["list"] and s["price"] < s["list"]) or "exclusive" in s["flags"] or "retiring" in s["flags"]


n_search = 0
for s in sets:
    if s["code"] in known:
        s["asins"] = known[s["code"]]
        continue
    if not ALL and not priority(s):
        s["asins"] = []
        continue
    try:
        found = client.product_finder({"title": s["code"], "brand": ["LEGO"]}, domain=keepa_client.KEEPA_DOMAIN,
                                      wait=True, n_products=3)
    except Exception as e:
        print("finder ERR", s["code"], e, flush=True)
        continue
    s["asins"] = found or []
    known[s["code"]] = s["asins"]
    n_search += 1
    json.dump(known, open(sys.argv[2], "w", encoding="utf-8"), indent=0)
    if n_search % 20 == 0:
        print(f"searched {n_search} sets (tokens left {client.tokens_left})", flush=True)
print(f"searched {n_search} sets", flush=True)

# 2. Cheap screen: stage-1 90-day price, keep where LEGO.com is under 85% of it (or unknown).
pairs = [(s, a) for s in sets for a in s["asins"]]
s1 = {}
asins = sorted({a for _, a in pairs})
for i in range(0, len(asins), 100):
    s1.update(keepa_client.stage1_screen(db, asins[i:i + 100], is_ean=False))
todo = {}
for s, a in pairs:
    r = s1.get(a)
    if r is None:
        continue
    t = (r.title or "")
    if s["code"] not in t or re.search(r"compatib|light kit|led light|lighting kit|display case", t, re.I):
        continue   # not the set itself
    est = r.est_sell_price_pence
    if est is None or s["price"] <= 0.85 * est:
        todo[a] = s
print(f"{len(pairs)} set/ASIN pairs; {len(todo)} under 85% of the 90-day price -> full v2 check", flush=True)

# 3. Full v2 check.
out = []
keys = list(todo)
for i in range(0, len(keys), 25):
    for p in client.query(keys[i:i + 25], domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                          buybox=True, only_live_offers=True, wait=True, progress_bar=False):
        a = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
        s = todo[a["asin"]]
        cost = s["price"]

        def prof(t):
            return t + max(MIN_PROFIT, MIN_ROI * t) - cost if t else None

        safe_ok = bool(a["safe_max"] and a["safe_max"] >= cost)
        win_ok = bool(a["window"] and a["window_max"] and a["window_max"] >= cost)
        v = ("SAFE" if a["pass"] and safe_ok else "WINDOW" if a["pass"] and win_ok
             else "CHEAP_FAILS" if safe_ok or win_ok else "no")
        keep = ("safe_max", "window_max", "window", "pass", "why", "monthly", "fba", "amazon_now", "bb_now",
                "bb_avg90", "live", "amazon_bb_pct", "hazmat", "rank", "drops30", "title")
        row = {**s, "asin": a["asin"], **{k: a.get(k) for k in keep}, "verdict": v,
               "profit_safe": prof(a["safe_max"]), "profit_window": prof(a["window_max"]) if a["window"] else None}
        out.append(row)
        if v != "no":
            print(f"{v:11} {s['code']:7} {a['asin']} LEGO.com {g(cost)} (list {g(s['list'])}, {s['avail']}, max {s['max']}) | "
                  f"safe {g(a['safe_max'])} ({g(row['profit_safe'])}) win {g(a['window_max']) if a['window'] else '-'} "
                  f"({g(row['profit_window'])}) | amz {g(a['amazon_now'])} bb {g(a['bb_now'])} 90d {g(a['bb_avg90'])} "
                  f"live {g(a['live'])} | {a['monthly']:.0f}/mo fba {a['fba']} drops {a.get('drops30')} "
                  f"{'HZ ' if a['hazmat'] else ''}{','.join(a['why'])} | {s['name'][:40]}", flush=True)
order = {"SAFE": 0, "WINDOW": 1, "CHEAP_FAILS": 2, "no": 3}
out.sort(key=lambda r: (order[r["verdict"]], -((r["profit_safe"] or 0))))
json.dump(out, open(sys.argv[3], "w", encoding="utf-8"), indent=1, default=str)
print(f"done: {sum(r['verdict'] == 'SAFE' for r in out)} SAFE, {sum(r['verdict'] == 'WINDOW' for r in out)} WINDOW, "
      f"{sum(r['verdict'] == 'CHEAP_FAILS' for r in out)} CHEAP_FAILS of {len(out)}", flush=True)
