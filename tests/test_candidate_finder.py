"""Reverse candidate search: the target-buy-price inversion (pure maths,
checked against decision/engine.py's own forward formula), the Keepa
finder param mapping, and the dedupe that stops a daily run re-posting
the same shortlist."""
from app import candidate_finder, keepa_client, models
from app.candidate_finder import Candidate, target_buy_price_pence
from app.decision.engine import DecisionConfig, ScoreInput, score_deal
from app.pricing.fees import FeeInput


def _cfg(**overrides) -> DecisionConfig:
    base = dict(
        min_roi=0.30,
        min_net_profit_pence=300,
        max_fba_offers=6,
        rank_history_min_days=90,
        price_spike_pct=0.20,
        vat_registered=False,
        reject_oversize=True,
        category_rank_thresholds={"Toys & Games": 80000},
        default_rank_threshold=150000,
        category_blocklist=set(),
        inbound_shipping_pence=40,
    )
    base.update(overrides)
    return DecisionConfig(**base)


# --- target_buy_price_pence: pure, no Keepa/DB ---


def test_target_price_is_the_tighter_of_roi_and_profit_constraints():
    cfg = _cfg()
    # headroom = 2000 - (500 fees + 40 inbound) = 1460
    #   roi leg:    1460 / 1.30 = 1123
    #   profit leg: 1460 - 300  = 1160
    # -> roi is tighter here
    assert target_buy_price_pence(2000, 540, cfg) == 1123


def test_target_price_profit_constraint_binds_on_cheap_items():
    cfg = _cfg()
    # headroom = 900 - 440 = 460
    #   roi leg:    460 / 1.30 = 353
    #   profit leg: 460 - 300  = 160
    # -> the flat £3 minimum bites much harder at low prices
    assert target_buy_price_pence(900, 440, cfg) == 160


def test_target_price_floors_at_zero_when_unachievable():
    cfg = _cfg()
    # Costs alone exceed the sell price -- no purchase price clears this.
    assert target_buy_price_pence(500, 640, cfg) == 0


def test_target_price_accounts_for_every_cost():
    cfg = _cfg()
    assert target_buy_price_pence(2000, 740, cfg) < target_buy_price_pence(2000, 540, cfg)


def test_target_price_passes_the_engine_with_every_new_cost_on():
    """DSF, estimated-fee buffer, returns, prep, Q4 storage and a 50-unit
    order all flow through cost_breakdown, so the quoted target must still
    clear score_deal exactly."""
    from dataclasses import replace
    from app.decision.engine import cost_breakdown
    cfg = _cfg(order_units=50, prep_cost_pence=20, digital_services_fee_pct=0.02,
               estimated_fee_buffer_pct=0.15, default_returns_allowance_pct=0.02,
               q4_months=frozenset({10, 11, 12}), velocity_min_monthly_sales=50)
    inp = ScoreInput(
        buy_price_pence=1, match_confidence="high", category="Toys & Games",
        fba_offer_count=2, amazon_on_listing=False,
        fees=FeeInput(referral_fee_pence=375, fba_fulfilment_fee_pence=300,
                      monthly_storage_fee_pence=27, estimated=True, q4_monthly_storage_fee_pence=81),
        sales_rank=1000, est_monthly_sales=100.0, buybox_price_pence=2500, start_month=11,
    )
    target = target_buy_price_pence(2500, cost_breakdown(inp, 2500, cfg)["non_buy_costs_pence"], cfg)
    result = score_deal(replace(inp, buy_price_pence=target), cfg)
    assert result.verdict.value in ("PASS", "PASS_WITH_FLAGS")
    assert result.roi >= cfg.min_roi and result.net_profit_pence >= cfg.min_net_profit_pence
    assert score_deal(replace(inp, buy_price_pence=target + 5), cfg).verdict.value == "REJECT"


