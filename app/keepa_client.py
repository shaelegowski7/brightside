"""Two-stage Keepa lookup wrapper (spec: "Keepa usage — two-stage lookup").

Stage 1 is a cheap stats-only screen (~1-2 tokens): kill obviously-bad deals
using cached price/rank history before spending real tokens. Stage 2
(offers=20, ~13 tokens) is reserved for stage-1 survivors and is the
authoritative source for the decision engine's buy-box/offer-count inputs.

Field mapping is grounded in the installed `keepa` package's typed models
(keepa.models.backend.Stats/Product, and the Product.CsvType index ordering
read directly from the library source — see CsvType index constants below)
since no live API key was available at build time. categoryTree[0] as "the"
category still carries residual uncertainty, flagged inline where it's used.

stats.buyBoxIsAmazon was the original Amazon-on-listing signal but turned
out to be wrong: verified live 2026-07-28 against B0BXX8X7DM (a paint
listing a manual QA pass caught as a false-negative miss) — buyBoxIsAmazon
was False because a 3rd-party FBM seller happened to hold the buy box at
that exact moment, while Amazon still had a live FBA/Prime/New offer sitting
on the same ASIN. buyBoxIsAmazon only reflects the instantaneous buy-box
winner, which rotates; it understates real Amazon-competition risk, since
Amazon can reclaim the buy box at any time even while briefly behind. See
`_amazon_has_new_offer` for the offers-array check that replaced it.

fbaFees.pickAndPackFee confirmed live 2026-07-21 against a real matched
product (B00HER8E5A, DEWALT multi-tool): {"lastUpdate": ..., "pickAndPackFee":
330} — pence, same convention as every other Keepa money field here. This is
Keepa's own fee computed from the catalog's actual package weight/dims
against Amazon's published FBA rate card — meaningfully more trustworthy
than the config-table flat size-tier guess in pricing/fees.py, and it's part
of the base product payload (not gated behind `offers`), so it's effectively
free. Used to avoid the SP-API getMyFeesEstimate cost/eligibility bar
(Pro-seller developer registration + ongoing fee) for this one component;
referral fee and gating still aren't SP-API-backed — see pricing/fees.py.
"""
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import keepa
import requests
from sqlalchemy.orm import Session
from urllib3.exceptions import ProtocolError

from . import keepa_cache, models, sales_model
from .config import get_config, get_settings
from .decision.engine import DecisionConfig, FeeInput, ScoreInput
from .pricing.fees import FeeProvider

KEEPA_DOMAIN = "GB"   # Keepa's domain code for the UK marketplace — NOT "UK"

_QUERY_RETRIES = 3
_QUERY_RETRY_DELAY_S = 10


_KEY_IN_URL_RE = re.compile(r"key=[^&\s)'\"]+")


def _redact_key(text: str) -> str:
    """Keepa takes the API key in the query string and requests quotes the
    whole URL in its connection errors, so without this the key lands in
    every scan log (12 Dec 2026: crawl_bq.log in the vault)."""
    return _KEY_IN_URL_RE.sub("key=***", text)


def _query_with_retry(client, *args, **kwargs):
    """keepa's underlying requests session has dropped the connection
    ("Remote end closed connection without response") after sitting idle
    through a long token-wait — observed twice in a row during a real
    multi-hour scan (ancientwisdom, 2026-09-05), each time killing the
    whole process and needing a manual relaunch. A few bare retries are
    enough since it's a transient connection issue, not a bad request.

    Catching only ConnectionError was not enough: the novanex scan
    (2026-09-06) still died twice, both times immediately after a long
    token-wait, with the runner reporting a bare exit 1. A socket that
    dies mid-response surfaces as ChunkedEncodingError or a raw urllib3
    ProtocolError rather than ConnectionError, and a stale connection
    that accepts the request then stalls raises Timeout — none of which
    the original clause caught. All of them mean the same thing here (the
    idle socket is gone, retry on a fresh one), so match the broad
    RequestException and let genuinely bad requests fail on the last
    attempt like before. Backoff is linear rather than flat so a Keepa-
    side blip gets progressively more room instead of three fast retries.
    """
    for attempt in range(_QUERY_RETRIES):
        try:
            return client.query(*args, **kwargs)
        except (requests.exceptions.RequestException, ProtocolError) as e:
            msg = _redact_key(str(e))
            if attempt == _QUERY_RETRIES - 1:
                raise type(e)(msg) from None
            delay = _QUERY_RETRY_DELAY_S * (attempt + 1)
            print(f"[KEEPA] query failed ({type(e).__name__}: {msg}), "
                  f"retry {attempt + 1}/{_QUERY_RETRIES - 1} in {delay}s")
            time.sleep(delay)

