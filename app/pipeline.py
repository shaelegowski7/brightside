"""Orchestrates one deal end-to-end: dedupe against `deals`, resolve the
HUKD redirect, sanity-check the scraped price against the page's own listed
price, match to an ASIN (Amazon-URL shortcut -> JSON-LD -> model-number/
title Keepa search -> give up), validate the matched title/brand actually
looks like the deal (Fix Build Guide phase 2 -- catches a bad EAN-catalog
mapping or a wrong title-search top result), run the two-stage Keepa lookup
+ decision engine, and ping Discord subject to the ASIN cooldown. A deal
that fails to match, fails title validation, or fails the price-sanity
check is dropped silently (status recorded, no Discord post) rather than
posted as "unverified" -- per the Fix Build Guide, an unverified flood is
worse than a quieter, trustworthy feed. The one exception is
_UNMATCHABLE_BY_DESIGN_SOURCES (pokemon_center): that source has no EAN
mechanism at all and no other notification path, so it keeps the old
"UNVERIFIED MATCH" Discord post. Shared by the scheduler's RSS poll job
today; the Phase 2 /scan endpoint reuses the same process_deal() for its
synchronous scan-and-verdict flow.
"""
from sqlalchemy.orm import Session

from . import buy_list, discord_notifier, keepa_client, models, resolver, spapi_client
from .config import get_settings
from .decision.engine import DecisionConfig, Verdict, resolve_sell_price, score_deal
from .matching import amazon_url, cache, jsonld, model_number, title_search_cache, title_validate
from .pricing.fees import FeeProvider, SizeDims
from .sources.base import RawDeal

# Live deals become Discord buy prompts, so they always read Keepa fresh;
# the reads still fill the cache for later rescans.
_LIVE = 0

# Statuses safe to re-run the pipeline on if the deal resurfaces at the same
# price. Everything else (matched a category-reject, already pinged, already
# suppressed by cooldown, etc.) is a stable outcome at that price — retrying
# would just waste Keepa tokens for the same answer. fetch_blocked is
# retriable because a Cloudflare/bot block is transient infra, not a
# judgement about the deal. "matched" is retriable too: it means we found a
# product but haven't scored it yet (no Score row exists) -- if the process
# gets interrupted between setting this status and the stage1/stage2 calls
# (confirmed live 2026-07-21: 16 real deals got stuck here permanently,
# same failure class as the crawl-interruption bug), the deal must not be
# treated as a stable outcome.
_RETRIABLE_STATUSES = {"new", "resolved", "matched", "fetch_blocked"}

# Sources whose own upstream diff mechanism already gates whether
# process_deal() gets called at all, so a same-price resurface here is
# never a stale repeat -- it's always a fresh event worth reprocessing.
# Pokemon Center's stock_state only emits on a genuine OOS->in-stock
# transition (see sources/pokemon_center.py); its RRP doesn't move between
# restocks, so the deals-table same-price skip would otherwise silently
# suppress every restock after the first.
_ALWAYS_RETRIABLE_SOURCES = {"pokemon_center"}

# Sources with NO EAN/ASIN matching mechanism at all, by design -- not a
# matching *failure* (see sources/pokemon_center.py: this site has no
# GTIN/EAN anywhere and no title-search fallback was built for it). The Fix
# Build Guide's "no match -> don't post" (phase 2) targets HUKD/retailer
# arbitrage noise, where a failed match means "couldn't verify this is
# resellable" -- that's not what's happening here. Pokemon Center's restock
# alert has no matching step to fail in the first place; it's a distinct
# stock-drop signal, and this is its *only* notification path, so silently
# dropping every hit here would defeat the monitor entirely. These still get
# an "UNVERIFIED MATCH" Discord post with no ROI/price scoring, same as
# before this pipeline started dropping ordinary no-match deals.
_UNMATCHABLE_BY_DESIGN_SOURCES = {"pokemon_center"}

# Sources with no independent deal title to validate a match against (Phase
# 2 /scan -- see app/scan.py). Title validation exists to catch a wrong EAN
# scraped from the wrong place on a retailer page; a barcode scan has no
# such risk -- the scanned EAN *is* the ground truth for the physical item
# in the user's hand, there's nothing independent to cross-check it
# against. Without this, every scan would spuriously fail title validation
# against its own placeholder title.
_SKIP_TITLE_VALIDATION_SOURCES = {"scan"}