def test_target_price_result_actually_passes_the_real_engine():
    """The whole point of the inversion: buying at exactly the target must
    satisfy score_deal's own forward maths. Guards against the two
    formulas drifting apart."""
    cfg = _cfg()
    sell, fees_pence = 2500, 600
    target = target_buy_price_pence(sell, fees_pence + cfg.inbound_shipping_pence, cfg)

    result = score_deal(
        ScoreInput(
            buy_price_pence=target,
            match_confidence="high",
            category="Toys & Games",
            fba_offer_count=1,
            amazon_on_listing=False,
            fees=FeeInput(
                referral_fee_pence=int(fees_pence / 1.20 / 2),
                fba_fulfilment_fee_pence=int(fees_pence / 1.20 / 2),
                monthly_storage_fee_pence=0,
                estimated=False,
            ),
            sales_rank=1000,
            est_monthly_sales=50.0,
            buybox_price_pence=sell,
        ),
        cfg,
    )
    assert result.verdict.value in ("PASS", "PASS_WITH_FLAGS")
    assert result.roi >= cfg.min_roi
    assert result.net_profit_pence >= cfg.min_net_profit_pence


# --- finder params ---


def test_finder_params_mirror_the_engine_gates():
    cfg = _cfg()
    params = candidate_finder._build_finder_params(
        {"max_sales_rank": 120000, "min_buybox_pence": 2000}, cfg
    )
    assert params["buyBoxIsAmazon"] is False
    assert params["buyBoxEligibleOfferCountsNewFBA_lte"] == cfg.max_fba_offers
    assert params["monthlySold_gte"] == int(cfg.velocity_min_monthly_sales)
    assert params["current_SALES_lte"] == 120000
    assert params["current_BUY_BOX_SHIPPING_gte"] == 2000
    # Must require a rank at all -- rank=None products are listed-but-dormant
    # and die on the engine's velocity floor.
    assert params["current_SALES_gte"] == 1


def test_finder_params_min_fba_offers_defaults_to_no_floor():
    """Backward compatible: a config without min_fba_offers must not
    accidentally start excluding sole-source listings that older configs
    never asked to filter out."""
    params = candidate_finder._build_finder_params(
        {"max_sales_rank": 120000, "min_buybox_pence": 2000}, _cfg()
    )
    assert params["buyBoxEligibleOfferCountsNewFBA_gte"] == 1


def test_finder_params_min_fba_offers_configured():
    """Confirmed live 2026-08-31: sorting by best rank among low-offer
    listings systematically surfaces sole-source (offers==1) private-label
    ASINs with no provable supply chain to join -- min_fba_offers filters
    those out at the query level instead of relying on a human to notice."""
    params = candidate_finder._build_finder_params(
        {"max_sales_rank": 120000, "min_buybox_pence": 2000, "min_fba_offers": 2}, _cfg()
    )
    assert params["buyBoxEligibleOfferCountsNewFBA_gte"] == 2


def test_finder_params_set_perpage_to_max_results():
    """n_products alone doesn't lift Keepa's 50-per-page default -- without
    perPage a request for 150 silently returns 50."""
    params = candidate_finder._build_finder_params(
        {"max_sales_rank": 1000, "min_buybox_pence": 100, "max_results": 150}, _cfg()
    )
    assert params["perPage"] == 150


def test_finder_params_floor_perpage_at_50():
    """Keepa rejects perPage below 50 outright (REQUEST_REJECTED, isolated
    live 2026-08-29), so a small max_results must not be passed through --
    it would break the query rather than shrink it."""
    params = candidate_finder._build_finder_params(
        {"max_sales_rank": 1000, "min_buybox_pence": 100, "max_results": 15}, _cfg()
    )
    assert params["perPage"] == 50


def test_finder_params_include_max_buybox_when_set():
    cfg = _cfg()
    capped = candidate_finder._build_finder_params(
        {"max_sales_rank": 1000, "min_buybox_pence": 2000, "max_buybox_pence": 12000}, cfg
    )
    assert capped["current_BUY_BOX_SHIPPING_lte"] == 12000

    uncapped = candidate_finder._build_finder_params(
        {"max_sales_rank": 1000, "min_buybox_pence": 2000}, cfg
    )
    assert "current_BUY_BOX_SHIPPING_lte" not in uncapped


