import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { dismissAttention, getDashboard, getPrices, recheckListing, restoreAttention } from "../api";
import type {
  ApiError, DashAttentionKind, DashBuy, DashboardData, DashDismissal, DashPrice, DashPrices, DashStockRow,
} from "../types";

// The Dashboard tab: the Brightside Google Sheet (buys, stock, profit) joined
// to live Seller Central data (stock counts, listings, orders). Everything
// comes from GET /dashboard.json -- see app/business_dashboard.py.

const PIPELINE = ["Ordered", "In transit", "At home", "At Amazon"];

const gbpFmt = new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" });
function gbp(n: number | null | undefined): string {
  return n === null || n === undefined ? "—" : gbpFmt.format(n);
}
function whole(n: number | null | undefined): string {
  return n === null || n === undefined ? "—" : Math.round(n).toLocaleString("en-GB");
}
function pct(n: number | null | undefined): string {
  return n === null || n === undefined ? "—" : `${(n * 100).toFixed(1)}%`;
}
function amazonUrl(asin: string): string {
  return `https://www.amazon.co.uk/dp/${asin}`;
}
function sellerCentralUrl(sku: string): string {
  return `https://sellercentral.amazon.co.uk/myinventory/inventory?searchTerm=${encodeURIComponent(sku)}`;
}
function timeAgo(iso: string): string {
  const mins = Math.round((Date.now() - new Date(iso).getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins} min ago`;
  return new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

const SOURCE_LABELS: Record<string, string> = {
  sheet: "Google Sheet",
  inventory: "FBA stock",
  listings: "Listings",
  orders: "Orders",
};

export function BusinessDashboard({ onAuthLost }: { onAuthLost: () => void }) {
  const [data, setData] = useState<DashboardData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);

  function load(refresh = false) {
    if (refresh) setRefreshing(true);
    else setLoading(true);
    setError(null);
    getDashboard(refresh)
      .then(setData)
      .catch((err: unknown) => {
        const apiErr = err as ApiError;
        if (apiErr.status === 401) {
          onAuthLost();
          return;
        }
        setError(apiErr.message ?? "Failed to load the dashboard");
      })
      .finally(() => {
        setLoading(false);
        setRefreshing(false);
      });
  }

  useEffect(() => load(), []);

  // Lowest prices load separately (the server needs ~90s to ask Amazon),
  // polling every 8s while a fetch is running.
  const [prices, setPrices] = useState<DashPrices | null>(null);
  const pollTimer = useRef<ReturnType<typeof setTimeout> | null>(null);

  function loadPrices(refresh = false) {
    if (pollTimer.current) clearTimeout(pollTimer.current);
    getPrices(refresh)
      .then((p) => {
        setPrices(p);
        if (p.updating) pollTimer.current = setTimeout(() => loadPrices(), 8000);
      })
      .catch((err: unknown) => {
        if ((err as ApiError).status === 401) onAuthLost();
        else setPrices((cur) => ({ ...(cur ?? { prices: {}, checked_at: null, partial: false }), updating: false,
          error: (err as ApiError).message ?? "Couldn't get prices" }));
      });
  }

  useEffect(() => {
    if (data && !prices) loadPrices();
  }, [data]);

  useEffect(() => () => {
    if (pollTimer.current) clearTimeout(pollTimer.current);
  }, []);

  const [recheck, setRecheck] = useState<RecheckState>({ all: false, sku: null, fixed: [], still: {}, error: null });

  function recheckFailed(err: unknown) {
    const apiErr = err as ApiError;
    if (apiErr.status === 401) {
      onAuthLost();
      return;
    }
    setRecheck((r) => ({ ...r, error: apiErr.message ?? "Couldn't reach Amazon" }));
  }

  // Re-reads every listing (and FBA stock) from Amazon, skipping the cache.
  function recheckAll() {
    const before = new Map((data?.amazon?.listing_problems ?? []).map((p) => [p.sku, p.title || p.sku]));
    setRecheck((r) => ({ ...r, all: true, error: null }));
    getDashboard("listings")
      .then((d) => {
        setData(d);
        const still = new Set((d.amazon?.listing_problems ?? []).map((p) => p.sku));
        const cleared = [...before].filter(([sku]) => !still.has(sku)).map(([, title]) => title);
        setRecheck((r) => ({ ...r, fixed: [...cleared, ...r.fixed], still: {} }));
      })
      .catch(recheckFailed)
      .finally(() => setRecheck((r) => ({ ...r, all: false })));
  }

  // Remove from / put back on Needs attention (shared by everyone).
  const [movingKey, setMovingKey] = useState<string | null>(null);

  function removeItem(item: AttentionItem) {
    setMovingKey(itemId(item));
    setRecheck((r) => ({ ...r, error: null }));
    dismissAttention({ kind: item.kind, key: item.key, signature: item.signature, title: item.title })
      .then((res) => setData((d) => (d ? { ...d, dismissed: res.dismissed } : d)))
      .catch(recheckFailed)
      .finally(() => setMovingKey(null));
  }

  function restoreItem(d: DashDismissal) {
    setMovingKey(`r-${d.id}`);
    setRecheck((r) => ({ ...r, error: null }));
    restoreAttention(d.id)
      .then((res) => setData((cur) => (cur ? { ...cur, dismissed: res.dismissed } : cur)))
      .catch(recheckFailed)
      .finally(() => setMovingKey(null));
  }

  // Asks Amazon about one listing now.
  function recheckOne(sku: string, title: string) {
    setRecheck((r) => ({ ...r, sku, error: null }));
    recheckListing(sku)
      .then((d) => {
        setData(d);
        const res = d.recheck;
        setRecheck((r) => {
          const still = { ...r.still };
          delete still[sku];
          if (res && !res.fixed) still[sku] = res.checked_at;
          return { ...r, fixed: res?.fixed ? [title || sku, ...r.fixed] : r.fixed, still };
        });
      })
      .catch(recheckFailed)
      .finally(() => setRecheck((r) => ({ ...r, sku: null })));
  }

  if (loading) {
    return (
      <div className="card">
        <p className="muted">Loading the dashboard from the sheet and Seller Central…</p>
      </div>
    );
  }

  if (error || !data) {
    return (
      <div className="card">
        <p role="alert">{error ?? "No data"}</p>
        <button type="button" className="btn-secondary" onClick={() => load()}>
          Retry
        </button>
      </div>
    );
  }

  return (
    <div className="dash">
      <Toolbar data={data} refreshing={refreshing} onRefresh={() => load(true)} />
      <SheetNotice data={data} />
      <Kpis data={data} />
      <Attention
        data={data}
        recheck={recheck}
        movingKey={movingKey}
        onRecheckAll={recheckAll}
        onRecheckOne={recheckOne}
        onRemove={removeItem}
        onRestore={restoreItem}
      />
      {data.sheet && <BuyList buys={data.sheet.buy_list} byStatus={data.sheet.by_status} />}
      {data.stock && (
        <StockTable rows={data.stock} hasSheet={!!data.sheet} prices={prices} onRefreshPrices={() => loadPrices(true)} />
      )}
      {data.orders && <Orders orders={data.orders} />}
      {data.sheet && data.sheet.monthly.length > 0 && <Monthly rows={data.sheet.monthly} />}
      {data.sheet && data.sheet.suppliers.length > 0 && <Suppliers rows={data.sheet.suppliers} />}
    </div>
  );
}

function Toolbar({ data, refreshing, onRefresh }: { data: DashboardData; refreshing: boolean; onRefresh: () => void }) {
  return (
    <div className="dash-toolbar">
      <div>
        <h2 className="dash-title">Brightside dashboard</h2>
        <div className="dash-sources">
          {Object.entries(data.sources).map(([key, s]) => (
            <span
              key={key}
              className={`source-chip ${s.ok ? (s.partial ? "is-partial" : "is-ok") : "is-error"}`}
              title={s.ok ? `${s.rows ?? 0} rows${s.partial ? " (partial: Amazon rate limit)" : ""}` : s.error}
            >
              {s.ok ? "✓" : "!"} {SOURCE_LABELS[key] ?? key}
            </span>
          ))}
          <span className="muted small">Updated {timeAgo(data.generated_at)}</span>
        </div>
      </div>
      <button type="button" className="btn-secondary" onClick={onRefresh} disabled={refreshing}>
        {refreshing ? "Refreshing…" : "Refresh"}
      </button>
    </div>
  );
}

function SheetNotice({ data }: { data: DashboardData }) {
  const s = data.sources.sheet;
  if (!s || s.ok) return null;
  return (
    <div className="card notice">
      <strong>The Google Sheet isn't connected yet.</strong>
      <p className="small">{s.error}</p>
      {s.share_with ? (
        <p className="small">
          Open the sheet → Share → add <code>{s.share_with}</code> as a <strong>Viewer</strong>, then press Refresh.
        </p>
      ) : (
        <p className="small">
          Until it is, the buy list, stock values and profit are hidden; Seller Central stock, listings and orders
          below are live.
        </p>
      )}
    </div>
  );
}

function Kpi({ label, value, sub, tone }: { label: string; value: string; sub?: string; tone?: "good" | "bad" }) {
  return (
    <div className="kpi">
      <div className="kpi-label">{label}</div>
      <div className={`kpi-value ${tone ? `tone-${tone}` : ""}`}>{value}</div>
      {sub && <div className="kpi-sub">{sub}</div>}
    </div>
  );
}

function Kpis({ data }: { data: DashboardData }) {
  const k = data.sheet?.kpis;
  const a = data.amazon;
  const o = data.orders;
  return (
    <div className="kpi-grid">
      {k && (
        <>
          <Kpi
            label="Profit on sales"
            value={gbp(k.profit)}
            sub={`${pct(k.roi)} ROI · ${pct(k.margin)} margin`}
            tone={k.profit >= 0 ? "good" : "bad"}
          />
          <Kpi
            label="After expenses"
            value={gbp(k.net_profit)}
            sub={`${gbp(k.expenses)} expenses`}
            tone={k.net_profit >= 0 ? "good" : "bad"}
          />
          <Kpi label="Money in stock" value={gbp(k.stock_value)} sub={`${whole(k.units_in_stock)} units · ${k.open_buys} open buys`} />
          <Kpi label="Sold to date" value={whole(k.units_sold)} sub={`${gbp(k.gross_sales)} gross · ${gbp(k.net_received)} net`} />
        </>
      )}
      {a && (
        <Kpi
          label="At Amazon now"
          value={whole(a.fulfillable)}
          sub={`${whole(a.inbound)} inbound · ${whole(a.reserved)} reserved · ${a.skus_in_stock} SKUs`}
        />
      )}
      {a && <Kpi label="Listings" value={whole(a.listings)} sub={`${a.listings_buyable} buyable · ${a.listing_problems.length} with errors`} />}
      {o && (
        <Kpi
          label={`Orders, last ${o.days} days`}
          value={whole(o.orders)}
          sub={`${gbp(o.revenue)} · ${o.items} items · ${o.to_ship} FBM to ship`}
        />
      )}
    </div>
  );
}

interface RecheckState {
  all: boolean;                    // "Recheck with Amazon" running
  sku: string | null;              // a single listing's Recheck running
  fixed: string[];                 // titles that cleared while this page was open
  still: Record<string, string>;   // sku -> when a single Recheck found it still failing
  error: string | null;
}

function clock(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  const t = d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === new Date().toDateString()) return `today ${t}`;
  return `${d.toLocaleDateString("en-GB", { day: "numeric", month: "short" })} ${t}`;
}

// Every Needs attention entry, flattened so removals can match any kind.
// `signature` is the problem's text: a removal only hides the item while
// the text is the same, so a new, different problem shows up again.
interface AttentionItem {
  kind: DashAttentionKind;
  key: string;
  signature: string;
  title: string;
  render: ReactNode;
}

function itemId(i: { kind: string; key: string }): string {
  return `${i.kind}:${i.key}`;
}

function who(email: string | null): string {
  return email ? email.split("@")[0] : "someone";
}

const KIND_BADGE: Record<DashAttentionKind, ReactNode> = {
  listing_error: <span className="badge badge-reject">Listing error</span>,
  stock_mismatch: <span className="badge badge-flags">Stock mismatch</span>,
  to_list: <span className="chip">To list</span>,
};

function Attention({
  data,
  recheck,
  movingKey,
  onRecheckAll,
  onRecheckOne,
  onRemove,
  onRestore,
}: {
  data: DashboardData;
  recheck: RecheckState;
  movingKey: string | null;
  onRecheckAll: () => void;
  onRecheckOne: (sku: string, title: string) => void;
  onRemove: (item: AttentionItem) => void;
  onRestore: (d: DashDismissal) => void;
}) {
  const [showRemoved, setShowRemoved] = useState(false);

  const items: AttentionItem[] = [
    ...(data.amazon?.listing_problems ?? []).map((p) => ({
      kind: "listing_error" as const,
      key: p.sku,
      signature: p.issues.map((i) => i.message).sort().join("\n"),
      title: p.title || p.sku,
      render: (
        <>
          <span className={p.buyable ? "chip" : "chip chip-bad"}>{p.buyable ? "Still selling" : "Not buyable"}</span>
          <a href={sellerCentralUrl(p.sku)} target="_blank" rel="noreferrer">
            {p.title || p.sku}
          </a>
          <span className="muted small"> · {p.sku}</span>
          {p.issues.map((i, n) => (
            <div key={n} className="small attention-detail">
              {i.message}
            </div>
          ))}
          <div className="attention-meta small">
            {p.last_updated && <span>Last edited {clock(p.last_updated)}</span>}
            <span>Checked {clock(p.checked_at)}</span>
            <button
              type="button"
              className="link-btn"
              disabled={recheck.sku === p.sku || recheck.all}
              onClick={() => onRecheckOne(p.sku, p.title)}
            >
              {recheck.sku === p.sku ? "Checking…" : "Recheck"}
            </button>
          </div>
          {recheck.still[p.sku] && (
            <div className="small attention-still">
              Amazon still reports this error. After an edit it can take a while, sometimes hours, before Amazon
              rechecks the listing.
            </div>
          )}
        </>
      ),
    })),
    ...(data.stock ?? [])
      .filter((r) => r.flag && !(r.issues && r.flag.startsWith("Listing has")))
      .map((r) => ({
        kind: "stock_mismatch" as const,
        key: r.asin,
        signature: r.flag ?? "",
        title: r.title || r.asin,
        render: (
          <>
            <a href={amazonUrl(r.asin)} target="_blank" rel="noreferrer">
              {r.title || r.asin}
            </a>
            <div className="small attention-detail">{r.flag}</div>
          </>
        ),
      })),
    ...(data.stock ?? [])
      .filter((r) => r.todo)
      .map((r) => ({
        kind: "to_list" as const,
        key: r.asin,
        signature: r.todo ?? "",
        title: r.title || r.asin,
        render: (
          <>
            <a href={amazonUrl(r.asin)} target="_blank" rel="noreferrer">
              {r.title || r.asin}
            </a>
            <div className="small attention-detail">
              {r.todo}: {whole(r.sheet_at_home)} at home, {whole(r.sheet_on_way)} on the way
            </div>
          </>
        ),
      })),
  ];

  const removals = new Map((data.dismissed ?? []).map((d) => [itemId(d), d]));
  const isRemoved = (i: AttentionItem) => removals.get(itemId(i))?.signature === i.signature;
  const shown = items.filter((i) => !isRemoved(i));
  const removed = items.filter(isRemoved).map((i) => ({ item: i, by: removals.get(itemId(i))! }));

  if (!shown.length && !removed.length && !recheck.fixed.length) return null;
  return (
    <section className="card dash-section">
      <div className="attention-head">
        <h2>
          Needs attention <span className="count">{shown.length}</span>
        </h2>
        <div className="attention-tools">
          {data.listings_checked_at && (
            <span className="muted small">Listings checked {clock(data.listings_checked_at)}</span>
          )}
          <button type="button" className="btn-secondary" onClick={onRecheckAll} disabled={recheck.all}>
            {recheck.all ? "Checking…" : "Recheck with Amazon"}
          </button>
        </div>
      </div>
      {recheck.error && (
        <p role="alert" className="attention-error">
          {recheck.error}
        </p>
      )}
      {recheck.fixed.map((t, n) => (
        <p key={`fx-${n}`} className="attention-fixed">
          ✓ Fixed: {t}. Amazon no longer reports an error.
        </p>
      ))}
      {shown.length === 0 ? (
        <p className="muted">Nothing needs attention right now.</p>
      ) : (
        <ul className="attention-list">
          {shown.map((i) => (
            <li key={itemId(i)}>
              <div className="attention-row">
                <div className="attention-body">
                  {KIND_BADGE[i.kind]}
                  {i.render}
                </div>
                <button
                  type="button"
                  className="btn-remove"
                  disabled={movingKey === itemId(i)}
                  onClick={() => onRemove(i)}
                  title="Remove from Needs attention for everyone"
                >
                  {movingKey === itemId(i) ? "…" : "Remove"}
                </button>
              </div>
            </li>
          ))}
        </ul>
      )}
      {removed.length > 0 && (
        <div className="removed-block">
          <button type="button" className="link-btn" onClick={() => setShowRemoved(!showRemoved)}>
            {showRemoved ? "Hide" : "Show"} removed ({removed.length})
          </button>
          {showRemoved && (
            <ul className="attention-list removed-list">
              {removed.map(({ item, by }) => (
                <li key={`r-${by.id}`}>
                  <div className="attention-row">
                    <div className="attention-body">
                      {KIND_BADGE[item.kind]}
                      <span className="removed-title">{item.title}</span>
                      <div className="small attention-detail">
                        Removed by <strong>{who(by.dismissed_by)}</strong> · {clock(by.dismissed_at)}
                      </div>
                    </div>
                    <button
                      type="button"
                      className="btn-remove"
                      disabled={movingKey === `r-${by.id}`}
                      onClick={() => onRestore(by)}
                    >
                      {movingKey === `r-${by.id}` ? "…" : "Restore"}
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

interface BuyGroup {
  key: string;
  product: string;
  asin: string;
  status: string;
  supplier: string;
  units: number;
  value: number;
  cost: number | null;
  refs: string[];
  firstDate: string;
}

function groupBuys(buys: DashBuy[]): BuyGroup[] {
  // The sheet has one row per unit for most buys (71 rows for one LEGO
  // order), so identical rows are shown as one line with a count.
  const groups = new Map<string, BuyGroup>();
  for (const b of buys) {
    const key = [b.asin, b.status, b.supplier, b.cost_per_unit, b.product].join("|");
    const g = groups.get(key) ?? {
      key,
      product: b.product,
      asin: b.asin,
      status: b.status,
      supplier: b.supplier,
      units: 0,
      value: 0,
      cost: b.cost_per_unit,
      refs: [],
      firstDate: b.date,
    };
    g.units += b.units_left;
    g.value += b.stock_value ?? (b.cost_per_unit ?? 0) * b.units_left;
    g.refs.push(b.ref);
    groups.set(key, g);
  }
  const order = (s: string) => {
    const i = PIPELINE.indexOf(s);
    return i < 0 ? 99 : i;
  };
  return [...groups.values()].sort((a, b) => order(a.status) - order(b.status) || b.value - a.value);
}

function refRange(refs: string[]): string {
  return refs.length === 1 ? refs[0] : `${refs[0]} – ${refs[refs.length - 1]}`;
}

function BuyList({
  buys,
  byStatus,
}: {
  buys: DashBuy[];
  byStatus: { status: string; buys: number; units_left: number; value: number }[];
}) {
  const [status, setStatus] = useState<string | null>(null);
  const groups = useMemo(() => groupBuys(buys), [buys]);
  const shown = status ? groups.filter((g) => g.status === status) : groups;
  const stages = byStatus.filter((s) => s.units_left > 0);
  return (
    <section className="card dash-section">
      <h2>Buy list: stock we've paid for and not sold</h2>
      <div className="pipeline">
        <button type="button" className={`stage ${status === null ? "active" : ""}`} onClick={() => setStatus(null)}>
          <span className="stage-name">All</span>
          <span className="stage-num">{whole(stages.reduce((n, s) => n + s.units_left, 0))}</span>
        </button>
        {stages.map((s) => (
          <button
            type="button"
            key={s.status}
            className={`stage ${status === s.status ? "active" : ""}`}
            onClick={() => setStatus(status === s.status ? null : s.status)}
          >
            <span className="stage-name">{s.status}</span>
            <span className="stage-num">{whole(s.units_left)}</span>
            <span className="stage-sub">{gbp(s.value)}</span>
          </button>
        ))}
      </div>
      <div className="table-wrap">
        <table className="dash-table">
          <thead>
            <tr>
              <th>Product</th>
              <th>Status</th>
              <th className="num">Units</th>
              <th className="num">Cost each</th>
              <th className="num">Value</th>
              <th>Supplier</th>
              <th>Rows</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((g) => (
              <tr key={g.key}>
                <td className="product-cell">
                  {g.asin ? (
                    <a href={amazonUrl(g.asin)} target="_blank" rel="noreferrer">
                      {g.product}
                    </a>
                  ) : (
                    g.product
                  )}
                </td>
                <td>
                  <span className={`status-pill status-${g.status.toLowerCase().replace(/\s+/g, "-")}`}>{g.status}</span>
                </td>
                <td className="num">{whole(g.units)}</td>
                <td className="num">{gbp(g.cost)}</td>
                <td className="num">{gbp(g.value)}</td>
                <td className="nowrap">{g.supplier}</td>
                <td className="muted small nowrap">{refRange(g.refs)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

// How far our price sits above the cheapest competitor on the same
// channel (FBA vs FBA, FBM vs FBM). null when we hold the Buy Box, have
// no price, or nobody else sells that way.
function overLowest(r: DashStockRow, p: DashPrice | undefined): number | null {
  if (!p || r.price === null || p.buy_box_ours) return null;
  const low = r.channel === "FBM" ? p.lowest_fbm : p.lowest_fba;
  return low !== null && r.price > low + 0.005 ? r.price - low : null;
}

function StockTable({
  rows,
  hasSheet,
  prices,
  onRefreshPrices,
}: {
  rows: DashStockRow[];
  hasSheet: boolean;
  prices: DashPrices | null;
  onRefreshPrices: () => void;
}) {
  const [query, setQuery] = useState("");
  const [onlyIssues, setOnlyIssues] = useState(false);
  const [onlyOver, setOnlyOver] = useState(false);
  const q = query.trim().toLowerCase();
  const priceOf = (asin: string) => prices?.prices[asin];
  const shown = rows.filter(
    (r) =>
      (!onlyIssues || r.flag || r.todo) &&
      (!onlyOver || overLowest(r, priceOf(r.asin)) !== null) &&
      (!q || r.title.toLowerCase().includes(q) || r.asin.toLowerCase().includes(q) || r.skus.some((s) => s.toLowerCase().includes(q))),
  );
  return (
    <section className="card dash-section">
      <h2>Stock counts{hasSheet ? ": sheet vs Amazon" : " at Amazon"}</h2>
      <div className="table-tools">
        <input
          type="search"
          placeholder="Search product, ASIN or SKU"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          aria-label="Search stock"
        />
        <label className="check">
          <input type="checkbox" checked={onlyIssues} onChange={(e) => setOnlyIssues(e.target.checked)} /> Only problems
        </label>
        <label className="check">
          <input type="checkbox" checked={onlyOver} onChange={(e) => setOnlyOver(e.target.checked)} /> Above lowest price
        </label>
        <span className="muted small">{shown.length} products</span>
      </div>
      <div className="price-status small">
        {prices?.updating ? (
          <span className="muted">Getting lowest prices from Amazon (about a minute and a half)…</span>
        ) : prices?.checked_at ? (
          <span className="muted">
            Lowest prices from other sellers, checked {clock(prices.checked_at)}
            {prices.partial ? " (some missing: Amazon rate limit)" : ""}
          </span>
        ) : null}
        {prices?.error && <span className="tone-bad"> {prices.error}</span>}
        <button type="button" className="link-btn" onClick={onRefreshPrices} disabled={!!prices?.updating}>
          Refresh prices
        </button>
      </div>
      <div className="table-wrap">
        <table className="dash-table">
          <thead>
            <tr>
              <th>Product</th>
              {hasSheet && <th className="num" title="Sheet: units marked At Amazon / on the way / at home">Sheet</th>}
              <th className="num" title="Amazon: available to buy">Available</th>
              <th className="num" title="Amazon: on the way to or being checked in at Amazon">Inbound</th>
              <th className="num" title="Amazon: reserved for orders or moving between warehouses">Reserved</th>
              <th className="num">Our price</th>
              <th className="num" title="Cheapest other seller using FBA, with delivery">Lowest FBA</th>
              <th className="num" title="Cheapest other seller posting it themselves, with delivery">Lowest FBM</th>
              {hasSheet && <th className="num">Stock value</th>}
              <th>Note</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((r) => (
              <tr key={r.asin} className={r.flag ? "row-flag" : r.todo ? "row-todo" : ""}>
                <td className="product-cell">
                  <a href={amazonUrl(r.asin)} target="_blank" rel="noreferrer">
                    {r.title || r.asin}
                  </a>
                  <div className="muted small">
                    {r.asin}
                    {r.skus.length > 0 && ` · ${r.skus.join(", ")}`}
                    {r.channel && ` · ${r.channel}`}
                  </div>
                </td>
                {hasSheet && (
                  <td className="num">
                    {whole(r.sheet_at_amazon)}
                    {(r.sheet_on_way > 0 || r.sheet_at_home > 0) && (
                      <div className="muted small">
                        +{whole(r.sheet_on_way)} way · {whole(r.sheet_at_home)} home
                      </div>
                    )}
                  </td>
                )}
                <td className="num">
                  {whole(r.fulfillable)}
                  {r.fbm_quantity ? <div className="muted small">+{whole(r.fbm_quantity)} FBM</div> : null}
                </td>
                <td className="num">{whole(r.inbound)}</td>
                <td className="num">{whole(r.reserved)}</td>
                <PriceCells row={r} price={priceOf(r.asin)} loading={!prices || (prices.updating && !prices.checked_at)} />
                {hasSheet && <td className="num">{gbp(r.sheet_value)}</td>}
                <td className="note-cell">{r.flag ?? r.todo ?? ""}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function PriceCells({ row, price, loading }: { row: DashStockRow; price: DashPrice | undefined; loading: boolean }) {
  const over = overLowest(row, price);
  const offers = (n: number | undefined) =>
    n ? <div className="muted small">{n === 1 ? "1 offer" : `${n} offers`}</div> : null;
  const pending = loading ? "…" : "—";
  return (
    <>
      <td className={`num ${over !== null ? "price-over" : ""}`}>
        {gbp(row.price)}
        {price?.buy_box_ours && <div className="small tone-good">Buy Box</div>}
        {over !== null && <div className="small">+{gbp(over)} over</div>}
      </td>
      <td className="num">
        {price ? gbp(price.lowest_fba) : pending}
        {offers(price?.fba_offers)}
      </td>
      <td className="num">
        {price ? gbp(price.lowest_fbm) : pending}
        {offers(price?.fbm_offers)}
      </td>
    </>
  );
}

function shortDate(iso: string): string {
  return new Date(iso).toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

function Orders({ orders }: { orders: NonNullable<DashboardData["orders"]> }) {
  const max = Math.max(1, ...orders.per_day.map((d) => d.revenue));
  return (
    <section className="card dash-section">
      <h2>Orders, last {orders.days} days</h2>
      <div className="order-stats">
        <span>
          <strong>{whole(orders.orders)}</strong> orders
        </span>
        <span>
          <strong>{gbp(orders.revenue)}</strong> sales
        </span>
        <span>
          <strong>{whole(orders.items)}</strong> items
        </span>
        <span>
          {orders.fba} FBA · {orders.fbm} FBM
        </span>
        {orders.to_ship > 0 && <span className="tone-bad">{orders.to_ship} FBM waiting to ship</span>}
      </div>
      <div className="bar-chart" role="img" aria-label={`Sales per day, peak ${gbp(max)}`}>
        <div className="bars">
          {orders.per_day.map((d) => (
            <div
              key={d.date}
              className="bar"
              style={{ height: `${Math.max((d.revenue / max) * 100, d.revenue > 0 ? 2 : 0)}%` }}
              title={`${shortDate(d.date)}: ${d.orders} orders, ${gbp(d.revenue)}`}
            />
          ))}
        </div>
        <div className="bar-axis">
          <span>{shortDate(orders.per_day[0]?.date ?? "")}</span>
          <span className="muted small">peak day {gbp(max)}</span>
          <span>{shortDate(orders.per_day[orders.per_day.length - 1]?.date ?? "")}</span>
        </div>
      </div>
    </section>
  );
}

function Monthly({ rows }: { rows: Record<string, string | number>[] }) {
  const cols: [string, string][] = [
    ["buys", "Buys"],
    ["spent_on_stock", "Spent on stock"],
    ["expenses", "Expenses"],
    ["amazon_payout_received", "Amazon payout"],
    ["net_cash", "Net cash"],
    ["running_cash_position", "Running cash"],
  ];
  const money = (v: string | number | undefined) => (typeof v === "number" ? gbp(v) : "—");
  return (
    <section className="card dash-section">
      <h2>Monthly cash</h2>
      <div className="table-wrap">
        <table className="dash-table">
          <thead>
            <tr>
              <th>Month</th>
              {cols.map(([, label]) => (
                <th key={label} className="num">
                  {label}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows
              .filter((r) => cols.some(([k]) => typeof r[k] === "number" && r[k] !== 0))
              .map((r) => (
                <tr key={String(r.month)}>
                  <td>{String(r.month)}</td>
                  {cols.map(([k]) => (
                    <td key={k} className={`num ${typeof r[k] === "number" && (r[k] as number) < 0 ? "tone-bad" : ""}`}>
                      {k === "buys" ? whole(typeof r[k] === "number" ? (r[k] as number) : null) : money(r[k])}
                    </td>
                  ))}
                </tr>
              ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function Suppliers({ rows }: { rows: { supplier: string; buys: number; spent: number; profit: number; units_sold: number }[] }) {
  return (
    <section className="card dash-section">
      <h2>Suppliers</h2>
      <div className="table-wrap">
        <table className="dash-table">
          <thead>
            <tr>
              <th>Supplier</th>
              <th className="num">Rows</th>
              <th className="num">Spent</th>
              <th className="num">Units sold</th>
              <th className="num">Profit</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((s) => (
              <tr key={s.supplier}>
                <td>{s.supplier}</td>
                <td className="num">{whole(s.buys)}</td>
                <td className="num">{gbp(s.spent)}</td>
                <td className="num">{whole(s.units_sold)}</td>
                <td className={`num ${s.profit < 0 ? "tone-bad" : ""}`}>{gbp(s.profit)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}
