"""Live v2 re-check of ASINs against a shop price: python tools/retail_recheck.py ASIN=price ..."""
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

want = dict(a.split("=") for a in sys.argv[1:])
db = SessionLocal()
app_cfg = get_config()
cfg = replace(DecisionConfig.from_app_config(app_cfg), min_roi=MIN_ROI, min_net_profit_pence=MIN_PROFIT)
fees = build_fee_provider(db, app_cfg)
client = keepa_client._get_client()
g = lambda v: f"£{v / 100:.2f}" if v else "-"  # noqa: E731
asins = list(want)
for i in range(0, len(asins), 25):
    for p in client.query(asins[i:i + 25], domain=keepa_client.KEEPA_DOMAIN, stats=90, history=True, offers=20,
                          buybox=True, only_live_offers=True, wait=True, progress_bar=False):
        r = assess(p, db, keepa_client, candidate_finder, cost_breakdown, cfg, fees, SizeDims)
        cost = round(float(want[r["asin"]]) * 100)
        def prof(t):   # profit at the retail cost if the max is t (the max is where profit = max(£3, 10%))
            return t + max(MIN_PROFIT, MIN_ROI * t) - cost if t else None
        ps, pw = prof(r["safe_max"]), prof(r["window_max"]) if r["window"] else None
        verdict = ("SAFE" if r["pass"] and r["safe_max"] >= cost else
                   "WINDOW" if r["pass"] and r["window"] and r["window_max"] >= cost else "no")
        print(f"{verdict:6} {r['asin']} retail {g(cost)} | safe max {g(r['safe_max'])} ({g(ps)}) window max "
              f"{g(r['window_max']) if r['window'] else '-'} ({g(pw)}) | Amazon now {g(r['amazon_now'])} bb {g(r['bb_now'])} "
              f"90d {g(r['bb_avg90'])} live {g(r['live'])} | {r['monthly']:.0f}/mo fba {r['fba']} amz {r['amazon_bb_pct']:.0f}% "
              f"{'HZ ' if r['hazmat'] else ''}{','.join(r['why'])} | {(r['title'] or '')[:50]}", flush=True)
