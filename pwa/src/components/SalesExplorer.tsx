import { useEffect, useMemo, useRef, useState } from "react";
import { getSales, importCosts, setCost } from "../api";
import type { ApiError, ProductCost, SaleLine, SalesData } from "../types";

// The Dashboard's Sales section: every Amazon order line since the first
// sale (GET /sales.json, app/sales.py), filtered and grouped in the browser
// so every control responds instantly. Dates are UK local time.
//
// Profit per line = sale price - Amazon fees - cost per unit x quantity.
// Fees are Amazon's estimate at the price it sold for (the app can't read
// actual fees); a line without one borrows that product's average. Costs
// come from the product_costs table (imported from the buy sheet, editable
// here). FBM postage isn't known, so FBM profit is before postage.

type Period = "7d" | "30d" | "90d" | "month" | "lastmonth" | "all" | "custom";
type Group = "day" | "week" | "month";
type Metric = "sales" | "profit" | "units" | "orders";
type StatusFilter = "live" | "shipped" | "open" | "cancelled" | "everything";
type SortKey = "sales" | "profit" | "units" | "orders";

const PERIODS: [Period, string][] = [
  ["7d", "7 days"],
  ["30d", "30 days"],
  ["90d", "90 days"],
  ["month", "This month"],
  ["lastmonth", "Last month"],
  ["all", "All time"],
  ["custom", "Custom"],
];
const OPEN_STATUSES = new Set(["Pending", "Unshipped", "PartiallyShipped"]);
const DAY = 86400000;

const gbpFmt = new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" });
const gbp = (n: number) => gbpFmt.format(n);

interface Line extends SaleLine {
  when: Date;
  title: string;
  feeUnit: number | null;    // estimated fees per unit (own estimate, or the product's average)
  costUnit: number | null;
  profit: number | null;     // null: cancelled, unpriced, or no cost/fee to work it out
}

interface Bucket {
  key: string;
  start: Date;
  sales: number;
  profit: number;
  units: number;
  orders: number;
}

function dayStart(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), d.getDate());
}
function weekStart(d: Date): Date {
  const s = dayStart(d);
  return new Date(s.getFullYear(), s.getMonth(), s.getDate() - ((s.getDay() + 6) % 7)); // Monday
}
function monthStart(d: Date): Date {
  return new Date(d.getFullYear(), d.getMonth(), 1);
}
function groupStart(d: Date, g: Group): Date {
  return g === "day" ? dayStart(d) : g === "week" ? weekStart(d) : monthStart(d);
}
function nextGroup(d: Date, g: Group): Date {
  if (g === "month") return new Date(d.getFullYear(), d.getMonth() + 1, 1);
  return new Date(d.getFullYear(), d.getMonth(), d.getDate() + (g === "week" ? 7 : 1));
}
function keyOf(d: Date): string {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}
function bucketLabel(b: Date, g: Group): string {
  if (g === "month") return b.toLocaleDateString("en-GB", { month: "short", year: "numeric" });
  const d = b.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
  return g === "week" ? `w/c ${d}` : b.toLocaleDateString("en-GB", { weekday: "short", day: "numeric", month: "short" });
}
function inputDate(d: Date): string {
  return keyOf(d);
}

function periodRange(p: Period, from: string, to: string, first: Date | null): [Date, Date] {
  const today = dayStart(new Date());
  const tomorrow = new Date(today.getTime() + DAY);
  switch (p) {
    case "7d":
      return [new Date(today.getTime() - 6 * DAY), tomorrow];
    case "30d":
      return [new Date(today.getTime() - 29 * DAY), tomorrow];
    case "90d":
      return [new Date(today.getTime() - 89 * DAY), tomorrow];
    case "month":
      return [monthStart(today), tomorrow];
    case "lastmonth":
      return [new Date(today.getFullYear(), today.getMonth() - 1, 1), monthStart(today)];
    case "all":
      return [first ? dayStart(first) : today, tomorrow];
    case "custom": {
      const a = from ? new Date(`${from}T00:00:00`) : first ? dayStart(first) : today;
      const b = to ? new Date(new Date(`${to}T00:00:00`).getTime() + DAY) : tomorrow;
      return [a, b > a ? b : new Date(a.getTime() + DAY)];
    }
  }
}

