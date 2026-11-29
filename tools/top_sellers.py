"""Which third-party sellers win the buy box across a list of ASINs, as
storefront links for Tactical Arbitrage's reverse search ("storefront
stalking"): a UK seller who keeps winning on products that pass our rules
is very likely sourcing the same kind of stock.

    python tools/top_sellers.py <asins.txt> <out.json> [min_share=10]

Uses stats + buybox only (no offers): Keepa returns stats.buyBoxStats, each
seller's 90-day share of the buy box, at ~3 tokens a product instead of the
~13 an offers=20 lookup costs. Seller names and countries come from one
seller lookup per seller (~1 token each).
"""
import collections
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")

from app import keepa_client  # noqa: E402

AMAZON_UK = keepa_client.AMAZON_UK_SELLER_ID


def main(asins_path: Path, out_path: Path, min_share: float = 10.0) -> None:
    asins = [a.strip() for a in asins_path.read_text().splitlines() if a.strip()]
    client = keepa_client._get_client()
    wins: dict[str, list] = collections.defaultdict(list)
    for i in range(0, len(asins), 100):
        batch = asins[i:i + 100]
        products = client.query(batch, domain=keepa_client.KEEPA_DOMAIN, stats=90, buybox=True,
                                history=False, wait=True, progress_bar=False)
        for p in products:
            for sid, st in ((p.get("stats") or {}).get("buyBoxStats") or {}).items():
                share = st.get("percentageWon") or 0
                if sid != AMAZON_UK and share >= min_share:
                    wins[sid].append({"asin": p.get("asin"), "share": round(share, 1),
                                      "title": (p.get("title") or "")[:80], "brand": p.get("brand")})
        print(f"[SELLERS] {min(i + 100, len(asins))}/{len(asins)} products, tokens left {client.tokens_left}", flush=True)

    top = sorted(wins, key=lambda s: -len(wins[s]))[:60]
    info = client.seller_query(top, domain=keepa_client.KEEPA_DOMAIN, wait=True) or {}
    rows = []
    for sid in top:
        si = info.get(sid) or {}
        address = si.get("address") or []
        rows.append({
            "seller_id": sid,
            "name": si.get("sellerName") or si.get("businessName"),
            "country": address[-1] if address else None,
            "products_won": len(wins[sid]),
            "brands": [b for b, _ in collections.Counter(w["brand"] for w in wins[sid]).most_common(6)],
            "storefront": f"https://www.amazon.co.uk/s?me={sid}&marketplaceID=A1F83G8C2ARO7P",
            "wins": wins[sid],
        })
    out_path.write_text(json.dumps(rows, indent=1), encoding="utf-8")
    for r in rows:
        if r["country"] == "GB":
            print(f"[SELLERS] {r['products_won']:3} {r['seller_id']} {r['name']!s:30.30} {', '.join(map(str, r['brands'][:4]))}",
                  flush=True)


if __name__ == "__main__":
    args = [a for a in sys.argv[1:]]
    if len(args) < 2:
        sys.exit(__doc__)
    main(Path(args[0]), Path(args[1]), float(args[2]) if len(args) > 2 else 10.0)
