"""Every live HotUKDeals post, marking the ones deals_v2.py matched.

python tools/hukd_posts.py <deals_v2.json> <hukd_posts.json>
"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.deals_v2 import EXTRA_TAGS, SKIP_MERCHANTS
from app.config import get_config
from app.sources.hotukdeals import HotUKDealsAdapter
cfg = get_config()
matched = {f.get("shop_title") for f in json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))}
feeds = [f["url"] for f in cfg["hukd"]["feeds"]] + ["https://www.hotukdeals.com/rss/new"] + [f"https://www.hotukdeals.com/rss/tag/{t}" for t in EXTRA_TAGS]
blocked = {m.lower() for m in cfg["hukd"].get("merchant_blocklist", [])} | SKIP_MERCHANTS
raws = {}
for u in feeds:
    try:
        for r in HotUKDealsAdapter(u).poll():
            if (r.retailer or "").lower() in blocked or not 300 <= r.buy_price_pence <= 15000:
                continue
            raws.setdefault(r.url, (r, u.rsplit("/", 1)[-1]))
    except Exception as e:
        print("ERR", u, e)
out = [{"title": r.title, "retailer": r.retailer, "price": r.buy_price_pence, "url": r.url, "feed": f, "matched": r.title in matched} for r, f in raws.values()]
Path(sys.argv[2]).write_text(json.dumps(out, indent=1), encoding="utf-8")
print(len(out), "posts,", sum(o["matched"] for o in out), "matched")
for o in sorted(out, key=lambda o: o["feed"]):
    if not o["matched"]:
        print(f"{o['price']/100:7.2f} | {(o['retailer'] or '-')[:18]:18} | {o['title'][:90]}")
