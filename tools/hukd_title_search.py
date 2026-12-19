"""Title-search HUKD posts on Keepa, cheap-screen, then full v2 check.

python hukd_search.py terms.txt out.json [--smart]
terms.txt lines: term | price | shop | must-contain (optional)

--smart: the term is a shop's full product name (Argos, Smyths); match it
with tools/title_match.py (short keyword queries, best-scoring candidate)
instead of one Product Finder query on the whole name. must-contain is
ignored; a match needs title_match.MIN_SCORE of the name's words.
"""
import json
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
from app.matching import title_search_cache  # noqa: E402
from tools import title_match  # noqa: E402

SMART = "--smart" in sys.argv

db = SessionLocal()
app_cfg = get_config()
cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
fees = build_fee_provider(db, app_cfg)
client = keepa_client._get_client()
g = lambda v: f"£{v / 100:.2f}" if v else "-"  # noqa: E731

rows = []
for line in open(sys.argv[1], encoding="utf-8"):
    if not line.strip():
        continue
    parts = [p.strip() for p in line.split("|")] + [""] * 4
    term, price, shop, must = parts[:4]
    rows.append({"term": term, "price": round(float(price) * 100), "shop": shop, "must": must})

found = {}
if SMART:
    title_match.set_corpus([r["term"] for r in rows])
for r in rows:
    if SMART:
        try:
            s1, sc, q = title_match.match(db, client, r["term"])
        except Exception as e:
            db.rollback()
            print("ERR", r["term"], e, flush=True)
            continue
        if not s1:
            print(f"NOMATCH {r['term']}  [query: {q}]", flush=True)
            continue
        est = s1.est_sell_price_pence
        ratio = r["price"] / est if est else None
        ok = sc >= title_match.MIN_SCORE
        r.update(asin=s1.asin, ktitle=s1.title or "", est=est, ratio=ratio, ok=ok, score=round(sc, 2))
        rs = f"({ratio:.0%})" if ratio else ""
        print(f"{'OK ' if ok else 'WEAK'} {sc:.2f} {s1.asin} {g(r['price'])} vs 90d {g(est)} {rs} | "
              f"{r['term'][:45]} -> {(s1.title or '')[:70]}  [query: {q}]", flush=True)
        if ok:
            found.setdefault(s1.asin, r)
        continue
    try:
        hit, cached = title_search_cache.get_cached(db, r["term"])
        if hit and cached:
            s1 = keepa_client.stage1_screen(db, [cached], is_ean=False).get(cached)
        elif hit:
            s1 = None
        else:
            s1 = keepa_client.search_by_term(db, r["term"])
            title_search_cache.record(db, r["term"], s1.asin if s1 else None)
    except Exception as e:
        db.rollback()
        print("ERR", r["term"], e, flush=True)
        continue
    if not s1:
        print(f"NOMATCH {r['term']}", flush=True)
        continue
    t = s1.title or ""
    m = r["must"].lower()
    ok = (not m) or m in t.lower() or m in t.lower().replace(" ", "")
    est = s1.est_sell_price_pence
    ratio = r["price"] / est if est else None
    r.update(asin=s1.asin, ktitle=t, est=est, ratio=ratio, ok=ok)
    rs = f"({ratio:.0%})" if ratio else ""
    print(f"{'OK ' if ok else 'BAD'} {s1.asin} {g(r['price'])} vs 90d {g(est)} {rs} | {r['term'][:40]} -> {t[:70]}", flush=True)
    if ok:
        found.setdefault(s1.asin, r)

todo = [a for a, r in found.items() if r["ratio"] is None or r["ratio"] <= 0.85]
print(f"== {len(found)} matched, {len(todo)} under 85% of the 90-day price -> full check", flush=True)
out = []
for i in range(0, len(todo), 25):
    for p in client.query(todo[i:i + 25], domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                          buybox=True, only_live_offers=True, wait=True, progress_bar=False):
        a = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
        r = found[a["asin"]]
        cost = r["price"]

        def prof(t):
            return t + max(MIN_PROFIT, MIN_ROI * t) - cost if t else None

        ps, pw = prof(a["safe_max"]), (prof(a["window_max"]) if a["window"] else None)
        safe_ok = bool(a["safe_max"] and a["safe_max"] >= cost)
        win_ok = bool(a["window"] and a["window_max"] and a["window_max"] >= cost)
        v = ("SAFE" if a["pass"] and safe_ok else "WINDOW" if a["pass"] and win_ok
             else "CHEAP_FAILS" if safe_ok or win_ok else "no")
        keep = ("safe_max", "window_max", "window", "pass", "why", "monthly", "fba", "amazon_now", "bb_now",
                "bb_avg90", "live", "amazon_bb_pct", "hazmat", "brand", "rank", "drops30")
        out.append({**r, **{k: a.get(k) for k in keep}, "verdict": v, "profit_safe": ps, "profit_window": pw})
        print(f"{v:11} {a['asin']} {r['shop'][:18]:18} {g(cost)} | safe {g(a['safe_max'])} ({g(ps)}) "
              f"win {g(a['window_max']) if a['window'] else '-'} ({g(pw)}) | amz {g(a['amazon_now'])} "
              f"bb {g(a['bb_now'])} 90d {g(a['bb_avg90'])} | {a['monthly']:.0f}/mo fba {a['fba']} "
              f"drops {a.get('drops30')} {'HZ ' if a['hazmat'] else ''}{','.join(a['why'])} | {(a['title'] or '')[:45]}",
              flush=True)
json.dump(out, open(sys.argv[2], "w", encoding="utf-8"), indent=1, default=str)
print("done", flush=True)
