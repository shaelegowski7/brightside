"""Online arbitrage for one brand the account can already sell: every Amazon
UK listing of the brand that clears the candidate finder's filters, scored
by the engine, then priced at UK retail on Google Shopping.

    railway run -- python tools/brand_oa.py <brand> <out_dir>

Written for LEGO (approved 2026-10-06): retailers discount sets through
Oct-Nov and Amazon prices climb in December, and 5-digit set numbers make
shop listings easy to match. Writes <brand>_oa.json to out_dir, resumable:
discovery, scoring and retail results are each saved as they complete.
"""
import json
import os
import re
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.scan_asin_list import _use_local_db  # noqa: E402


def main(brand: str, out_dir: Path) -> None:
    _use_local_db()
    from app import candidate_finder, keepa_client
    from app.config import get_config
    from app.database import SessionLocal
    from app.decision.engine import DecisionConfig
    from app.pricing.fees import build_fee_provider
    from tools import retail_check

    out = out_dir / f"{re.sub(r'[^a-z0-9]+', '_', brand.lower())}_oa.json"
    state = json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}
    save = lambda: out.write_text(json.dumps(state, indent=1), encoding="utf-8")  # noqa: E731

    db = SessionLocal()
    app_cfg = get_config()
    cfg = DecisionConfig.from_app_config(app_cfg)
    finder_cfg = dict(app_cfg.get("candidate_finder") or {})

    if "asins" not in state:
        asins, page = [], 0
        while True:
            params = candidate_finder._build_finder_params({**finder_cfg, "page": page}, cfg)
            params.pop("rootCategory", None)          # a brand spans categories
            params["brand"] = [brand]
            found = keepa_client.find_asins(db, params, finder_cfg.get("max_results", 50))
            new = [a for a in found if a not in asins]
            asins += new
            print(f"[OA] finder page {page}: {len(found)} ({len(asins)} total)", flush=True)
            if len(found) < finder_cfg.get("max_results", 50) or not new:
                break
            page += 1
        state["asins"] = asins
        save()

    scored = state.setdefault("scored", {})
    fees = build_fee_provider(db, app_cfg)
    todo = [a for a in state["asins"] if a not in scored]
    for i in range(0, len(todo), 50):
        batch = todo[i:i + 50]
        found = {c.asin: asdict(c) for c in candidate_finder.score_asins(db, batch, app_cfg, cfg, fees)}
        for a in batch:
            scored[a] = found.get(a)                  # None: failed a rule or no target price
        save()
        print(f"[OA] scored {len(state['asins']) - len(todo) + i + len(batch)}/{len(state['asins'])}", flush=True)

    passes = [c for c in scored.values() if c]
    sellable = [c for c in passes if not c.get("gating")]   # Candidate.gating is None when open
    print(f"[OA] {len(passes)} pass the rules, {len(sellable)} you can sell now", flush=True)

    retail = state.setdefault("retail", {})
    key = os.environ["SCRAPERAPI_KEY"]
    for n, c in enumerate([c for c in sellable if c["asin"] not in retail], 1):
        row = {**c, "keepa_title": c["title"], "brand": brand}
        retail[c["asin"]] = retail_check.check(row, key)
        if n % 10 == 0:
            save()
            print(f"[OA] retail checked {n}", flush=True)
    save()

    counts: dict[str, int] = {}
    for r in retail.values():
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print(f"[OA] retail: {counts}", flush=True)
    for c in sorted(sellable, key=lambda c: -(c.get("est_monthly_sales") or 0)):
        r = retail.get(c["asin"]) or {}
        if r.get("verdict") in ("buy", "close"):
            b = r["best"]
            print(f"[OA] {r['verdict'].upper():5} {c['asin']} sells £{c['buybox_price_pence'] / 100:.2f} "
                  f"max £{c['target_buy_price_pence'] / 100:.2f} {int(c.get('est_monthly_sales') or 0)}/mo "
                  f"| {c['title'][:60]} -> {b['retailer']} £{b['price_pence'] / 100:.2f}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], Path(sys.argv[2]))