# Product.CsvType indices into stats.current / stats.avg90 (etc), read from
# the installed keepa package's CsvType enum (declaration order == index).
_IDX_NEW = 1
_IDX_SALES_RANK = 3
_IDX_NEW_FBA = 10
_IDX_COUNT_NEW = 11
_IDX_BUY_BOX_SHIPPING = 18
_IDX_COUNT_NEW_FBA = 34
_IDX_AMAZON = 0

AMAZON_UK_SELLER_ID = "A3P5ROKL5A1OLE"
_KEEPA_EPOCH = datetime(2011, 1, 1, tzinfo=timezone.utc)   # Keepa time = minutes since this
_DAY_MINUTES = 24 * 60

_client: "keepa.Keepa | None" = None
_seller_name_cache: dict[str, tuple[str, ...]] = {}
_seller_country_cache: dict[str, str | None] = {}

# keepa's own default is 10s, which a batched stage2_full sits right on top
# of: a 50-ASIN offers=20 query measured ~10s against the live API
# (2026-08-29), so it fails intermittently and a 100-ASIN batch -- which
# stage2_full's own docstring invites -- fails reliably. In production this
# surfaced as "processing error: ... Read timed out. (read timeout=10.0)"
# in the scheduler logs, silently losing every item in the batch. Matches
# the 60s used for the ScraperAPI proxy in sources/scraperapi.py.
_REQUEST_TIMEOUT_S = 60.0


def _get_client() -> "keepa.Keepa":
    global _client
    if _client is None:
        _client = keepa.Keepa(get_settings().keepa_api_key, timeout=_REQUEST_TIMEOUT_S)
    return _client


def _log_tokens(db: Session, stage: str, item_count: int, tokens_before: int, tokens_after: int) -> None:
    consumed = tokens_before - tokens_after
    note = None
    if consumed < 0:
        # wait=True can block and let tokens regenerate mid-call, so a
        # negative diff means we can't isolate this call's true cost.
        note = "refilled_during_wait, cost approximate"
    db.add(models.TokenLog(
        stage=stage,
        item_count=item_count,
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        tokens_consumed=consumed,
        note=note,
    ))
    db.commit()
    print(f"[KEEPA] {stage}: {item_count} item(s), tokens {tokens_before}->{tokens_after} (cost~{consumed})")


def _csv_value(arr: list | None, idx: int) -> float | None:
    if not arr or len(arr) <= idx:
        return None
    v = arr[idx]
    return None if v is None or v < 0 else v   # -1/-2 in Keepa CSV data means "no value"


def _category_name(product: dict) -> str | None:
    # Assumption: categoryTree is root-first, so index 0 is the broad
    # top-level category matching config.yaml's coarse category names.
    tree = product.get("categoryTree") or []
    return tree[0]["name"] if tree else None


def _amazon_has_new_offer(product: dict) -> bool:
    """True if Amazon has a live new-condition offer on this ASIN, buy box
    or not (condition==1 per Keepa's offer schema; confirmed live 2026-07-28
    against B0BXX8X7DM alongside a used-condition 3rd-party offer at
    condition==2, matching Keepa's documented New/Used-LikeNew/... ordering).
    See the module docstring for why this replaced stats.buyBoxIsAmazon.

    Only offers listed in liveOffersOrder count: Keepa keeps dead offers in
    the array, and B000T8Z6QQ was wrongly rejected on an Amazon offer last
    seen two months earlier (checked live 2026-10-01). Payloads without
    liveOffersOrder fall back to every offer."""
    offers = product.get("offers") or []
    live = product.get("liveOffersOrder")
    candidates = [offers[i] for i in live if 0 <= i < len(offers)] if live is not None else offers
    return any(o.get("isAmazon") and o.get("condition") == 1 for o in candidates)


def _fba_fulfilment_fee_pence(product: dict) -> int | None:
    fba_fees = product.get("fbaFees") or {}
    fee = fba_fees.get("pickAndPackFee")
    return fee if fee is not None and fee >= 0 else None


def _rank_history_days(product: dict) -> int | None:
    tracking_since = product.get("trackingSince")
    if not isinstance(tracking_since, datetime):
        return None
    since = tracking_since if tracking_since.tzinfo else tracking_since.replace(tzinfo=timezone.utc)
    return max((datetime.now(timezone.utc) - since).days, 0)


def _seller_history(product: dict) -> tuple[int | None, int | None]:
    """(distinct seller IDs ever seen, peak new-offer count ever) over the
    ASIN's whole Keepa history, for the private-label flag in
    decision/engine.py. Seller IDs come from both the offers array and
    buyBoxSellerIdHistory (flat [time, sellerId, ...]; IDs starting "-" are
    Keepa's no-seller markers). The count history is kept as a second leg
    because Keepa drops old offers from the array: B09QFDYYPQ showed one
    seller ID but a peak of 2 offers (checked live 2026-09-30). None means
    the payload had no data, not zero sellers."""
    ids = {o["sellerId"] for o in (product.get("offers") or []) if o.get("sellerId")}
    bb = product.get("buyBoxSellerIdHistory") or []
    ids |= {s for s in bb[1::2] if isinstance(s, str) and s and not s.startswith("-")}

    csv = product.get("csv") or []
    history = csv[_IDX_COUNT_NEW] if len(csv) > _IDX_COUNT_NEW and csv[_IDX_COUNT_NEW] else []
    counts = [v for v in history[1::2] if v is not None and v >= 0]
    return (len(ids) if ids else None), (max(counts) if counts else None)