# Sources where _try_title_search falls back to searching Keepa on the
# actual retailer product title when no model-number token can be
# extracted, instead of giving up outright. NOT extended to HotUKDeals:
# noisy multi-item aggregator posts are exactly what the model-number-only
# restriction was built to avoid (see _try_title_search). Argos included
# 2026-07-28 after checking against the real constraint (Keepa base tier:
# ~20 tokens/min refill, ~28,800/day capacity, per fba-deal-scanner-spec.md)
# rather than this project's own daily_token_budget_alert (a soft 6,000/day
# monitoring tripwire, not a hard ceiling -- see scheduler.py's daily
# summary). All four sources combined (~2,100 Argos + ~830 bq/screwfix/
# homebargains searches/week, ~9 tokens each) plus existing stage1/stage2
# baseline lands around 4,000-8,000 tokens/day -- comfortably inside the
# real 28,800/day capacity even though it may trip the local alert more
# often (harmless; bump the config value if that gets noisy). Every Keepa
# call already runs wait=True, which queues on exhaustion instead of
# failing, so a heavy burst just makes that crawl run take longer, not
# error -- there's no hard deadline before the next 180-min cycle.
_FULL_TITLE_SEARCH_SOURCES = {"bq", "screwfix", "homebargains", "argos"}


def process_deal(db: Session, raw: RawDeal, decision_cfg: DecisionConfig, fee_provider: FeeProvider, app_cfg: dict) -> None:
    deal = _upsert_deal(db, raw)
    if deal is None:
        return   # unchanged price, already at a stable terminal status

    if raw.html is not None:
        # Retailer scraper deal: raw.url is already the final retailer page
        # and raw.html is already fetched — no HUKD redirect to follow.
        resolved = resolver.ResolvedDeal(final_url=raw.url, html=raw.html, status_code=200, blocked=False)
    else:
        resolved = resolver.resolve(raw.url, get_settings().scraperapi_key)
        if resolved is None:
            deal.status = "unresolvable"
            db.commit()
            print(f"[PIPELINE] {raw.url}: not a recognisable thread URL, skipping")
            return

    deal.retailer_url = resolved.final_url
    if resolved.blocked:
        deal.status = "fetch_blocked"
        db.commit()
        print(f"[PIPELINE] {raw.url}: retailer fetch blocked, will retry next poll")
        return
    deal.status = "resolved"
    db.commit()

    if resolved.html and not _price_is_sane(resolved.html, deal.buy_price, app_cfg, resolved.final_url):
        deal.status = "price_sanity_reject"
        db.commit()
        print(f"[PIPELINE] {raw.url}: buy price {deal.buy_price}p implausible vs page's own listed price, dropping")
        return

    asin = amazon_url.extract_asin(resolved.final_url)
    ean = None
    if asin:
        matched_via, confidence = "amazon_url", "high"
    else:
        ean = jsonld.extract_ean(resolved.final_url, resolved.html or "")
        matched_via, confidence = ("jsonld", "high") if ean else (None, None)

    stage1_from_search = None
    if not asin and not ean:
        asin, stage1_from_search = _try_title_search(db, deal.title, raw.source)
        if asin:
            matched_via, confidence = "title_search", "low"

    if not asin and not ean:
        deal.status = "no_ean_match"
        db.commit()
        if raw.source in _UNMATCHABLE_BY_DESIGN_SOURCES:
            _ping_unmatched_signal(db, deal)
        else:
            print(f"[PIPELINE] {raw.url}: no EAN/ASIN/title-search match, dropping")
        return

    # Prefer the real Keepa-sourced title (when we already have one, from
    # the title_search fallback) over the deal's own title when caching a
    # new product -- needed so the title-validation check below has an
    # independent signal to compare against instead of trivially comparing
    # the deal title to itself.
    resolve_title = (stage1_from_search.title if stage1_from_search and stage1_from_search.title else None) or deal.title
    product, stage1 = _resolve_product(db, ean=ean, asin=asin, title=resolve_title, matched_via=matched_via, confidence=confidence)
    if stage1 is None:
        stage1 = stage1_from_search
    if product.asin is None:
        deal.status = "no_ean_match"
        db.commit()
        print(f"[PIPELINE] {raw.url}: EAN extracted but no Keepa match, dropping")
        return

    # Title/brand validation (Fix Build Guide phase 2) -- only meaningful
    # where the Amazon title is independent evidence. amazon_url matches
    # have no independent title to check against (the ASIN came straight
    # from the deal's own resolved Amazon URL), so skip those -- likewise
    # _SKIP_TITLE_VALIDATION_SOURCES (scans, see that set's docstring).
    if (
        matched_via in ("jsonld", "title_search")
        and raw.source not in _SKIP_TITLE_VALIDATION_SOURCES
        and not title_validate.titles_plausibly_match(deal.title, product.title)
    ):
        deal.status = "title_mismatch"
        db.commit()
        print(f"[PIPELINE] {product.asin}: title mismatch ({deal.title!r} vs {product.title!r}), dropping")
        return

    deal.product_id = product.id
    deal.status = "matched"
    db.commit()

    if stage1 is None:
        stage1 = keepa_client.stage1_screen(db, [product.asin], is_ean=False, max_age_days=_LIVE).get(product.asin)
    if stage1 is None:
        deal.status = "stage1_rejected"
        db.commit()
        print(f"[PIPELINE] {product.asin}: not found on Keepa")
        return

    passes, reason = keepa_client.stage1_screen_passes(stage1, deal.buy_price, decision_cfg, fee_provider)
    if not passes:
        deal.status = "stage1_rejected"
        db.commit()
        print(f"[PIPELINE] {product.asin}: stage1 screen rejected ({reason})")
        return

    stage2 = keepa_client.stage2_full(db, [product.asin], max_age_days=_LIVE).get(product.asin)
    if stage2 is None:
        deal.status = "stage1_rejected"
        db.commit()
        print(f"[PIPELINE] {product.asin}: stage2 returned no data")
        return

    # Phase 2, dormant until spapi_client.is_configured() (no Pro-seller
    # account yet -- see pricing/fees.py's module docstring). Computed once
    # here and threaded through both scoring and the Discord embed below so
    # they can never disagree. Deliberately not checked in stage1_screen_
    # passes -- that's the high-volume cheap screen; hitting SP-API's
    # rate-limited gating check there would be wasteful for deals stage 1
    # would reject anyway.
    gate = spapi_client.check_gating_detail(db, product.asin) if spapi_client.is_configured() else None
    gated = gate.gated if gate else None

    score = _score_and_record(db, deal, product, stage2, decision_cfg, fee_provider, gate)
    deal.status = "stage2_scored"
    db.commit()

    if score.verdict == Verdict.REJECT.value:
        print(f"[PIPELINE] {product.asin}: REJECT ({score.verdict_reason})")
        return

    # The PWA's Buys tab: every pass lands in its Scanner section for a
    # confirm/bin decision, whether or not Discord gets pinged below. A
    # failure here must never stop the ping.
    try:
        buy_list.add_from_scanner(db, deal, product, score)
    except Exception as e:
        db.rollback()
        print(f"[PIPELINE] {product.asin}: couldn't add to the Buys tab's scanner list: {e}")

    thresholds = app_cfg["thresholds"]
    if not discord_notifier.should_ping(
        db, product.asin, deal.buy_price, thresholds["cooldown_hours"], thresholds["cooldown_price_improve_pct"]
    ):
        deal.status = "cooldown_suppressed"
        db.commit()
        print(f"[PIPELINE] {product.asin}: cooldown suppressed")
        return

    result = ScoreResultView(score)
    # Scans have no real title of their own (the PWA only knows an EAN +
    # price) -- deal.title is just a placeholder, use the real Keepa title
    # instead so scan pings don't show "Scanned item (EAN ...)" in Discord.
    embed_title = product.title if raw.source == "scan" and product.title else deal.title
    # deal.retailer_url for a scan is the synthetic "scan:<ean>:<uuid>" dedup
    # key (see app/scan.py) -- not a real URL. Discord's API validates the
    # embed's url field and rejects anything that isn't a real http(s) URL
    # with a 400 (confirmed live 2026-07-24: every scan that reached a PASS
    # silently failed to post because of this). Link to the Amazon listing
    # instead, the only real URL a scan actually has.
    embed_url = f"https://www.amazon.co.uk/dp/{product.asin}" if raw.source == "scan" else deal.retailer_url
    embed = discord_notifier.build_matched_embed(
        title=embed_title,
        retailer_url=embed_url,
        image_url=deal.image_url,
        retailer=deal.retailer,
        asin=product.asin,
        buy_price_pence=deal.buy_price,
        result=result,
        est_monthly_sales=stage2.est_monthly_sales,
        offer_count=stage2.fba_offer_count,
        amazon_on_listing=stage2.amazon_on_listing,
        gated=gated,
        match_confidence=product.confidence,
    )
    sent = discord_notifier.send_ping(get_settings().discord_webhook_url, embed)
    if sent:
        discord_notifier.record_ping(db, product.asin, deal.id, score.id)
        deal.status = "pinged"
        print(
            f"[PIPELINE] {product.asin}: PASS ({score.verdict}) -- "
            f"roi={result.roi:.1%} net_profit={result.net_profit_pence}p pinged to Discord"
        )
    else:
        deal.status = "ping_failed"
        print(f"[PIPELINE] {product.asin}: PASS ({score.verdict}) but Discord post failed")
    db.commit()


