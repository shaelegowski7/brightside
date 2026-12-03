"""FastAPI entrypoint — mirrors sentimentfx-backend's structure: routes and
scheduler startup live in main.py, DB session handling in database.py.
Schema is Alembic-managed (`alembic upgrade head` runs as the Railway
release step — see Procfile), not create_all(), per this project's stack."""
import asyncio

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from . import attention, auth, business_dashboard, buy_list, sales, crawl_runner, dashboard, models, monitoring, purchases, scan, schemas
from .config import get_config, get_settings
from .database import engine, get_db
from .decision.engine import DecisionConfig
from .pricing import fees
from .scheduler import run_candidate_finder, scheduler, start_scheduler

app = FastAPI(title="FBA Deal Scanner")

# Only enabled if PWA_ORIGIN is set (Phase 2 /scan, called cross-origin
# from a separately-deployed PWA) -- empty means CORS is off entirely, not
# "allow everything".
_pwa_origin = get_settings().pwa_origin
if _pwa_origin:
    app.add_middleware(
        CORSMiddleware, allow_origins=[_pwa_origin], allow_methods=["POST", "GET", "PATCH"],
        allow_headers=["*"], allow_credentials=False,
    )

start_scheduler()


@app.get("/")
def root():
    return {"message": "FBA Deal Scanner"}


@app.get("/status/summary")
def status_summary(hours: int = 24, db: Session = Depends(get_db)):
    return monitoring.build_summary(db, hours=hours)


@app.get("/deals")
def deals_dashboard():
    """Retired standalone HTML dashboard -- the PWA's own "Green Deals" tab
    (pwa/src/components/ConfirmedDeals.tsx) shows the same data via
    /deals.json and now sits behind real per-user Supabase login + MFA, so
    a second, separately-authenticated surface for the same data was no
    longer worth maintaining. Redirects to the PWA rather than 404ing --
    anyone with this URL bookmarked lands somewhere useful."""
    pwa_origin = get_settings().pwa_origin
    if not pwa_origin:
        raise HTTPException(status_code=404, detail="not found")
    return RedirectResponse(pwa_origin)


@app.get("/deals.json", response_model=list[schemas.ConfirmedDeal])
def deals_json(db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)):
    """Same query the old /deals HTML dashboard used, as JSON -- feeds the
    PWA's confirmed-deals view (see pwa/src/api.ts)."""
    rows = dashboard.get_confirmed_deals(db)
    return [
        schemas.ConfirmedDeal(
            title=r.title,
            retailer=r.retailer,
            retailer_url=r.retailer_url,
            asin=r.asin,
            match_confidence=r.match_confidence,
            buy_price_pence=r.buy_price_pence,
            sell_price_pence=r.sell_price_pence,
            net_profit_pence=r.net_profit_pence,
            roi=r.roi,
            est_monthly_sales=r.est_monthly_sales,
            verdict=r.verdict,
            flags=r.flags,
            ts=r.ts,
            amazon_url=f"https://www.amazon.co.uk/dp/{r.asin}" if r.asin else None,
        )
        for r in rows
    ]


@app.post("/purchases")
def create_purchase(
    body: schemas.PurchaseCreate, db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)
):
    try:
        purchase = purchases.log_purchase(db, body.asin, body.qty, body.actual_buy_price, body.notes)
    except purchases.NoScoreFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {
        "id": purchase.id, "score_id": purchase.score_id, "qty": purchase.qty,
        "actual_buy_price": purchase.actual_buy_price, "notes": purchase.notes, "ts": purchase.ts,
    }


@app.post("/outcomes")
def create_outcome(
    body: schemas.OutcomeCreate, db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)
):
    try:
        outcome = purchases.log_outcome(
            db, body.purchase_id, body.sold_price, body.sold_date, body.actual_fees, body.notes
        )
    except purchases.PurchaseNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except purchases.OutcomeAlreadyExistsError as e:
        raise HTTPException(status_code=409, detail=str(e))
    return {
        "purchase_id": outcome.purchase_id, "sold_price": outcome.sold_price, "sold_date": outcome.sold_date,
        "actual_fees": outcome.actual_fees, "notes": outcome.notes,
    }


@app.post("/scan", response_model=schemas.ScanResponse)
def create_scan(
    body: schemas.ScanRequest, db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)
):
    app_cfg = get_config()
    decision_cfg = DecisionConfig.from_app_config(app_cfg)
    fee_provider = fees.build_fee_provider(db, app_cfg)
    return scan.run_scan(db, body.ean, body.buy_price, decision_cfg, fee_provider, app_cfg)


@app.post("/crawl")
def trigger_crawl(
    body: schemas.CrawlTriggerRequest | None = None, _: auth.AuthedUser = Depends(auth.require_user)
):
    # body itself is None for a bodyless POST (the PWA's default "run
    # everything" button) -- treated the same as body.sources being None.
    sources = body.sources if body else None
    started, status = crawl_runner.start_crawl(sources)
    return {"started": started, **status}