def test_excluded_title_pattern_drops_renewed_and_refurbished():
    for bad in [
        "Apple iPhone 14, 128GB, Purple - (Renewed)",
        "Dell Laptop (Refurbished)",
        "Sony Camera - Pre-Owned",
        "Nintendo Switch preowned bundle",
    ]:
        assert candidate_finder._EXCLUDED_TITLE_RE.search(bad), bad

    for good in [
        "Bullyland Rocket Marvel Collectible Figure",
        "Lepro Bayonet Light Bulb, Warm White 2700K",
        "Renewable Energy Science Kit for Kids",   # 'renewable' must not match
    ]:
        assert candidate_finder._EXCLUDED_TITLE_RE.search(good) is None, good


def test_finder_params_omit_root_category_when_unset():
    cfg = _cfg()
    params = candidate_finder._build_finder_params(
        {"max_sales_rank": 1000, "min_buybox_pence": 100, "root_categories": []}, cfg
    )
    assert "rootCategory" not in params

    scoped = candidate_finder._build_finder_params(
        {"max_sales_rank": 1000, "min_buybox_pence": 100, "root_categories": [12345]}, cfg
    )
    assert scoped["rootCategory"] == [12345]


# --- dedupe ---


def _candidate(asin: str, target: int = 500) -> Candidate:
    return Candidate(
        asin=asin, title=f"Widget {asin}", buybox_price_pence=2000,
        target_buy_price_pence=target, sales_rank=1000, fba_offer_count=2,
        est_monthly_sales=25.0,
    )


def test_filter_unseen_returns_only_new_candidates(db_session):
    first = candidate_finder.filter_unseen(db_session, [_candidate("B001"), _candidate("B002")])
    assert {c.asin for c in first} == {"B001", "B002"}

    # Same two again plus one new -- only the new one should come back.
    second = candidate_finder.filter_unseen(
        db_session, [_candidate("B001"), _candidate("B002"), _candidate("B003")]
    )
    assert [c.asin for c in second] == ["B003"]


def test_filter_unseen_refreshes_pricing_on_known_candidates(db_session):
    candidate_finder.filter_unseen(db_session, [_candidate("B001", target=500)])
    candidate_finder.filter_unseen(db_session, [_candidate("B001", target=750)])

    row = db_session.get(models.CandidateAsin, "B001")
    assert row.target_buy_price == 750   # target moves with Amazon's buybox


def test_discount_required_pct():
    c = Candidate(
        asin="B001", title="x", buybox_price_pence=2000, target_buy_price_pence=500,
        sales_rank=1, fba_offer_count=1, est_monthly_sales=10.0,
    )
    assert c.discount_required_pct == 0.75


# --- end-to-end with Keepa stubbed ---