def _keepa_now() -> int:
    return int((datetime.now(timezone.utc) - _KEEPA_EPOCH).total_seconds() // 60)


def _value_at(history: list, at: int) -> int | None:
    """Last value recorded at or before Keepa minute `at` in a flat
    [time, value, ...] history; None if there was none or it was -1."""
    value = None
    for t, v in zip(history[0::2], history[1::2]):
        if t > at:
            break
        value = v
    return value if value is not None and value >= 0 else None


def _time_weighted_avg(history: list, since: int, now: int, min_coverage: int = 0) -> float | None:
    """Mean of a flat [time, value, ...] history over [since, now], each value
    weighted by how long it held. -1 (no data) spans are skipped, and None is
    returned unless real data covers at least `min_coverage` minutes."""
    pairs = list(zip(history[0::2], history[1::2]))
    total = weight = 0.0
    for i, (t, v) in enumerate(pairs):
        end = pairs[i + 1][0] if i + 1 < len(pairs) else now
        start = max(t, since)
        if end <= start or v is None or v < 0:
            continue
        total += v * (end - start)
        weight += end - start
    return total / weight if weight and weight >= min_coverage else None


def _amazon_instock_pct_90(stats: dict) -> float | None:
    """0-1 share of the last 90 days Amazon itself had stock. Keepa reports
    the out-of-stock percentage per CsvType; index 0 is Amazon (checked live
    2026-10-01: Emtrix 100 = never in stock, the LEGO 72036 set 16)."""
    oos = (stats.get("outOfStockPercentage90") or [None])[_IDX_AMAZON]
    return None if oos is None or oos < 0 else (100 - oos) / 100


def _sellers_active_since(product: dict, since: int) -> int | None:
    ids = {o["sellerId"] for o in (product.get("offers") or [])
           if o.get("sellerId") and (o.get("lastSeen") or 0) >= since}
    # Keepa sends this history as all strings, times included.
    bb = product.get("buyBoxSellerIdHistory") or []
    ids |= {s for t, s in zip(bb[0::2], bb[1::2])
            if int(t) >= since and isinstance(s, str) and s and not s.startswith("-")}
    return len(ids) if ids else None


def main_seller_id(product: dict) -> str | None:
    """Current buy-box holder, else the most recent one on record."""
    current = (product.get("stats") or {}).get("buyBoxSellerId")
    if isinstance(current, str) and current and not current.startswith("-"):
        return current
    bb = product.get("buyBoxSellerIdHistory") or []
    return next((s for s in reversed(bb[1::2])
                 if isinstance(s, str) and s and not s.startswith("-")), None)


def _norm(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _brand_matches_seller(brand: str | None, seller_names: tuple[str, ...]) -> bool | None:
    """True when the brand is selling its own listing ("Nespresso" vs
    "Nespresso UK Ltd", checked live 2026-10-01). None when either side is
    unknown or the brand is too short to compare safely."""
    b = _norm(brand)
    names = [n for n in map(_norm, seller_names) if len(n) >= 3]
    if len(b) < 3 or not names:
        return None
    return any(b in n or n in b for n in names)


def _lookup_seller_names(db: Session, client, seller_ids: set[str]) -> None:
    """Fills _seller_name_cache (~1 token per new seller). A failed lookup
    leaves the warning unknown rather than failing the batch."""
    missing = sorted(seller_ids - _seller_name_cache.keys() - {AMAZON_UK_SELLER_ID})
    if not missing:
        return
    tokens_before = client.tokens_left
    try:
        sellers = client.seller_query(missing, domain=KEEPA_DOMAIN, wait=True) or {}
    except Exception as e:
        print(f"[KEEPA] seller lookup failed ({type(e).__name__}: {e})")
        return
    _log_tokens(db, "seller_lookup", len(missing), tokens_before, client.tokens_left)
    for sid in missing:
        info = sellers.get(sid) or {}
        _seller_name_cache[sid] = tuple(n for n in (info.get("sellerName"), info.get("businessName")) if n)
        address = info.get("address") or []
        _seller_country_cache[sid] = address[-1] if address else None   # ISO code, last line (GB, CN, HK...)


def _referral_fee_percentage(product: dict) -> float | None:
    # Percentage points (e.g. 13.0 == 13%), NOT a 0-1 fraction — confirmed
    # live 2026-07-23 against B00HER8E5A (referralFeePercentage: 13.0).
    pct = product.get("referralFeePercentage")
    return float(pct) if pct is not None and pct >= 0 else None


def _latest_valid_rank(history: list) -> int | None:
    """`history` is Keepa's flat [timestamp, rank, timestamp, rank, ...]
    array for one category's rank-over-time (product['salesRanks'][catId]).
    Returns the most recent non-negative rank."""
    pairs = list(zip(history[0::2], history[1::2]))
    for _, rank in reversed(pairs):
        if rank is not None and rank >= 0:
            return int(rank)
    return None


def _leaf_category(product: dict) -> tuple[int | None, int | None]:
    """Returns (leaf_cat_id, leaf_rank) for the velocity gate's rank-
    percentile leg (see decision/engine.py). `categoryTree[0]` (root) is
    what the rest of this module uses for the coarse rank-threshold filter
    and referral-fee bucket, but it's far too coarse a denominator for a
    genuine "top N% of category" claim -- confirmed live 2026-07-23:
    category_lookup on a root catId returned productCount 22.3M (top 2% ==
    rank <=~446,900, looser than even the existing default_rank_threshold),
    vs 4,861 for the product's actual leaf category ("Oscillating Tools").

    `product['salesRanks']` carries rank history keyed by catId for
    multiple category levels (not just root, and not always exactly the
    categoryTree entries either -- some keys there aren't in categoryTree at
    all, likely cross-listed categories). Walking categoryTree deepest-first
    and taking the first catId that's also a salesRanks key reliably picks
    the true leaf without pulling in those unrelated cross-listings."""
    tree = product.get("categoryTree") or []
    sales_ranks = product.get("salesRanks") or {}
    if not tree or not sales_ranks:
        return None, None
    for entry in reversed(tree):
        cat_id = entry.get("catId") if isinstance(entry, dict) else None
        if cat_id is None:
            continue
        history = sales_ranks.get(str(cat_id))
        if not history:
            continue
        rank = _latest_valid_rank(history)
        if rank is not None:
            return cat_id, rank
    return None, None


@dataclass
class Stage1Result:
    asin: str
    title: str | None
    category: str | None
    sales_rank: int | None
    est_sell_price_pence: int | None   # optimistic proxy — NOT a confirmed buy box
    rank_history_days: int | None


@dataclass
class Stage2Result:
    asin: str
    title: str | None
    category: str | None
    sales_rank: int | None
    buybox_price_pence: int | None
    amazon_on_listing: bool
    fba_offer_count: int
    lowest_fba_offer_pence: int | None
    est_monthly_sales: float | None
    buybox_avg_90d_pence: int | None
    rank_history_days: int | None
    hazmat: bool
    package_weight_kg: float | None
    package_longest_cm: float | None
    package_dims_sum_cm: float | None
    fba_fulfilment_fee_pence: int | None   # Keepa's own fee for this ASIN's real dims/weight; None if unavailable
    referral_fee_percentage: float | None   # Keepa's own referral %, percentage points (13.0 == 13%); None if unavailable
    leaf_category_id: int | None   # deepest categoryTree catId with its own salesRanks entry -- see _leaf_category
    leaf_category_rank: int | None   # most recent rank within leaf_category_id, for the velocity gate's percentile leg
    est_monthly_sales_source: str | None = None   # "keepa_confirmed" (real monthlySold badge) or None; kept so stored rows distinguish from pre-2026-10-01 "rank_drop_proxy" ones
    distinct_sellers_ever: int | None = None   # see _seller_history
    max_new_offers_ever: int | None = None
    sales_rank_avg90: int | None = None
    leaf_rank_avg90: int | None = None   # time-weighted, within leaf_category_id
    buybox_avg_30d_pence: int | None = None
    amazon_instock_pct_90: float | None = None   # 0-1, see _amazon_instock_pct_90
    fba_offer_count_30d_ago: int | None = None
    sellers_active_90d: int | None = None
    brand_matches_main_seller: bool | None = None
    is_variation: bool = False
    sales_rank_avg30: int | None = None
    model_monthly_sales: float | None = None   # rank -> sales estimate, see app/sales_model.py
    # For the sourcing lookup, so it can run off cached results:
    brand: str | None = None
    eans: list | None = None
    main_seller_country: str | None = None   # ISO code from the seller lookup (GB, CN, HK...)
    top_buybox_share_90: float | None = None   # 0-100, largest single seller's buy-box share
    ships_from_china: bool = False


def _stage1_from_product(product: dict) -> Stage1Result:
    stats = product.get("stats") or {}
    avg90 = stats.get("avg90")
    current = stats.get("current")
    est_sell = _csv_value(avg90, _IDX_BUY_BOX_SHIPPING) or _csv_value(avg90, _IDX_NEW)
    return Stage1Result(
        asin=product["asin"],
        title=product.get("title"),
        category=_category_name(product),
        sales_rank=_csv_value(current, _IDX_SALES_RANK),
        est_sell_price_pence=int(est_sell) if est_sell is not None else None,
        rank_history_days=_rank_history_days(product),
    )


def _query_stage1(db: Session, codes: list[str], is_asin: bool, label: str) -> list[dict]:
    client = _get_client()
    tokens_before = client.tokens_left
    products = _query_with_retry(
        client, codes, domain=KEEPA_DOMAIN, stats=90, offers=None,
        product_code_is_asin=is_asin, wait=True,
    )
    _log_tokens(db, label, len(codes), tokens_before, client.tokens_left)
    return products


def stage1_by_code(db: Session, codes: list[str], label: str = "stage1_screen",
                   max_age_days: float | None = None) -> dict[str, tuple[str, Stage1Result]]:
    """Barcode -> (ASIN, stage-1 result), read through the Keepa cache.
    Codes Keepa has no product for are remembered too, so a rescan of the
    same catalogue doesn't pay to learn that again. Batch up to 100."""
    age = keepa_cache.max_age("market", max_age_days)
    code_age = keepa_cache.max_age("code_map", max_age_days)
    known = keepa_cache.get_codes(db, codes, code_age)
    cached = keepa_cache.get(db, 1, [a for a in known.values() if a], age, Stage1Result)
    out = {c: (a, cached[a]) for c, a in known.items() if a and a in cached}
    to_query = [c for c in codes if c not in known or (known[c] and known[c] not in cached)]
    if not to_query:
        return out

    wanted = set(to_query)
    found: dict[str, tuple[str, Stage1Result]] = {}
    fresh: dict[str, Stage1Result] = {}
    for product in _query_stage1(db, to_query, is_asin=False, label=label):
        if not product.get("asin"):
            continue
        hits = [c for c in (product.get("eanList") or []) + (product.get("upcList") or []) if c in wanted]
        if not hits:
            continue
        s1 = _stage1_from_product(product)
        fresh[s1.asin] = s1
        for c in hits:
            found[c] = (s1.asin, s1)
    keepa_cache.put(db, 1, fresh)
    keepa_cache.put_codes(db, {c: found[c][0] if c in found else None for c in to_query})
    out.update(found)
    return out


def stage1_screen(db: Session, codes: list[str], is_ean: bool,
                  max_age_days: float | None = None) -> dict[str, Stage1Result]:
    """`codes` are EANs when is_ean else ASINs; results keyed by ASIN. Read
    through the Keepa cache. Batch up to 100 per call."""
    if is_ean:
        return {asin: s1 for asin, s1 in stage1_by_code(db, codes, max_age_days=max_age_days).values()}
    cached = keepa_cache.get(db, 1, codes, keepa_cache.max_age("market", max_age_days), Stage1Result)
    missing = [c for c in codes if c not in cached]
    if missing:
        fresh = {p["asin"]: _stage1_from_product(p)
                 for p in _query_stage1(db, missing, is_asin=True, label="stage1_screen") if p.get("asin")}
        keepa_cache.put(db, 1, fresh)
        cached.update(fresh)
    return cached


def search_by_term(db: Session, term: str) -> Stage1Result | None:
    """Model-number/title fallback (spec priority #2, matching/model_number.py
    extracts `term`) — Keepa's product_finder, confirmed live 2026-07-21
    (keepa==1.5.0's Keepa.product_finder({"title": term}, domain=...) returns
    list[str] of ASINs ranked by relevance; a real search for a known
    product's exact title put the correct ASIN first). Spec: "search/finder
    requests cost more tokens than a plain product lookup (~10)" — this
    makes two Keepa calls (product_finder then a stage1_screen by the
    resulting ASIN), so it's meaningfully pricier than the EAN/ASIN paths.
    Only the top match is used; caller is responsible for the 7-day
    negative-result cache (see matching/title_search_cache.py)."""
    client = _get_client()
    tokens_before = client.tokens_left
    asins = client.product_finder({"title": term}, domain=KEEPA_DOMAIN, wait=True, n_products=1)
    _log_tokens(db, "title_search", 1, tokens_before, client.tokens_left)
    if not asins:
        return None
    return stage1_screen(db, [asins[0]], is_ean=False).get(asins[0])


def find_asins(db: Session, params: dict, n_products: int) -> list[str]:
    """Raw Keepa Product Finder passthrough for candidate_finder.py -- the
    reverse of every other lookup in this module, which all start from a
    code/ASIN we already have. `params` is Keepa's own ProductParams shape
    (see candidate_finder._build_finder_params for the mapping from
    config.yaml), deliberately not wrapped in our own schema: Keepa's
    filter vocabulary is far richer than anything we'd model, and the
    caller is the only thing that knows which filters matter.

    Finder requests cost meaningfully more tokens than a plain product
    lookup (same caveat as title_search above), which is why the caller
    runs this on a schedule rather than per-item."""
    client = _get_client()
    tokens_before = client.tokens_left
    asins = client.product_finder(params, domain=KEEPA_DOMAIN, wait=True, n_products=n_products)
    _log_tokens(db, "candidate_finder", len(asins), tokens_before, client.tokens_left)
    return asins


def stage1_screen_passes(result: Stage1Result, buy_price_pence: int, cfg: DecisionConfig, fees: FeeProvider) -> tuple[bool, str | None]:
    """Cheap kill-switch on optimistic assumptions — category blocklist,
    rank threshold, and a rough ROI check assuming best-case offer
    competition (fba_offer_count=0). Returns (passes, reject_reason)."""
    if result.category in cfg.category_blocklist:
        return False, "category_blocklisted"
    rank_threshold = cfg.category_rank_thresholds.get(result.category, cfg.default_rank_threshold)
    if result.sales_rank is not None and result.sales_rank > rank_threshold:
        return False, f"sales_rank {result.sales_rank} worse than {result.category!r} threshold {rank_threshold}"
    if result.est_sell_price_pence is None:
        # No price history at all to screen on — let stage 2 make the real call.
        return True, None
    # Optional coarse floor. Off by default (0) — the net-profit check below
    # is strictly better, because it uses this item's real fees and real buy
    # price instead of one number for every catalogue. Kept for the case
    # where you already know a whole list is beneath consideration and want
    # to skip it without reasoning per row.
    if result.est_sell_price_pence < cfg.min_sell_price_pence:
        return False, (f"sell price {result.est_sell_price_pence}p below "
                       f"{cfg.min_sell_price_pence}p floor")

    fee_input = fees.get_fees(result.category or "", result.est_sell_price_pence, dims=None)
    fee_vat_mult = 1.0 if cfg.vat_registered else 1.20
    total_fees = round((fee_input.referral_fee_pence + fee_input.fba_fulfilment_fee_pence) * fee_vat_mult)
    # FBM: storage is 0 and our own postage stands in for inbound shipping.
    getting_it_there = (fee_input.fbm_postage_pence if fee_input.fbm_postage_pence is not None
                        else cfg.inbound_shipping_pence)
    optimistic_net_profit = (
        result.est_sell_price_pence - total_fees - fee_input.monthly_storage_fee_pence
        - getting_it_there - buy_price_pence
    )
    # Absolute profit, not just ROI. These are different tests and the cheap
    # end of a catalogue only fails the first: a lipstick bought at £1.25 and
    # sold at £6 shows a fat ROI on a profit of pennies, and £3 of that is
    # eaten by fees whatever the ROI says. Stage 2 has always rejected these
    # on min_net_profit — checking it here too is what stops the lookup being
    # spent to learn it. Both numbers here are best-case (no offer
    # competition), so anything failing this cannot pass stage 2 either.
    if optimistic_net_profit < cfg.min_net_profit_pence:
        return False, (f"optimistic net profit {optimistic_net_profit}p < "
                       f"{cfg.min_net_profit_pence}p on best-case assumptions")
    optimistic_roi = optimistic_net_profit / buy_price_pence
    if optimistic_roi < cfg.min_roi:
        return False, f"optimistic roi {optimistic_roi:.1%} < {cfg.min_roi:.0%} on best-case assumptions"
    return True, None


def fetch_full(db: Session, asins: list[str]) -> list[dict]:
    """Raw stage-2 Keepa products (offers=20, 90-day stats), with the main
    buy-box sellers' names cached for parse_stage2. Batch up to 100 per call."""
    client = _get_client()
    tokens_before = client.tokens_left
    products = _query_with_retry(
        client,
        asins,
        domain=KEEPA_DOMAIN,
        stats=90,
        offers=20,
        product_code_is_asin=True,
        wait=True,
    )
    _log_tokens(db, "stage2_full", len(asins), tokens_before, client.tokens_left)
    _lookup_seller_names(db, client, {s for s in map(main_seller_id, products) if s})
    return products


def stage2_full(db: Session, asins: list[str], max_age_days: float | None = None) -> dict[str, Stage2Result]:
    """Only call for stage-1 survivors. Read through the Keepa cache; pass
    max_age_days=0 for a guaranteed-current read. Batch up to 100 per call."""
    cached = keepa_cache.get(db, 2, asins, keepa_cache.max_age("market", max_age_days), Stage2Result)
    missing = [a for a in asins if a not in cached]
    if missing:
        now = _keepa_now()
        fresh = {p["asin"]: parse_stage2(p, now) for p in fetch_full(db, missing) if p.get("asin")}
        keepa_cache.put(db, 2, fresh)
        cached.update(fresh)
    return cached


def parse_stage2(product: dict, now: int | None = None) -> Stage2Result:
    now = now if now is not None else _keepa_now()
    asin = product["asin"]
    stats = product.get("stats") or {}
    current = stats.get("current")
    avg90 = stats.get("avg90")
    csv = product.get("csv") or []

    buybox_price = stats.get("buyBoxPrice")
    if buybox_price is not None and buybox_price < 0:   # -2 = no buy box
        buybox_price = None

    fba_offer_count = _csv_value(current, _IDX_COUNT_NEW_FBA)
    lowest_fba = _csv_value(current, _IDX_NEW_FBA)
    sales_rank = _csv_value(current, _IDX_SALES_RANK)
    buybox_avg_90d = _csv_value(avg90, _IDX_BUY_BOX_SHIPPING)

    # Badge only -- see the velocity gate in decision/engine.py for why
    # salesRankDrops30 is no longer used as a fallback. Kept on
    # variation children too: it's per child, not the parent's total
    # (checked live 2026-10-01: in all 13 families with 2+ badged
    # siblings the figures differed, e.g. Laura Geller shades 50-600).
    parent_asin = product.get("parentAsin")
    monthly_sold = product.get("monthlySold")
    est_monthly_sales = float(monthly_sold) if monthly_sold else None
    est_monthly_sales_source = "keepa_confirmed" if monthly_sold else None

    weight_g = product.get("packageWeight")
    dims_mm = [d for d in (product.get(k) for k in ("packageHeight", "packageLength", "packageWidth")) if d]
    leaf_cat_id, leaf_rank = _leaf_category(product)
    distinct_sellers_ever, max_new_offers_ever = _seller_history(product)

    since_90d = now - 90 * _DAY_MINUTES
    leaf_history = (product.get("salesRanks") or {}).get(str(leaf_cat_id)) if leaf_cat_id else None
    leaf_rank_avg90 = (_time_weighted_avg(leaf_history, since_90d, now, min_coverage=30 * _DAY_MINUTES)
                       if leaf_history else None)
    sales_rank_avg90 = _csv_value(avg90, _IDX_SALES_RANK)
    sales_rank_avg30 = _csv_value(stats.get("avg30"), _IDX_SALES_RANK)
    buybox_avg_30d = _csv_value(stats.get("avg30"), _IDX_BUY_BOX_SHIPPING)
    fba_history = csv[_IDX_COUNT_NEW_FBA] if len(csv) > _IDX_COUNT_NEW_FBA and csv[_IDX_COUNT_NEW_FBA] else []
    main_seller = main_seller_id(product)

    return Stage2Result(
        asin=asin,
        title=product.get("title"),
        category=_category_name(product),
        sales_rank=int(sales_rank) if sales_rank is not None else None,
        buybox_price_pence=int(buybox_price) if buybox_price is not None else None,
        amazon_on_listing=_amazon_has_new_offer(product),
        fba_offer_count=int(fba_offer_count) if fba_offer_count is not None else 0,
        lowest_fba_offer_pence=int(lowest_fba) if lowest_fba is not None else None,
        est_monthly_sales=est_monthly_sales,
        est_monthly_sales_source=est_monthly_sales_source,
        buybox_avg_90d_pence=int(buybox_avg_90d) if buybox_avg_90d is not None else None,
        rank_history_days=_rank_history_days(product),
        hazmat=bool(product.get("hazardousMaterials")),
        package_weight_kg=(weight_g / 1000) if weight_g else None,
        package_longest_cm=(max(dims_mm) / 10) if dims_mm else None,
        package_dims_sum_cm=(sum(dims_mm) / 10) if dims_mm else None,
        fba_fulfilment_fee_pence=_fba_fulfilment_fee_pence(product),
        referral_fee_percentage=_referral_fee_percentage(product),
        leaf_category_id=leaf_cat_id,
        leaf_category_rank=leaf_rank,
        distinct_sellers_ever=distinct_sellers_ever,
        max_new_offers_ever=max_new_offers_ever,
        sales_rank_avg90=int(sales_rank_avg90) if sales_rank_avg90 is not None else None,
        leaf_rank_avg90=round(leaf_rank_avg90) if leaf_rank_avg90 is not None else None,
        buybox_avg_30d_pence=int(buybox_avg_30d) if buybox_avg_30d is not None else None,
        amazon_instock_pct_90=_amazon_instock_pct_90(stats),
        fba_offer_count_30d_ago=_value_at(fba_history, now - 30 * _DAY_MINUTES) if fba_history else None,
        sellers_active_90d=_sellers_active_since(product, since_90d),
        brand_matches_main_seller=_brand_matches_seller(
            product.get("brand"), _seller_name_cache.get(main_seller, ())) if main_seller else None,
        is_variation=bool(parent_asin),
        sales_rank_avg30=int(sales_rank_avg30) if sales_rank_avg30 is not None else None,
        model_monthly_sales=sales_model.estimate(
            _category_name(product), sales_rank_avg30 if sales_rank_avg30 is not None else sales_rank),
        brand=product.get("brand") or product.get("manufacturer"),
        eans=list(dict.fromkeys((product.get("eanList") or []) + (product.get("upcList") or []))) or None,
        main_seller_country=_seller_country_cache.get(main_seller) if main_seller else None,
        top_buybox_share_90=max((v.get("percentageWon") or 0 for v in (stats.get("buyBoxStats") or {}).values()),
                                default=None),
        ships_from_china=any(o.get("shipsFromChina") for o in product.get("offers") or []),
    )


def leaf_rank_stats(db: Session, stage2: Stage2Result) -> tuple[float | None, int | None]:
    """(90-day average leaf rank / leaf category size, leaf category size)
    for the velocity gate. No fallback to the current leaf rank: a single
    reading with no history isn't sales evidence (Bullyland Wonder Woman
    B0GS9RCF8L passed as "top 1.4% of Statues" on a current rank alone while
    SellerAmp showed no BSR and 0 rank drops in 30 days, 2026-10-08)."""
    rank = stage2.leaf_rank_avg90
    if stage2.leaf_category_id is None or rank is None:
        return None, None
    size = get_category_size(db, stage2.leaf_category_id)
    return (rank / size if size else None), size


def score_input_from_stage2(
    stage2: Stage2Result, *, buy_price_pence: int, fees: FeeInput, oversize: bool,
    category_rank_percentile: float | None, leaf_category_size: int | None,
    gating_status: str | None, match_confidence: str = "high",
) -> ScoreInput:
    """The one place a Keepa result becomes engine input, so no scan tool
    can miss a field the engine rules on."""
    return ScoreInput(
        buy_price_pence=buy_price_pence,
        match_confidence=match_confidence,
        category=stage2.category or "",
        fba_offer_count=stage2.fba_offer_count,
        amazon_on_listing=stage2.amazon_on_listing,
        fees=fees,
        sales_rank=stage2.sales_rank,
        sales_rank_avg90=stage2.sales_rank_avg90,
        est_monthly_sales=stage2.est_monthly_sales,
        buybox_price_pence=stage2.buybox_price_pence,
        lowest_fba_offer_pence=stage2.lowest_fba_offer_pence,
        buybox_avg_90d_pence=stage2.buybox_avg_90d_pence,
        buybox_avg_30d_pence=stage2.buybox_avg_30d_pence,
        rank_history_days=stage2.rank_history_days,
        hazmat=stage2.hazmat,
        oversize=oversize,
        gating_status=gating_status,
        category_rank_percentile=category_rank_percentile,
        leaf_category_size=leaf_category_size,
        distinct_sellers_ever=stage2.distinct_sellers_ever,
        max_new_offers_ever=stage2.max_new_offers_ever,
        amazon_instock_pct_90=stage2.amazon_instock_pct_90,
        fba_offer_count_30d_ago=stage2.fba_offer_count_30d_ago,
        sellers_active_90d=stage2.sellers_active_90d,
        brand_matches_main_seller=stage2.brand_matches_main_seller,
        is_variation=stage2.is_variation,
        model_monthly_sales=stage2.model_monthly_sales,
    )


def get_category_size(db: Session, cat_id: int) -> int | None:
    """Category productCount, cached with a long TTL (config `velocity.
    category_size_cache_ttl_days`, default 30) -- category sizes barely
    change, so after the first lookup this is effectively free for every
    later deal in the same leaf category. Turns a raw sales_rank into a
    genuine percentile for the velocity gate (see decision/engine.py).
    Returns None (fails open to the gate's est_monthly_sales leg) if the
    lookup fails and there's no usable cached value."""
    ttl_days = get_config().get("velocity", {}).get("category_size_cache_ttl_days", 30)
    cutoff = datetime.now(timezone.utc) - timedelta(days=ttl_days)
    cached = db.get(models.CategorySize, cat_id)
    if cached is not None:
        fetched_at = cached.fetched_at if cached.fetched_at.tzinfo else cached.fetched_at.replace(tzinfo=timezone.utc)
        if fetched_at >= cutoff:
            return cached.product_count

    client = _get_client()
    tokens_before = client.tokens_left
    try:
        categories = client.category_lookup(cat_id, domain=KEEPA_DOMAIN, wait=True)
    except Exception as e:
        print(f"[KEEPA] category_lookup({cat_id}) failed: {e}")
        return cached.product_count if cached is not None else None
    _log_tokens(db, "category_lookup", 1, tokens_before, client.tokens_left)

    entry = (categories or {}).get(str(cat_id))
    product_count = entry.get("productCount") if entry else None
    if product_count is None:
        return cached.product_count if cached is not None else None

    if cached is None:
        cached = models.CategorySize(cat_id=cat_id)
        db.add(cached)
    cached.name = entry.get("name")
    cached.product_count = product_count
    cached.fetched_at = models.utcnow()
    db.commit()
    return product_count
