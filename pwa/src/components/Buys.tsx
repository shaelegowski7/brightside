import { useEffect, useState, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { addBuy, getBuys, updateBuy } from "../api";
import { CrawlPanel } from "./CrawlPanel";
import type { ApiError, BuyCreate, DealItem, DealItemStatus } from "../types";

// The Buys tab (GET /buys.json, app/buy_list.py). Three sections:
//   Buys    -- confirmed, go and buy (plus a "bought" list underneath)
//   Scanner -- new finds from the deal scanner, each confirmed or binned
//   Bin     -- discarded; restorable, and the scanner won't re-add them
// Replaced the old "Green Deals" tab on 3 Dec 2026.

type Section = "buy" | "new" | "bin";

function money(pence: number | null): string {
  return pence === null ? "—" : `£${(pence / 100).toFixed(2)}`;
}

function pct(roi: number | null): string {
  return roi === null ? "—" : `${Math.round(roi * 100)}%`;
}

function day(ts: string | null): string {
  return ts ? new Date(ts).toLocaleDateString("en-GB", { day: "numeric", month: "short" }) : "";
}

function who(email: string | null): string {
  return email ? ` by ${email.split("@")[0]}` : "";
}

function flagLabel(flag: string): string {
  return flag.replace(/_/g, " ");
}

function apiMessage(err: unknown, fallback: string): string {
  return (err as ApiError).message ?? fallback;
}

export function Buys({ onAuthLost }: { onAuthLost: () => void }) {
  const [items, setItems] = useState<DealItem[] | null>(null);
  const [scannerOn, setScannerOn] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [section, setSection] = useState<Section>("buy");
  const [busyId, setBusyId] = useState<number | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  function handleError(err: unknown, fallback: string, set: (m: string) => void) {
    if ((err as ApiError).status === 401) {
      onAuthLost();
      return;
    }
    set(apiMessage(err, fallback));
  }

  function load() {
    setError(null);
    getBuys()
      .then((data) => {
        setItems(data.items);
        setScannerOn(data.scanner_on);
      })
      .catch((err: unknown) => handleError(err, "Couldn't load the buys list", setError));
  }

  useEffect(load, []);

  function replace(updated: DealItem) {
    setItems((prev) => {
      const rest = (prev ?? []).filter((i) => i.id !== updated.id);
      return [updated, ...rest];
    });
  }

  function move(item: DealItem, status: DealItemStatus) {
    setBusyId(item.id);
    setActionError(null);
    updateBuy(item.id, { status })
      .then(replace)
      .catch((err: unknown) => handleError(err, "Couldn't move that item", setActionError))
      .finally(() => setBusyId(null));
  }

  if (error) {
    return (
      <div className="card">
        <p role="alert">{error}</p>
        <button type="button" className="btn-secondary" onClick={load}>
          Retry
        </button>
      </div>
    );
  }
  if (!items) {
    return (
      <div className="card">
        <p className="muted">Loading buys…</p>
      </div>
    );
  }

  const by = (s: DealItemStatus) => items.filter((i) => i.status === s);
  const toBuy = by("buy");
  const fresh = by("new");
  const binned = by("bin");

  return (
    <div className="buys">
      <div className="seg" role="tablist">
        <SegButton label="Buys" count={toBuy.length} active={section === "buy"} onClick={() => setSection("buy")} />
        <SegButton label="Scanner" count={fresh.length} active={section === "new"} onClick={() => setSection("new")} />
        <SegButton label="Bin" count={binned.length} active={section === "bin"} onClick={() => setSection("bin")} />
      </div>

      {actionError && (
        <p role="alert" className="buys-error">
          {actionError}
        </p>
      )}

      {section === "buy" && (
        <BuysSection
          toBuy={toBuy}
          bought={by("bought")}
          busyId={busyId}
          onMove={move}
          onAdded={replace}
          onError={(err) => handleError(err, "Couldn't add that buy", setActionError)}
        />
      )}
      {section === "new" && (
        <ScannerSection items={fresh} scannerOn={scannerOn} busyId={busyId} onMove={move} onAuthLost={onAuthLost} onCrawlDone={load} />
      )}
      {section === "bin" && <BinSection items={binned} busyId={busyId} onMove={move} />}
    </div>
  );
}

function SegButton({ label, count, active, onClick }: { label: string; count: number; active: boolean; onClick: () => void }) {
  return (
    <button type="button" role="tab" aria-selected={active} className={active ? "active" : ""} onClick={onClick}>
      {label}
      <span className="seg-count">{count}</span>
    </button>
  );
}

function BuysSection({
  toBuy,
  bought,
  busyId,
  onMove,
  onAdded,
  onError,
}: {
  toBuy: DealItem[];
  bought: DealItem[];
  busyId: number | null;
  onMove: (item: DealItem, status: DealItemStatus) => void;
  onAdded: (item: DealItem) => void;
  onError: (err: unknown) => void;
}) {
  const [adding, setAdding] = useState(false);
  const [showBought, setShowBought] = useState(false);

  return (
    <div>
      <div className="buys-head">
        <p className="muted">Confirmed deals to buy, newest first.</p>
        {!adding && (
          <button type="button" className="btn-secondary" onClick={() => setAdding(true)}>
            + Add a buy
          </button>
        )}
      </div>

      {adding && (
        <AddBuyForm
          onCancel={() => setAdding(false)}
          onSaved={(item) => {
            onAdded(item);
            setAdding(false);
          }}
          onError={onError}
        />
      )}

      {toBuy.length === 0 ? (
        <div className="card">
          <div className="empty-state">
            <p>Nothing to buy yet.</p>
            <p className="muted">Confirm a find in Scanner, or add one you found yourself with “+ Add a buy”.</p>
          </div>
        </div>
      ) : (
        <div className="deal-list">
          {toBuy.map((item) => (
            <ItemCard key={item.id} item={item} when={`Confirmed ${day(item.status_changed_at)}${who(item.status_changed_by)}`}>
              <button type="button" className="btn-act btn-go" disabled={busyId === item.id} onClick={() => onMove(item, "bought")}>
                Bought ✓
              </button>
              <button type="button" className="btn-act" disabled={busyId === item.id} onClick={() => onMove(item, "bin")}>
                Bin
              </button>
            </ItemCard>
          ))}
        </div>
      )}

      {bought.length > 0 && (
        <div className="bought-block">
          <button type="button" className="link-btn" onClick={() => setShowBought(!showBought)}>
            {showBought ? "Hide" : "Show"} bought ({bought.length})
          </button>
          {showBought && (
            <div className="deal-list">
              {bought.map((item) => (
                <ItemCard key={item.id} item={item} when={`Bought ${day(item.status_changed_at)}${who(item.status_changed_by)}`}>
                  <button type="button" className="btn-act" disabled={busyId === item.id} onClick={() => onMove(item, "buy")}>
                    Back to Buys
                  </button>
                </ItemCard>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ScannerSection({
  items,
  scannerOn,
  busyId,
  onMove,
  onAuthLost,
  onCrawlDone,
}: {
  items: DealItem[];
  scannerOn: boolean | null;
  busyId: number | null;
  onMove: (item: DealItem, status: DealItemStatus) => void;
  onAuthLost: () => void;
  onCrawlDone: () => void;
}) {
  return (
    <div>
      <p className="muted buys-intro">
        New finds from the deal scanner. Confirm the ones worth buying and they move to Buys; bin the rest.
        {scannerOn === false && " The automatic scanner is paused at the moment, so only crawls run by hand below add finds."}
      </p>
      {items.length === 0 ? (
        <div className="card">
          <div className="empty-state">
            <p>No new finds.</p>
            <p className="muted">Anything the scanner passes will wait here for a decision.</p>
          </div>
        </div>
      ) : (
        <div className="deal-list">
          {items.map((item) => (
            <ItemCard key={item.id} item={item} when={`Found ${day(item.created_at)}`}>
              <button type="button" className="btn-act btn-go" disabled={busyId === item.id} onClick={() => onMove(item, "buy")}>
                Confirm → Buys
              </button>
              <button type="button" className="btn-act" disabled={busyId === item.id} onClick={() => onMove(item, "bin")}>
                Bin
              </button>
            </ItemCard>
          ))}
        </div>
      )}
      <div className="scanner-crawl">
        <CrawlPanel onAuthLost={onAuthLost} onFinished={onCrawlDone} />
      </div>
    </div>
  );
}

function BinSection({
  items,
  busyId,
  onMove,
}: {
  items: DealItem[];
  busyId: number | null;
  onMove: (item: DealItem, status: DealItemStatus) => void;
}) {
  return (
    <div>
      <p className="muted buys-intro">
        Binned items stay here so they can be brought back. The scanner won’t re-add something you binned unless its price
        drops.
      </p>
      {items.length === 0 ? (
        <div className="card">
          <div className="empty-state">
            <p>The bin is empty.</p>
          </div>
        </div>
      ) : (
        <div className="deal-list">
          {items.map((item) => (
            <ItemCard key={item.id} item={item} when={`Binned ${day(item.status_changed_at)}${who(item.status_changed_by)}`}>
              <button type="button" className="btn-act" disabled={busyId === item.id} onClick={() => onMove(item, "buy")}>
                Move to Buys
              </button>
              {item.source === "scanner" && (
                <button type="button" className="btn-act" disabled={busyId === item.id} onClick={() => onMove(item, "new")}>
                  Back to Scanner
                </button>
              )}
            </ItemCard>
          ))}
        </div>
      )}
    </div>
  );
}

function ItemCard({ item, when, children }: { item: DealItem; when: string; children: ReactNode }) {
  return (
    <div className={`deal-card item-${item.status}`}>
      <div className="deal-title">
        {item.amazon_url ? (
          <a href={item.amazon_url} target="_blank" rel="noreferrer">
            {item.title}
          </a>
        ) : (
          item.title
        )}
      </div>
      <div className="deal-stats">
        <span>
          Buy <span className="num">{money(item.buy_price_pence)}</span>
        </span>
        <span>
          Sell <span className="num">{money(item.sell_price_pence)}</span>
        </span>
        <span>
          Profit <span className="num">{money(item.net_profit_pence)}</span>
        </span>
        <span>
          ROI <span className="num">{pct(item.roi)}</span>
        </span>
        {item.est_monthly_sales !== null && (
          <span>
            <span className="num">{Math.round(item.est_monthly_sales)}</span>/mo
          </span>
        )}
      </div>
      <div className="item-links">
        <LinkPill href={item.amazon_url} label="Amazon" missing="Amazon: needs ASIN" />
        <LinkPill href={item.selleramp_url} label="SellerAmp" missing="SellerAmp: needs ASIN" />
        <LinkPill href={item.retailer_url} label={`Buy at ${item.retailer ?? "shop"}`} missing="No buy link" />
      </div>
      <div className="deal-meta">
        {item.qty !== null && <span>Qty {item.qty}</span>}
        <span>{when}</span>
        <span className="chip">{item.source === "scanner" ? "Scanner" : "Added by hand"}</span>
        {item.flags.map((f) => (
          <span key={f} className="chip">
            {flagLabel(f)}
          </span>
        ))}
      </div>
      {item.notes && <p className="item-notes">{item.notes}</p>}
      <div className="item-actions">{children}</div>
    </div>
  );
}

function LinkPill({ href, label, missing }: { href: string | null; label: string; missing: string }) {
  if (!href) {
    return (
      <span className="link-pill is-missing">{missing}</span>
    );
  }
  return (
    <a className="link-pill" href={href} target="_blank" rel="noreferrer">
      {label} ↗
    </a>
  );
}

function toPence(v: string): number | null {
  const n = parseFloat(v.replace(/[£,\s]/g, ""));
  return Number.isFinite(n) ? Math.round(n * 100) : null;
}

function AddBuyForm({
  onCancel,
  onSaved,
  onError,
}: {
  onCancel: () => void;
  onSaved: (item: DealItem) => void;
  onError: (err: unknown) => void;
}) {
  const [f, setF] = useState({ title: "", retailer: "", retailer_url: "", asin: "", buy: "", sell: "", profit: "", qty: "", notes: "" });
  const [saving, setSaving] = useState(false);
  const set = (k: keyof typeof f) => (e: ChangeEvent<HTMLInputElement>) => setF({ ...f, [k]: e.target.value });

  const buy = toPence(f.buy);
  const profit = toPence(f.profit);
  const roi = buy && profit !== null ? profit / buy : null;

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!f.title.trim()) return;
    const qty = parseInt(f.qty, 10);
    const body: BuyCreate = {
      title: f.title.trim(),
      retailer: f.retailer.trim() || null,
      retailer_url: f.retailer_url.trim() || null,
      asin: f.asin.trim() || null,
      buy_price: buy,
      sell_price: toPence(f.sell),
      net_profit: profit,
      qty: Number.isFinite(qty) && qty > 0 ? qty : null,
      notes: f.notes.trim() || null,
    };
    setSaving(true);
    addBuy(body)
      .then(onSaved)
      .catch(onError)
      .finally(() => setSaving(false));
  }

  return (
    <form className="card add-buy" onSubmit={submit}>
      <h2>Add a buy</h2>
      <div className="form-grid">
        <div className="span-2">
          <label htmlFor="ab-title">Product *</label>
          <input id="ab-title" type="text" value={f.title} onChange={set("title")} required placeholder="e.g. LEGO 71495" />
        </div>
        <div>
          <label htmlFor="ab-shop">Shop</label>
          <input id="ab-shop" type="text" value={f.retailer} onChange={set("retailer")} placeholder="eBay, Argos…" />
        </div>
        <div>
          <label htmlFor="ab-asin">ASIN</label>
          <input id="ab-asin" type="text" value={f.asin} onChange={set("asin")} placeholder="B0…" autoCapitalize="characters" />
        </div>
        <div className="span-2">
          <label htmlFor="ab-link">Link to buy</label>
          <input id="ab-link" type="text" inputMode="url" value={f.retailer_url} onChange={set("retailer_url")} placeholder="https://" />
        </div>
        <div>
          <label htmlFor="ab-buy">Buy price £ (each)</label>
          <input id="ab-buy" type="text" inputMode="decimal" value={f.buy} onChange={set("buy")} />
        </div>
        <div>
          <label htmlFor="ab-sell">Sell price £</label>
          <input id="ab-sell" type="text" inputMode="decimal" value={f.sell} onChange={set("sell")} />
        </div>
        <div>
          <label htmlFor="ab-profit">Profit £ (each, after fees)</label>
          <input id="ab-profit" type="text" inputMode="decimal" value={f.profit} onChange={set("profit")} />
        </div>
        <div>
          <label htmlFor="ab-qty">How many</label>
          <input id="ab-qty" type="number" min={1} value={f.qty} onChange={set("qty")} />
        </div>
        <div className="span-2">
          <label htmlFor="ab-notes">Notes</label>
          <input id="ab-notes" type="text" value={f.notes} onChange={set("notes")} placeholder="Seller, code, max price…" />
        </div>
      </div>
      {roi !== null && <p className="muted">ROI {pct(roi)}</p>}
      <div className="item-actions">
        <button type="submit" className="btn-act btn-go" disabled={saving || !f.title.trim()}>
          {saving ? "Saving…" : "Add to Buys"}
        </button>
        <button type="button" className="btn-act" onClick={onCancel}>
          Cancel
        </button>
      </div>
    </form>
  );
}