def test_find_candidates_skips_products_that_cannot_clear_thresholds(db_session, monkeypatch):
    """A product whose fees leave no headroom must not be reported at all,
    rather than reported with a nonsense £0 target."""
    monkeypatch.setattr(keepa_client, "find_asins", lambda db, params, n: ["B0GOOD", "B0BAD"])

    def fake_stage2(db, asins):
        return {
            "B0GOOD": keepa_client.Stage2Result(
                asin="B0GOOD", title="Good", category="Toys & Games", sales_rank=5000,
                buybox_price_pence=3000, amazon_on_listing=False, fba_offer_count=2,
                lowest_fba_offer_pence=None, est_monthly_sales=40.0, buybox_avg_90d_pence=3000,
                rank_history_days=400, hazmat=False, package_weight_kg=0.2,
                package_longest_cm=10.0, package_dims_sum_cm=20.0,
                fba_fulfilment_fee_pence=200, referral_fee_percentage=15.0,
                leaf_category_id=None, leaf_category_rank=None,
            ),
            "B0BAD": keepa_client.Stage2Result(
                asin="B0BAD", title="Bad", category="Toys & Games", sales_rank=5000,
                buybox_price_pence=400, amazon_on_listing=False, fba_offer_count=2,
                lowest_fba_offer_pence=None, est_monthly_sales=40.0, buybox_avg_90d_pence=400,
                rank_history_days=400, hazmat=False, package_weight_kg=0.2,
                package_longest_cm=10.0, package_dims_sum_cm=20.0,
                fba_fulfilment_fee_pence=500, referral_fee_percentage=15.0,
                leaf_category_id=None, leaf_category_rank=None,
            ),
        }

    monkeypatch.setattr(keepa_client, "stage2_full", fake_stage2)

    # Real config, not a hand-written stand-in -- the fees block has a
    # fiddly shape (size tiers, per-category referral %) that's easy to get
    # subtly wrong, and a drifting copy here would test nothing useful.
    from app.config import get_config
    from app.pricing import fees as fees_module

    app_cfg = dict(get_config())
    app_cfg["candidate_finder"] = {"max_sales_rank": 120000, "min_buybox_pence": 2000, "max_results": 50}
    fee_provider = fees_module.build_fee_provider(db_session, app_cfg)

    found = candidate_finder.find_candidates(db_session, app_cfg, _cfg(), fee_provider)
    assert [c.asin for c in found] == ["B0GOOD"]
    assert found[0].target_buy_price_pence > 0


def test_find_candidates_skips_amazon_on_listing(db_session, monkeypatch):
    """The finder query's buyBoxIsAmazon=False is only a snapshot of the
    current buy-box winner, not a check that Amazon has no live offer at
    all -- confirmed live 2026-08-31: 19 of the top 30 lowest-discount
    candidates from the 2026-08-29 run passed the finder's buyBoxIsAmazon
    filter but came back amazon_on_listing=True on a fresh stage2 lookup,
    meaning score_deal would have hard-rejected every one of them. This
    product would otherwise clear every other gate -- it must still be
    dropped once stage2's real amazon_on_listing check is available."""
    monkeypatch.setattr(keepa_client, "find_asins", lambda db, params, n: ["B0AMZN"])

    def fake_stage2(db, asins):
        return {
            "B0AMZN": keepa_client.Stage2Result(
                asin="B0AMZN", title="Contested", category="Toys & Games", sales_rank=5000,
                buybox_price_pence=3000, amazon_on_listing=True, fba_offer_count=2,
                lowest_fba_offer_pence=None, est_monthly_sales=40.0, buybox_avg_90d_pence=3000,
                rank_history_days=400, hazmat=False, package_weight_kg=0.2,
                package_longest_cm=10.0, package_dims_sum_cm=20.0,
                fba_fulfilment_fee_pence=200, referral_fee_percentage=15.0,
                leaf_category_id=None, leaf_category_rank=None,
            ),
        }

    monkeypatch.setattr(keepa_client, "stage2_full", fake_stage2)

    from app.config import get_config
    from app.pricing import fees as fees_module

    app_cfg = dict(get_config())
    app_cfg["candidate_finder"] = {"max_sales_rank": 120000, "min_buybox_pence": 2000, "max_results": 50}
    fee_provider = fees_module.build_fee_provider(db_session, app_cfg)

    found = candidate_finder.find_candidates(db_session, app_cfg, _cfg(), fee_provider)
    assert found == []