@app.post("/candidates/refresh")
def refresh_candidates(_: auth.AuthedUser = Depends(auth.require_user)):
    """Runs the reverse candidate search on demand (it's also on a timer,
    see scheduler.run_candidate_finder). Synchronous, unlike /crawl: one
    Keepa finder call plus a single batched stage2 lookup takes seconds,
    not the minutes a full multi-source crawl does, so there's no reason
    for the background-thread + polling machinery here."""
    return {"new_candidates": run_candidate_finder()}


@app.get("/candidates.json")
def candidates_json(db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)):
    """Current sourcing shortlist, cheapest-to-source-relative-to-Amazon
    first (i.e. most realistic asks first, same ordering as the Discord
    post). These are targets, not deals -- see candidate_finder.py."""
    rows = (
        db.query(models.CandidateAsin)
        .order_by((models.CandidateAsin.target_buy_price / models.CandidateAsin.buybox_price).desc())
        .limit(200)
        .all()
    )
    return [
        {
            "asin": r.asin,
            "title": r.title,
            "buybox_price_pence": r.buybox_price,
            "target_buy_price_pence": r.target_buy_price,
            "discount_required_pct": round(1 - (r.target_buy_price / r.buybox_price), 4) if r.buybox_price else None,
            "sales_rank": r.sales_rank,
            "fba_offer_count": r.fba_offer_count,
            "est_monthly_sales": r.est_monthly_sales,
            "amazon_url": f"https://www.amazon.co.uk/dp/{r.asin}",
            "first_seen": r.first_seen,
            "last_seen": r.last_seen,
        }
        for r in rows
    ]


@app.get("/crawl/status")
def crawl_status(_: auth.AuthedUser = Depends(auth.require_user)):
    return crawl_runner.get_status()


_CRAWL_WS_ACTIVE_POLL_INTERVAL_S = 0.3
_CRAWL_WS_IDLE_POLL_INTERVAL_S = 3.0
_CRAWL_WS_AUTH_TIMEOUT_S = 10.0


@app.websocket("/crawl/ws")
async def crawl_ws(websocket: WebSocket):
    """Live crawl status, replacing the PWA's old fixed-interval REST
    polling. Auth can't use the Authorization header /crawl and
    /crawl.json use -- the browser's native WebSocket API has no way to set
    custom headers on the handshake -- and a ?token= query param would put
    it in server/proxy logs and browser history, exactly what auth.py's
    header-not-query-param choice on every other route exists to avoid. So
    the Supabase access token is sent as the first text message after
    connecting instead, checked before anything else happens.

    Pushes crawl_runner's in-memory state on a short internal poll (not
    true pub/sub off the background crawl thread -- that would need
    asyncio.run_coroutine_threadsafe bridging from a plain thread, real
    complexity for a 3-user tool) and only sends when it actually changed,
    so the client gets near-real-time updates without the server hammering
    itself or the client re-requesting on its own timer. Polls at the fast
    interval while a crawl is actually running and backs off to the slow
    one otherwise -- the Green Deals tab stays connected for as long as it's
    open (see pwa/src/components/CrawlPanel.tsx), which without this would
    mean polling every 300ms indefinitely even with nothing happening."""
    await websocket.accept()
    try:
        token = await asyncio.wait_for(websocket.receive_text(), timeout=_CRAWL_WS_AUTH_TIMEOUT_S)
    except asyncio.TimeoutError:
        await websocket.close(code=4001, reason="no token received in time")
        return
    except WebSocketDisconnect:
        return

    try:
        # auth.authenticate()'s token-verification step is a blocking
        # network call (supabase-py, no async client) -- this handler is a
        # genuine async def sharing the event loop with every other
        # request, so run it off-thread rather than stalling everything
        # else in flight for the round-trip.
        await asyncio.to_thread(auth.authenticate, token)
    except auth.AuthError as e:
        await websocket.close(code=4001, reason=e.reason)
        return

    last_sent: dict | None = None
    try:
        while True:
            status = crawl_runner.get_status()
            if status != last_sent:
                await websocket.send_json(status)
                last_sent = status
            poll_interval = _CRAWL_WS_ACTIVE_POLL_INTERVAL_S if status["running"] else _CRAWL_WS_IDLE_POLL_INTERVAL_S
            await asyncio.sleep(poll_interval)
    except WebSocketDisconnect:
        pass


@app.get("/buys.json")
def buys_json(db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)):
    """The PWA's Buys tab: confirmed buys, scanner finds waiting for a
    yes/no, bought, and the bin (app/buy_list.py). The client splits by status.
    scanner_on says whether the automatic deal polls are running
    (config.yaml live_pipeline.enabled), so the Scanner section can say so."""
    scanner_on = bool((get_config().get("live_pipeline") or {}).get("enabled", True))
    return {"items": buy_list.list_items(db), "scanner_on": scanner_on}