def _upsert_deal(db: Session, raw: RawDeal) -> models.Deal | None:
    existing = db.query(models.Deal).filter(models.Deal.url == raw.url).first()
    if existing is None:
        deal = models.Deal(
            source=raw.source, retailer=raw.retailer, title=raw.title,
            image_url=raw.image_url, url=raw.url, buy_price=raw.buy_price_pence,
            status="new",
        )
        db.add(deal)
        db.commit()
        db.refresh(deal)
        return deal

    same_price = existing.buy_price == raw.buy_price_pence
    stale_terminal_status = existing.status not in _RETRIABLE_STATUSES
    if same_price and stale_terminal_status and raw.source not in _ALWAYS_RETRIABLE_SOURCES:
        existing.last_seen = models.utcnow()
        db.commit()
        return None

    existing.buy_price = raw.buy_price_pence
    existing.last_seen = models.utcnow()
    existing.status = "new"
    db.commit()
    return existing


def _try_title_search(db: Session, title: str, source: str) -> tuple[str | None, "keepa_client.Stage1Result | None"]:
    """Spec priority #2, only reached after structured EAN/ASIN extraction
    (priority #1) has already failed. Deliberately does not search using
    the raw (often noisy, multi-item) deal title itself -- only a specific
    extracted model-number-like code (see matching/model_number.py) -- to
    avoid garbage matches on generic multi-item HUKD posts. The one
    exception is _FULL_TITLE_SEARCH_SOURCES: single-product-page scrapers
    with no GTIN at all and no noisy-multi-item risk, where a title without
    a model-number token (94% of them, confirmed live 2026-07-28 -- paint
    colours, furniture style names, no alphanumeric code anywhere) would
    otherwise never get a match attempt. Caches both hits and misses so the
    same failed term isn't re-searched within its 7-day window
    (matching/title_search_cache.py) -- shared cache, so a model-number
    term and a full-title term for the same product are different keys and
    won't collide."""
    term = model_number.extract_model_number(title)
    if term is None:
        if source not in _FULL_TITLE_SEARCH_SOURCES:
            return None, None
        term = title.strip()
        if not term:
            return None, None

    cache_hit, cached_asin = title_search_cache.get_cached(db, term)
    if cache_hit:
        return (cached_asin, None) if cached_asin else (None, None)

    result = keepa_client.search_by_term(db, term)
    title_search_cache.record(db, term, result.asin if result else None)
    return (result.asin, result) if result else (None, None)