function autoGroup(start: Date, end: Date): Group {
  const days = (end.getTime() - start.getTime()) / DAY;
  return days <= 45 ? "day" : days <= 200 ? "week" : "month";
}

function statusMatch(status: string | null, f: StatusFilter): boolean {
  const s = status ?? "";
  if (f === "everything") return true;
  if (f === "cancelled") return s === "Canceled";
  if (f === "shipped") return s === "Shipped";
  if (f === "open") return OPEN_STATUSES.has(s);
  return s !== "Canceled";
}

function csvCell(v: unknown): string {
  const s = v === null || v === undefined ? "" : String(v);
  return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

export function SalesExplorer({ onAuthLost }: { onAuthLost: () => void }) {
  const [data, setData] = useState<SalesData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const poll = useRef<ReturnType<typeof setTimeout> | null>(null);

  const [period, setPeriod] = useState<Period>("30d");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const [group, setGroup] = useState<Group>("day");
  const [metric, setMetric] = useState<Metric>("sales");
  const [channel, setChannel] = useState<"all" | "FBA" | "FBM">("all");
  const [status, setStatus] = useState<StatusFilter>("live");
  const [query, setQuery] = useState("");
  const [asin, setAsin] = useState<string | null>(null);
  const [picked, setPicked] = useState<string | null>(null); // a clicked bar
  const [hovered, setHovered] = useState<string | null>(null);
  const [sortKey, setSortKey] = useState<SortKey>("sales");
  const [ordersShown, setOrdersShown] = useState(25);

  function load(refresh = false) {
    if (poll.current) clearTimeout(poll.current);
    getSales(refresh)
      .then((d) => {
        setData(d);
        setError(null);
        if (d.syncing) poll.current = setTimeout(() => load(), 8000);
      })
      .catch((err: unknown) => {
        if ((err as ApiError).status === 401) onAuthLost();
        else setError((err as ApiError).message ?? "Couldn't load sales");
      });
  }

  useEffect(() => {
    load();
    return () => {
      if (poll.current) clearTimeout(poll.current);
    };
  }, []);

  const lines: Line[] = useMemo(() => {
    const items = data?.items ?? [];
    const costs = data?.costs ?? {};
    // Average estimated fee per unit by product + channel, for lines Amazon
    // hasn't estimated (yet).
    const feeSum = new Map<string, [number, number]>();
    for (const i of items) {
      if (i.fee === null) continue;
      const k = `${i.asin}|${i.channel}`;
      const [t, n] = feeSum.get(k) ?? [0, 0];
      feeSum.set(k, [t + i.fee, n + 1]);
    }
    return items.map((i) => {
      const avg = feeSum.get(`${i.asin}|${i.channel}`);
      const feeUnit = i.fee ?? (avg ? avg[0] / avg[1] : null);
      const costUnit = costs[i.asin]?.cost ?? null;
      const profit =
        i.status !== "Canceled" && i.price !== null && feeUnit !== null && costUnit !== null
          ? i.price - (feeUnit + costUnit) * i.qty
          : null;
      return {
        ...i,
        when: new Date(i.date),
        title: data?.products[i.asin] ?? i.sku ?? i.asin ?? "Unknown product",
        feeUnit,
        costUnit,
        profit,
      };
    });
  }, [data]);
  const first = lines.length ? lines[0].when : null;
  const [start, end] = periodRange(period, from, to, first);

  function choosePeriod(p: Period) {
    setPeriod(p);
    setPicked(null);
    setOrdersShown(25);
    const [s, e] = periodRange(p, from, to, first);
    setGroup(autoGroup(s, e));
    if (p === "custom" && !from) {
      setFrom(inputDate(s));
      setTo(inputDate(new Date(e.getTime() - DAY)));
    }
  }

  const q = query.trim().toLowerCase();
  // Everything except status, so the cancelled count can be shown alongside.
  const scoped = useMemo(
    () =>
      lines.filter(
        (l) =>
          l.when >= start &&
          l.when < end &&
          (channel === "all" || l.channel === channel) &&
          (!asin || l.asin === asin) &&
          (!q || l.title.toLowerCase().includes(q) || (l.sku ?? "").toLowerCase().includes(q) || l.asin.toLowerCase().includes(q)),
      ),
    [lines, start.getTime(), end.getTime(), channel, asin, q],
  );
  const filtered = useMemo(() => scoped.filter((l) => statusMatch(l.status, status)), [scoped, status]);

  const buckets: Bucket[] = useMemo(() => {
    const map = new Map<string, Bucket & { ids: Set<string> }>();
    for (let d = groupStart(start, group); d < end; d = nextGroup(d, group)) {
      map.set(keyOf(d), { key: keyOf(d), start: d, sales: 0, profit: 0, units: 0, orders: 0, ids: new Set() });
    }
    for (const l of filtered) {
      const b = map.get(keyOf(groupStart(l.when, group)));
      if (!b) continue;
      b.sales += l.price ?? 0;
      b.profit += l.profit ?? 0;
      b.units += l.qty;
      b.ids.add(l.order_id);
    }
    return [...map.values()].map(({ ids, ...b }) => ({ ...b, orders: ids.size }));
  }, [filtered, group, start.getTime(), end.getTime()]);

  const inPicked = (l: Line) => !picked || keyOf(groupStart(l.when, group)) === picked;
  const view = picked ? filtered.filter(inPicked) : filtered;

  const kpi = useMemo(() => {
    const orders = new Set(view.map((l) => l.order_id));
    const sales = view.reduce((t, l) => t + (l.price ?? 0), 0);
    const units = view.reduce((t, l) => t + l.qty, 0);
    const fba = new Set(view.filter((l) => l.channel === "FBA").map((l) => l.order_id)).size;
    const unpriced = view.filter((l) => l.price === null).length;
    const cancelled = new Set(scoped.filter((l) => l.status === "Canceled" && inPicked(l)).map((l) => l.order_id)).size;
    const costed = view.filter((l) => l.profit !== null);
    const profit = costed.reduce((t, l) => t + (l.profit ?? 0), 0);
    const costedSales = costed.reduce((t, l) => t + (l.price ?? 0), 0);
    const spend = costed.reduce((t, l) => t + (l.costUnit ?? 0) * l.qty, 0);
    const fees = costed.reduce((t, l) => t + (l.feeUnit ?? 0) * l.qty, 0);
    const noCost = new Set(
      view.filter((l) => l.costUnit === null && l.status !== "Canceled" && l.price !== null).map((l) => l.asin),
    ).size;
    return { orders: orders.size, sales, units, fba, fbm: orders.size - fba, unpriced, cancelled, profit, costedSales,
      spend, fees, noCost, costedLines: costed.length };
  }, [view, scoped, picked, group]);

  const products = useMemo(() => {
    const map = new Map<string, { asin: string; title: string; units: number; sales: number; ids: Set<string>; fba: number;
      fbm: number; profit: number; spend: number; fees: number; feeUnits: number; costed: boolean }>();
    for (const l of view) {
      const p = map.get(l.asin) ?? { asin: l.asin, title: l.title, units: 0, sales: 0, ids: new Set<string>(), fba: 0, fbm: 0,
        profit: 0, spend: 0, fees: 0, feeUnits: 0, costed: false };
      p.units += l.qty;
      p.sales += l.price ?? 0;
      if (l.profit !== null) {
        p.profit += l.profit;
        p.spend += (l.costUnit ?? 0) * l.qty;
        p.costed = true;
      }
      if (l.feeUnit !== null && l.status !== "Canceled") {
        p.fees += l.feeUnit * l.qty;
        p.feeUnits += l.qty;
      }
      p.ids.add(l.order_id);
      if (l.channel === "FBA") p.fba += l.qty;
      else p.fbm += l.qty;
      map.set(l.asin, p);
    }
    const rows = [...map.values()].map((p) => ({ ...p, orders: p.ids.size }));
    return rows.sort((a, b) => b[sortKey] - a[sortKey] || b.sales - a.sales);
  }, [view, sortKey]);

  const orders = useMemo(() => {
    const map = new Map<string, { id: string; when: Date; lines: Line[]; total: number; shipping: number; channel: string;
      status: string; profit: number | null }>();
    for (const l of view) {
      const o = map.get(l.order_id) ?? { id: l.order_id, when: l.when, lines: [], total: 0, shipping: 0, channel: l.channel ?? "",
        status: l.status ?? "", profit: 0 };
      o.lines.push(l);
      o.total += l.price ?? 0;
      o.profit = o.profit === null || l.profit === null ? null : o.profit + l.profit;
      o.shipping += l.shipping ?? 0;
      map.set(l.order_id, o);
    }
    return [...map.values()].sort((a, b) => b.when.getTime() - a.when.getTime());
  }, [view]);

  function downloadCsv() {
    const head = ["date", "order_id", "status", "channel", "sku", "asin", "product", "qty", "item_price", "shipping", "promotion",
      "est_fees_per_unit", "cost_per_unit", "profit"];
    const r2 = (n: number | null) => (n === null ? null : Math.round(n * 100) / 100);
    const body = view.map((l) =>
      [l.when.toISOString(), l.order_id, l.status, l.channel, l.sku, l.asin, l.title, l.qty, l.price, l.shipping, l.promo,
        r2(l.feeUnit), l.costUnit, r2(l.profit)]
        .map(csvCell)
        .join(","),
    );
    const blob = new Blob([[head.join(","), ...body].join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `brightside-sales-${keyOf(start)}-to-${keyOf(new Date(end.getTime() - DAY))}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  }

  const [costError, setCostError] = useState<string | null>(null);
  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [importNote, setImportNote] = useState<string | null>(null);

  function applyCosts(costs: Record<string, ProductCost>) {
    setData((d) => (d ? { ...d, costs } : d));
  }

  function saveCost(asinToSet: string, cost: number | null): Promise<void> {
    setCostError(null);
    return setCost(asinToSet, cost)
      .then((r) => applyCosts(r.costs))
      .catch((err: unknown) => {
        if ((err as ApiError).status === 401) onAuthLost();
        else setCostError((err as ApiError).message ?? "Couldn't save that cost");
        throw err;
      });
  }

  function runImport() {
    setImportNote(null);
    setCostError(null);
    importCosts(importText)
      .then((r) => {
        applyCosts(r.costs);
        setImportNote(`Imported ${r.imported} cost${r.imported === 1 ? "" : "s"}${r.skipped ? ` (${r.skipped} lines skipped)` : ""}.`);
        setImportText("");
      })
      .catch((err: unknown) => {
        if ((err as ApiError).status === 401) onAuthLost();
        else setCostError((err as ApiError).message ?? "Couldn't import those costs");
      });
  }

  if (error && !data) {
    return (
      <section className="card dash-section">
        <h2>Sales</h2>
        <p role="alert">{error}</p>
        <button type="button" className="btn-secondary" onClick={() => load()}>
          Retry
        </button>
      </section>
    );
  }
  if (!data) {
    return (
      <section className="card dash-section">
        <h2>Sales</h2>
        <p className="muted">Loading sales…</p>
      </section>
    );
  }

  const max = Math.max(0, ...buckets.map((b) => b[metric]));
  const min = Math.min(0, ...buckets.map((b) => b[metric]));
  const range = max - min;
  const hasCosts = Object.keys(data.costs ?? {}).length > 0;
  const fmt = (b: Bucket) =>
    `${b.orders} order${b.orders === 1 ? "" : "s"} · ${b.units} unit${b.units === 1 ? "" : "s"} · ${gbp(b.sales)}` +
    (hasCosts ? ` · ${gbp(b.profit)} profit` : "");
  const pctOf = (a: number, b: number) => (b ? `${Math.round((a / b) * 100)}%` : "—");
  const focus = buckets.find((b) => b.key === (hovered ?? picked));
  const metricValue = (n: number) => (metric === "sales" ? gbp(n) : String(Math.round(n)));
  const labelIdx = buckets.length > 2 ? [0, Math.floor(buckets.length / 2), buckets.length - 1] : buckets.map((_, i) => i);

  return (
    <section className="card dash-section sales">
      <div className="attention-head">
        <h2>Sales</h2>
        <div className="attention-tools">
          <span className="muted small">
            {data.syncing
              ? lines.length
                ? "Updating from Amazon…"
                : "Fetching your sales history from Amazon (a couple of minutes the first time)…"
              : data.synced_at
                ? `Synced ${new Date(data.synced_at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}`
                : ""}
            {data.error && <span className="tone-bad"> {data.error}</span>}
          </span>
          <button type="button" className="btn-secondary" onClick={() => load(true)} disabled={data.syncing}>
            Sync now
          </button>
        </div>
      </div>

      <div className="period-chips" role="group" aria-label="Period">
        {PERIODS.map(([p, label]) => (
          <button key={p} type="button" className={`stage ${period === p ? "active" : ""}`} onClick={() => choosePeriod(p)}>
            {label}
          </button>
        ))}
      </div>
      {period === "custom" && (
        <div className="sales-dates">
          <label>
            From <input type="date" value={from} onChange={(e) => { setFrom(e.target.value); setPicked(null); }} />
          </label>
          <label>
            To <input type="date" value={to} onChange={(e) => { setTo(e.target.value); setPicked(null); }} />
          </label>
        </div>
      )}

      <div className="sales-filters">
        <select value={channel} onChange={(e) => { setChannel(e.target.value as typeof channel); setPicked(null); }} aria-label="Channel">
          <option value="all">FBA + FBM</option>
          <option value="FBA">FBA only</option>
          <option value="FBM">FBM only</option>
        </select>
        <select value={status} onChange={(e) => { setStatus(e.target.value as StatusFilter); setPicked(null); }} aria-label="Order status">
          <option value="live">All but cancelled</option>
          <option value="shipped">Shipped</option>
          <option value="open">Not shipped yet</option>
          <option value="cancelled">Cancelled</option>
          <option value="everything">Everything</option>
        </select>
        <select value={group} onChange={(e) => { setGroup(e.target.value as Group); setPicked(null); }} aria-label="Group by">
          <option value="day">By day</option>
          <option value="week">By week</option>
          <option value="month">By month</option>
        </select>
        <input
          type="search"
          placeholder="Search product, SKU or ASIN"
          value={query}
          onChange={(e) => { setQuery(e.target.value); setPicked(null); }}
          aria-label="Search sales"
        />
      </div>

      {(asin || picked) && (
        <div className="active-filters">
          {asin && (
            <button type="button" className="chip chip-x" onClick={() => setAsin(null)}>
              {data.products[asin] ?? asin} ✕
            </button>
          )}
          {picked && (
            <button type="button" className="chip chip-x" onClick={() => setPicked(null)}>
              {bucketLabel(new Date(`${picked}T00:00:00`), group)} ✕
            </button>
          )}
        </div>
      )}

      <div className="kpi-grid sales-kpis">
        <div className="kpi">
          <div className="kpi-label">Sales</div>
          <div className="kpi-value">{gbp(kpi.sales)}</div>
          <div className="kpi-sub">{kpi.orders ? `${gbp(kpi.sales / kpi.orders)} per order` : "—"}</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">Profit (est.)</div>
          <div className={`kpi-value ${kpi.profit < 0 ? "tone-bad" : ""}`}>{kpi.costedLines ? gbp(kpi.profit) : "—"}</div>
          <div className="kpi-sub">
            {kpi.costedLines
              ? `${pctOf(kpi.profit, kpi.costedSales)} margin · ${pctOf(kpi.profit, kpi.spend)} ROI · ${gbp(kpi.fees)} fees`
              : "Add costs below to see profit"}
            {kpi.noCost > 0 && kpi.costedLines > 0 && (
              <div className="tone-bad">
                {kpi.noCost} product{kpi.noCost === 1 ? "" : "s"} without a cost left out
              </div>
            )}
          </div>
        </div>
        <div className="kpi">
          <div className="kpi-label">Orders</div>
          <div className="kpi-value">{kpi.orders}</div>
          <div className="kpi-sub">
            {kpi.fba} FBA · {kpi.fbm} FBM
          </div>
        </div>
        <div className="kpi">
          <div className="kpi-label">Units</div>
          <div className="kpi-value">{kpi.units}</div>
          <div className="kpi-sub">{products.length} products</div>
        </div>
        <div className="kpi">
          <div className="kpi-label">Cancelled</div>
          <div className="kpi-value">{kpi.cancelled}</div>
          <div className="kpi-sub">{kpi.unpriced ? `${kpi.unpriced} line${kpi.unpriced === 1 ? "" : "s"} not priced yet` : "orders"}</div>
        </div>
      </div>

      <div className="metric-toggle" role="group" aria-label="Chart shows">
        {(["sales", "profit", "units", "orders"] as Metric[]).map((m) => (
          <button key={m} type="button" className={metric === m ? "active" : ""} onClick={() => setMetric(m)}>
            {m === "sales" ? "£ Sales" : m === "profit" ? "£ Profit" : m === "units" ? "Units" : "Orders"}
          </button>
        ))}
      </div>
      <div className="sales-chart-info small">
        {focus ? (
          <>
            <strong>{bucketLabel(focus.start, group)}</strong> · {fmt(focus)}
            {!hovered && picked && <span className="muted"> · tap the bar again to clear</span>}
          </>
        ) : (
          <span className="muted">Hover or tap a bar to see it; tap to filter everything below to it.</span>
        )}
      </div>
      <div className="sales-chart" onMouseLeave={() => setHovered(null)}>
        <div className="sales-ymax muted small">
          {max > 0 ? metricValue(max) : ""}
          {min < 0 ? ` (lowest ${metricValue(min)})` : ""}
        </div>
        <div className="sbars">
          {buckets.map((b) => (
            <button
              key={b.key}
              type="button"
              className={`sbar ${picked === b.key ? "is-picked" : ""} ${picked && picked !== b.key ? "is-dim" : ""}`}
              onMouseEnter={() => setHovered(b.key)}
              onFocus={() => setHovered(b.key)}
              onBlur={() => setHovered(null)}
              onClick={() => { setPicked(picked === b.key ? null : b.key); setOrdersShown(25); }}
              aria-label={`${bucketLabel(b.start, group)}: ${fmt(b)}`}
            >
              <span
                className={`sbar-fill ${b[metric] < 0 ? "is-neg" : ""}`}
                style={{ height: range > 0 ? `${Math.max(b[metric] !== 0 ? 2 : 0, (Math.abs(b[metric]) / range) * 100)}%` : 0 }}
              />
            </button>
          ))}
        </div>
        <div className="sales-axis muted small">
          {labelIdx.map((i) => (
            <span key={i}>{buckets[i] ? bucketLabel(buckets[i].start, group) : ""}</span>
          ))}
        </div>
      </div>

      <div className="sales-sub">
        <h3>Products</h3>
        <button type="button" className="link-btn" onClick={downloadCsv} disabled={!view.length}>
          Download CSV ({view.length} lines)
        </button>
      </div>
      {products.length === 0 ? (
        <p className="muted">No sales match these filters.</p>
      ) : (
        <div className="table-wrap">
          <table className="dash-table">
            <thead>
              <tr>
                <th>Product</th>
                {(["units", "orders", "sales"] as SortKey[]).map((k) => (
                  <th key={k} className="num">
                    <button type="button" className={`th-sort ${sortKey === k ? "active" : ""}`} onClick={() => setSortKey(k)}>
                      {k === "sales" ? "Sales" : k === "units" ? "Units" : "Orders"}
                      {sortKey === k ? " ▼" : ""}
                    </button>
                  </th>
                ))}
                <th className="num">Avg price</th>
                <th className="num" title="What one unit cost you. Click to change.">Cost / unit</th>
                <th className="num" title="Amazon's fee estimate per unit at the price it sold for, VAT included">Fees / unit</th>
                <th className="num">
                  <button type="button" className={`th-sort ${sortKey === "profit" ? "active" : ""}`} onClick={() => setSortKey("profit")}>
                    Profit{sortKey === "profit" ? " ▼" : ""}
                  </button>
                </th>
                <th className="num">ROI</th>
              </tr>
            </thead>
            <tbody>
              {products.slice(0, 50).map((p) => (
                <tr key={p.asin}>
                  <td className="product-cell">
                    <button type="button" className="link-btn product-filter" onClick={() => { setAsin(asin === p.asin ? null : p.asin); setPicked(null); }}>
                      {p.title}
                    </button>
                    <div className="muted small">
                      {p.asin} · {p.fba ? `${p.fba} FBA` : ""}
                      {p.fba && p.fbm ? " · " : ""}
                      {p.fbm ? `${p.fbm} FBM` : ""} ·{" "}
                      <a href={`https://www.amazon.co.uk/dp/${p.asin}`} target="_blank" rel="noreferrer">
                        Amazon ↗
                      </a>
                    </div>
                  </td>
                  <td className="num">{p.units}</td>
                  <td className="num">{p.orders}</td>
                  <td className="num">{gbp(p.sales)}</td>
                  <td className="num">{p.units ? gbp(p.sales / p.units) : "—"}</td>
                  <td className="num">
                    <CostCell asin={p.asin} cost={data.costs?.[p.asin]} onSave={saveCost} />
                  </td>
                  <td className="num">{p.feeUnits ? gbp(p.fees / p.feeUnits) : "—"}</td>
                  <td className={`num ${p.costed && p.profit < 0 ? "tone-bad" : ""}`}>{p.costed ? gbp(p.profit) : "—"}</td>
                  <td className="num">{p.costed && p.spend ? pctOf(p.profit, p.spend) : "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {products.length > 50 && <p className="muted small">Top 50 of {products.length} shown; download the CSV for all.</p>}
        </div>
      )}

      <div className="costs-panel">
        <span className="muted small">
          {Object.keys(data.costs ?? {}).length} products have a cost.{" "}
          {kpi.noCost > 0 ? `${kpi.noCost} sold in this view don't. ` : ""}
          Costs are per unit, including shipping in and prep.
        </span>
        <button type="button" className="link-btn" onClick={() => setImportOpen(!importOpen)}>
          {importOpen ? "Close" : "Import costs"}
        </button>
        {costError && <p className="attention-error">{costError}</p>}
        {importNote && <p className="attention-fixed">{importNote}</p>}
        {importOpen && (
          <div className="costs-import">
            <p className="small muted">
              Paste the buy sheet's <strong>Stock &amp; Sales</strong> tab (select all, copy), or lines of{" "}
              <code>ASIN, cost</code>. Where a product was bought at different prices, the cost is averaged over units bought.
            </p>
            <textarea value={importText} onChange={(e) => setImportText(e.target.value)} rows={6} placeholder={"B0FPXG2R7J, 11.88\nB08MVWB4SC, 10.55"} />
            <button type="button" className="btn-secondary" onClick={runImport} disabled={!importText.trim()}>
              Import
            </button>
          </div>
        )}
      </div>

      <div className="sales-sub">
        <h3>Orders</h3>
        <span className="muted small">{orders.length} orders</span>
      </div>
      {orders.length > 0 && (
        <div className="table-wrap">
          <table className="dash-table">
            <thead>
              <tr>
                <th>Date</th>
                <th>Items</th>
                <th className="num">Total</th>
                <th>Status</th>
              </tr>
            </thead>
            <tbody>
              {orders.slice(0, ordersShown).map((o) => (
                <tr key={o.id}>
                  <td className="nowrap">
                    {o.when.toLocaleDateString("en-GB", { day: "numeric", month: "short" })}{" "}
                    <span className="muted small">{o.when.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit" })}</span>
                    <div className="small">
                      <a href={`https://sellercentral.amazon.co.uk/orders-v3/order/${o.id}`} target="_blank" rel="noreferrer">
                        {o.id}
                      </a>
                    </div>
                  </td>
                  <td className="product-cell">
                    {o.lines.map((l, n) => (
                      <div key={n}>
                        {l.qty > 1 ? `${l.qty} × ` : ""}
                        {l.title}
                      </div>
                    ))}
                  </td>
                  <td className="num">
                    {gbp(o.total)}
                    {o.shipping > 0 && <div className="muted small">+{gbp(o.shipping)} post</div>}
                    {o.profit !== null && o.status !== "Canceled" && (
                      <div className={`small ${o.profit < 0 ? "tone-bad" : "tone-good"}`}>{gbp(o.profit)} profit</div>
                    )}
                  </td>
                  <td>
                    <span className={`status-pill ${o.status === "Canceled" ? "is-bad" : OPEN_STATUSES.has(o.status) ? "is-open" : ""}`}>
                      {o.status === "Canceled" ? "Cancelled" : o.status}
                    </span>
                    <div className="muted small">{o.channel}</div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {orders.length > ordersShown && (
            <button type="button" className="link-btn" onClick={() => setOrdersShown(ordersShown + 50)}>
              Show more ({orders.length - ordersShown} left)
            </button>
          )}
        </div>
      )}
    </section>
  );
}

function CostCell({
  asin,
  cost,
  onSave,
}: {
  asin: string;
  cost: ProductCost | undefined;
  onSave: (asin: string, cost: number | null) => Promise<void>;
}) {
  const [editing, setEditing] = useState(false);
  const [value, setValue] = useState("");
  const [saving, setSaving] = useState(false);

  if (!editing) {
    return (
      <button
        type="button"
        className={`cost-btn ${cost ? "" : "is-missing"}`}
        title={cost ? `${cost.source === "import" ? "Imported" : "Set"}${cost.updated_by ? ` by ${cost.updated_by.split("@")[0]}` : ""}. Click to change.` : "Add this product's cost per unit"}
        onClick={() => {
          setValue(cost ? cost.cost.toFixed(2) : "");
          setEditing(true);
        }}
      >
        {cost ? gbp(cost.cost) : "Add cost"}
      </button>
    );
  }
  function save() {
    const t = value.replace(/[£,\s]/g, "");
    const n = t === "" ? null : parseFloat(t);
    if (n !== null && (!Number.isFinite(n) || n < 0)) return;
    setSaving(true);
    onSave(asin, n)
      .then(() => setEditing(false))
      .catch(() => undefined)
      .finally(() => setSaving(false));
  }
  return (
    <form
      className="cost-edit"
      onSubmit={(e) => {
        e.preventDefault();
        save();
      }}
    >
      <input
        autoFocus
        inputMode="decimal"
        value={value}
        disabled={saving}
        aria-label="Cost per unit in pounds"
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Escape") setEditing(false);
        }}
      />
      <button type="submit" className="link-btn" disabled={saving}>
        {saving ? "…" : "Save"}
      </button>
    </form>
  );
}