@app.post("/buys")
def create_buy(
    body: schemas.BuyCreate, db: Session = Depends(get_db), user: auth.AuthedUser = Depends(auth.require_user)
):
    try:
        item = buy_list.create_manual(db, user_email=user.email, **body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return buy_list.to_dict(item)


@app.patch("/buys/{item_id}")
def update_buy(
    item_id: int, body: schemas.BuyUpdate, db: Session = Depends(get_db),
    user: auth.AuthedUser = Depends(auth.require_user),
):
    """Confirm (status=buy), bin, mark bought, restore, or edit notes/qty."""
    try:
        item = buy_list.update_item(db, item_id, user_email=user.email, **body.model_dump())
    except buy_list.ItemNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return buy_list.to_dict(item)


@app.get("/dashboard.json")
def dashboard_json(
    refresh: str = "", db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)
):
    """The PWA's Dashboard tab: the Brightside Google Sheet joined to live
    Seller Central stock, listings and orders (app/business_dashboard.py).
    Cached for 10 minutes; ?refresh=true re-reads (at most once a minute),
    ?refresh=listings re-reads just listings + stock (at most every 15s).
    Each source reports its own ok/error, so a sheet that isn't shared yet
    still leaves the Seller Central sections working."""
    mode: bool | str = "listings" if refresh == "listings" else refresh.lower() in ("true", "1", "all")
    return {**business_dashboard.get_dashboard(refresh=mode), "dismissed": attention.list_dismissals(db)}


@app.get("/sales.json")
def sales_json(refresh: bool = False, db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)):
    """Every Amazon order line since the account's first sale, for the
    Dashboard's sales explorer (app/sales.py). Kept in the database and
    synced from Amazon's orders report in the background at most every 30
    minutes (?refresh=true: every 2); `syncing` is true while that runs."""
    status = sales.ensure_fresh(refresh=refresh)
    return {**sales.list_sales(db), **status}


@app.post("/sales/costs")
def sales_set_cost(
    body: schemas.CostSet, db: Session = Depends(get_db), user: auth.AuthedUser = Depends(auth.require_user)
):
    """Sets (or with cost=null removes) one product's cost per unit."""
    try:
        sales.set_cost(db, body.asin, None if body.cost is None else round(body.cost * 100), user_email=user.email)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"costs": sales.list_costs(db)}


@app.post("/sales/costs/import")
def sales_import_costs(
    body: schemas.CostImport, db: Session = Depends(get_db), user: auth.AuthedUser = Depends(auth.require_user)
):
    """Costs from pasted text: the buy sheet's Stock & Sales tab as CSV, or
    lines of ASIN and cost per unit."""
    result = sales.import_costs(db, body.text, user_email=user.email)
    if not result["imported"]:
        raise HTTPException(status_code=422, detail="No ASIN + cost pairs found in that text")
    return {**result, "costs": sales.list_costs(db)}


@app.get("/dashboard/prices.json")
def dashboard_prices(refresh: bool = False, _: auth.AuthedUser = Depends(auth.require_user)):
    """Lowest FBA / FBM prices from other sellers for every product on the
    dashboard, keyed by ASIN. Fetched in the background (about 90 seconds
    for ~120 products) and cached for 30 minutes; `updating` is true while
    a fetch is running, and the app polls until it's done."""
    return business_dashboard.get_prices(refresh=refresh)


@app.post("/dashboard/recheck-listing")
def dashboard_recheck_listing(
    body: schemas.ListingRecheck, db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)
):
    """The Needs attention section's per-listing Recheck: asks Amazon about
    one SKU now and returns the updated dashboard plus `recheck` (fixed or not)."""
    try:
        data = business_dashboard.recheck_listing(body.sku)
    except business_dashboard.seller_central.SellerCentralError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {**data, "dismissed": attention.list_dismissals(db)}


@app.post("/dashboard/dismiss")
def dashboard_dismiss(
    body: schemas.AttentionDismiss, db: Session = Depends(get_db), user: auth.AuthedUser = Depends(auth.require_user)
):
    """Removes an item from Needs attention for everyone (app/attention.py)."""
    try:
        attention.dismiss(db, kind=body.kind, key=body.key, signature=body.signature, title=body.title,
                          user_email=user.email)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"dismissed": attention.list_dismissals(db)}


@app.post("/dashboard/restore")
def dashboard_restore(
    body: schemas.AttentionRestore, db: Session = Depends(get_db), _: auth.AuthedUser = Depends(auth.require_user)
):
    """Puts a removed item back on Needs attention."""
    try:
        attention.restore(db, body.id)
    except attention.DismissalNotFound as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"dismissed": attention.list_dismissals(db)}


@app.get("/health")
def health():
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        db_ok = True
    except Exception as e:
        print(f"[HEALTH] db check failed: {e}")
        db_ok = False
    status = "ok" if db_ok and scheduler.running else "degraded"
    return {
        "status": status,
        "checks": {
            "db": "ok" if db_ok else "error",
            "scheduler": "ok" if scheduler.running else "not_running",
        },
    }