def _resolve_product(
    db: Session, *, ean: str | None, asin: str | None, title: str, matched_via: str | None, confidence: str | None
) -> tuple[models.Product, "keepa_client.Stage1Result | None"]:
    if asin:
        cached = cache.get_cached_by_asin(db, asin)
        if cached:
            return cached, None
        return cache.cache_product(db, ean=None, asin=asin, title=title, matched_via=matched_via, confidence=confidence), None

    cached = cache.get_cached_by_ean(db, ean)
    if cached:
        return cached, None

    # Cheap Keepa product-by-code lookup (~1-2 tokens, same price as stage 1)
    # resolves EAN -> ASIN and doubles as this product's stage-1 data, so the
    # caller skips a redundant second stage-1 call for it.
    lookup = keepa_client.stage1_screen(db, [ean], is_ean=True, max_age_days=_LIVE)
    result = next(iter(lookup.values()), None)
    if result is None:
        product = cache.cache_product(db, ean=ean, asin=None, title=title, matched_via="jsonld_no_match", confidence="none")
        return product, None
    product = cache.cache_product(db, ean=ean, asin=result.asin, title=result.title or title, matched_via=matched_via, confidence=confidence)
    return product, result


def _ping_unmatched_signal(db: Session, deal: models.Deal) -> None:
    """Only called for _UNMATCHABLE_BY_DESIGN_SOURCES (currently just
    pokemon_center) -- see that set's docstring for why this source needs a
    notification path even with zero match confidence, unlike ordinary
    HUKD/retailer no-matches which are now dropped silently."""
    embed = discord_notifier.build_unverified_embed(
        title=deal.title, retailer_url=deal.retailer_url or deal.url,
        image_url=deal.image_url, retailer=deal.retailer, buy_price_pence=deal.buy_price,
    )
    sent = discord_notifier.send_ping(get_settings().discord_webhook_url, embed)
    deal.status = "unverified_pinged" if sent else "ping_failed"
    db.commit()