def test_find_candidates_reverifies_min_fba_offers_against_stage2(db_session, monkeypatch):
    """The finder's buyBoxEligibleOfferCountsNewFBA_gte is also just a
    query-time snapshot -- confirmed live 2026-08-31: 4 of 9 candidates
    that cleared min_fba_offers=2 at the finder came back fba_offer_count
    == 1 on the stage2 refresh (a competing seller had already dropped
    off). Must be re-checked against live stage2 data, not trusted from
    the finder alone -- same lesson as amazon_on_listing above."""
    monkeypatch.setattr(keepa_client, "find_asins", lambda db, params, n: ["B0SOLO"])

    def fake_stage2(db, asins):
        return {
            "B0SOLO": keepa_client.Stage2Result(
                asin="B0SOLO", title="Went sole-source", category="Toys & Games", sales_rank=5000,
                buybox_price_pence=3000, amazon_on_listing=False, fba_offer_count=1,
                lowest_fba_offer_pence=None, est_monthly_sales=40.0, buybox_avg_90d_pence=3000,
                rank_history_days=400, hazmat=False, package_weight_kg=0.2,
                package_longest_cm=10.0, package_dims_sum_cm=20.0,
                fba_fulfilment_fee_pence=200, referral_fee_percentage=15.0,
                leaf_category_id=None, leaf_category_rank=None,
            ),
        }

    monkeypatch.setattr(keepa_client, "stage2_full", fake_stage2)

    from app.config import get_config
    from app.pricing import fees as fees_module

    app_cfg = dict(get_config())
    app_cfg["candidate_finder"] = {
        "max_sales_rank": 120000, "min_buybox_pence": 2000, "max_results": 50, "min_fba_offers": 2,
    }
    fee_provider = fees_module.build_fee_provider(db_session, app_cfg)

    found = candidate_finder.find_candidates(db_session, app_cfg, _cfg(), fee_provider)
    assert found == []


def test_find_candidates_drops_products_needing_too_deep_a_discount(db_session, monkeypatch):
    """max_discount_from_sell: a product that clears ROI/profit only at a
    buy price no wholesaler would offer (Energizer AAA 24-pack, £8.84 sell,
    £2.05 target = 77% off, 2026-10-10) is noise on a sourcing list. Same
    price, same everything, except a fee large enough to push the target
    past 50% off."""
    monkeypatch.setattr(keepa_client, "find_asins", lambda db, params, n: ["B0SHALLOW", "B0DEEP"])

    def stage2(asin, fba_fee):
        return keepa_client.Stage2Result(
            asin=asin, title=asin, category="Toys & Games", sales_rank=5000,
            buybox_price_pence=3000, amazon_on_listing=False, fba_offer_count=2,
            lowest_fba_offer_pence=None, est_monthly_sales=40.0, buybox_avg_90d_pence=3000,
            rank_history_days=400, hazmat=False, package_weight_kg=0.2,
            package_longest_cm=10.0, package_dims_sum_cm=20.0,
            fba_fulfilment_fee_pence=fba_fee, referral_fee_percentage=15.0,
            leaf_category_id=None, leaf_category_rank=None,
        )

    monkeypatch.setattr(keepa_client, "stage2_full",
                        lambda db, asins: {"B0SHALLOW": stage2("B0SHALLOW", 200), "B0DEEP": stage2("B0DEEP", 1500)})

    from app.config import get_config
    from app.pricing import fees as fees_module

    app_cfg = dict(get_config())
    app_cfg["fees"] = {**app_cfg["fees"], "fulfilment": "fba"}   # the test turns on the FBA fee
    finder = {"max_sales_rank": 120000, "min_buybox_pence": 2000, "max_results": 50}
    fee_provider = fees_module.build_fee_provider(db_session, app_cfg)

    app_cfg["candidate_finder"] = finder
    assert {c.asin for c in candidate_finder.find_candidates(db_session, app_cfg, _cfg(), fee_provider)} == {
        "B0SHALLOW", "B0DEEP"}

    app_cfg["candidate_finder"] = {**finder, "max_discount_from_sell": 0.50}
    found = candidate_finder.find_candidates(db_session, app_cfg, _cfg(), fee_provider)
    assert [c.asin for c in found] == ["B0SHALLOW"]
    assert 1 - found[0].target_buy_price_pence / 3000 <= 0.50