def _price_is_sane(html: str, buy_price_pence: int, app_cfg: dict, url: str | None = None) -> bool:
    """Fix Build Guide phase 1: reject a scraped/parsed buy price that's
    implausibly low vs the retailer page's own listed price (JSON-LD
    offers.price) -- catches regex/parse mis-fires (e.g. a stray spec
    number read as "£1.00 Longines") before they burn a Keepa lookup or
    show up as a fake mega-ROI. Passes (returns True) whenever there's no
    page price to check against -- this is a sanity check on a value we do
    have, not a second match-confidence gate."""
    page_price = jsonld.extract_price_pence(html, url)
    min_ratio = (app_cfg.get("price_sanity") or {}).get("min_page_price_ratio")
    if not page_price or not min_ratio:
        return True
    return buy_price_pence >= page_price * min_ratio


def _score_and_record(
    db: Session,
    deal: models.Deal,
    product: models.Product,
    stage2: "keepa_client.Stage2Result",
    decision_cfg: DecisionConfig,
    fee_provider: FeeProvider,
    gate: "spapi_client.GatingResult | None",
) -> models.Score:
    dims = None
    if stage2.package_weight_kg and stage2.package_longest_cm and stage2.package_dims_sum_cm:
        dims = SizeDims(stage2.package_weight_kg, stage2.package_longest_cm, stage2.package_dims_sum_cm)
    price_for_fees, _ = resolve_sell_price(
        stage2.buybox_price_pence, stage2.buybox_avg_90d_pence, stage2.lowest_fba_offer_pence)
    fees = fee_provider.get_fees(
        stage2.category or "", price_for_fees or 0, dims,
        stage2.fba_fulfilment_fee_pence, stage2.referral_fee_percentage,
        asin=product.asin,
    )
    oversize = fee_provider.classify_size_tier(dims) == "oversize"
    category_rank_percentile, leaf_size = keepa_client.leaf_rank_stats(db, stage2)

    score_input = keepa_client.score_input_from_stage2(
        stage2, buy_price_pence=deal.buy_price, fees=fees, oversize=oversize,
        category_rank_percentile=category_rank_percentile, leaf_category_size=leaf_size,
        gating_status=spapi_client.gating_status(gate), match_confidence=product.confidence,
    )
    result = score_deal(score_input, decision_cfg)
    gated = gate.gated if gate else None

    score = models.Score(
        deal_id=deal.id,
        sell_price=result.sell_price_pence,
        fees_json=result.fees_breakdown,
        net_profit=result.net_profit_pence,
        roi=result.roi,
        rank=stage2.sales_rank,
        est_monthly_sales=stage2.est_monthly_sales,
        offer_count=stage2.fba_offer_count,
        amazon_on_listing=stage2.amazon_on_listing,
        gated=gated,
        flags_json=result.flags,
        verdict=result.verdict.value,
        verdict_reason=result.verdict_reason,
    )
    db.add(score)
    db.commit()
    db.refresh(score)
    return score


class ScoreResultView:
    """Adapts a persisted Score row back to the shape discord_notifier's
    build_matched_embed() expects (a decision.engine.ScoreResult), so the
    embed builder doesn't need to know about the DB layer."""

    def __init__(self, score: models.Score):
        self.verdict = Verdict(score.verdict)
        self.verdict_reason = score.verdict_reason
        self.sell_price_pence = score.sell_price
        self.net_profit_pence = score.net_profit
        self.roi = score.roi
        self.flags = score.flags_json or []
