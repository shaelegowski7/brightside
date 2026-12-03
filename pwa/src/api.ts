import { supabase } from "./supabaseClient";
import type {
  ApiError, BuyCreate, BuysResponse, CrawlStatus, DashAttentionKind, DashboardData, DashDismissal, DashPrices, DealItem, ProductCost, SalesData,
  DealItemStatus, ScanResponse,
} from "./types";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL as string;

// The one place every authenticated request gets its bearer token from --
// a live Supabase session, not a stored secret (see supabaseClient.ts).
// getSession() is usually just a localStorage read (supabase-js persists
// sessions itself) but its signature is async regardless, since it may
// need a network round-trip to silently refresh an expired token.
async function authHeader(): Promise<Record<string, string>> {
  const { data } = await supabase.auth.getSession();
  if (!data.session) throw { status: 401, message: "Not signed in" } satisfies ApiError;
  return { Authorization: `Bearer ${data.session.access_token}` };
}

// 401 means the credential itself is bad/expired -- sign out so the
// AuthGate listener (see App.tsx) naturally drops back to the login
// screen. 403 means a real, currently-valid account that Brightside just
// doesn't recognise -- signing out would only re-prompt a login that
// succeeds again and hits the same wall, so leave the session alone and
// let the caller show a distinct "not authorized" message instead.
async function handleAuthFailure(status: number): Promise<ApiError> {
  if (status === 401) {
    await supabase.auth.signOut();
    return { status: 401, message: "Session expired -- please sign in again" };
  }
  return { status: 403, message: "This account isn't authorized for Brightside" };
}

export async function postScan(ean: string, buyPricePence: number): Promise<ScanResponse> {
  const headers = { "Content-Type": "application/json", ...(await authHeader()) };

  let resp: Response;
  try {
    resp = await fetch(`${API_BASE_URL}/scan`, {
      method: "POST",
      headers,
      body: JSON.stringify({ ean, buy_price: buyPricePence }),
    });
  } catch {
    throw { status: 0, message: "Network error -- check your connection" } satisfies ApiError;
  }

  if (resp.status === 401 || resp.status === 403) throw await handleAuthFailure(resp.status);
  if (!resp.ok) {
    throw { status: resp.status, message: `Server error (${resp.status})` } satisfies ApiError;
  }
  return (await resp.json()) as ScanResponse;
}

// JSON calls for the Buys tab (app/buy_list.py) and the dashboard's listing
// recheck. 422/502s carry a plain-English `detail` (e.g. "A product name is
// needed"), shown as-is.
async function _jsonFetch<T>(path: string, init?: RequestInit): Promise<T> {
  let resp: Response;
  try {
    resp = await fetch(`${API_BASE_URL}${path}`, {
      ...init,
      headers: { "Content-Type": "application/json", ...(await authHeader()) },
    });
  } catch {
    throw { status: 0, message: "Network error -- check your connection" } satisfies ApiError;
  }

  if (resp.status === 401 || resp.status === 403) throw await handleAuthFailure(resp.status);
  if (!resp.ok) {
    const body = (await resp.json().catch(() => null)) as { detail?: unknown } | null;
    const detail = typeof body?.detail === "string" ? body.detail : null;
    throw { status: resp.status, message: detail ?? `Server error (${resp.status})` } satisfies ApiError;
  }
  return (await resp.json()) as T;
}

// Lowest FBA / FBM prices for the stock table. The server fetches them in
// the background (about 90 seconds); `updating` says one is running.
export function getPrices(refresh = false): Promise<DashPrices> {
  return _jsonFetch<DashPrices>(`/dashboard/prices.json${refresh ? "?refresh=true" : ""}`);
}

// Every order line for the sales explorer; the server syncs from Amazon in
// the background and `syncing` says one is running.
export function getSales(refresh = false): Promise<SalesData> {
  return _jsonFetch<SalesData>(`/sales.json${refresh ? "?refresh=true" : ""}`);
}

// Cost per unit for profit (app/sales.py). null removes a cost.
export function setCost(asin: string, cost: number | null): Promise<{ costs: Record<string, ProductCost> }> {
  return _jsonFetch("/sales/costs", { method: "POST", body: JSON.stringify({ asin, cost }) });
}

// Pasted text: the buy sheet's Stock & Sales tab as CSV, or "ASIN, cost" lines.
export function importCosts(text: string): Promise<{ imported: number; skipped: number; costs: Record<string, ProductCost> }> {
  return _jsonFetch("/sales/costs/import", { method: "POST", body: JSON.stringify({ text }) });
}

// Asks Amazon about one listing now; the reply is the whole updated
// dashboard plus `recheck` saying whether its errors have cleared.
export function recheckListing(sku: string): Promise<DashboardData> {
  return _jsonFetch<DashboardData>("/dashboard/recheck-listing", { method: "POST", body: JSON.stringify({ sku }) });
}

// Removes an item from Needs attention for everyone (app/attention.py), or
// puts one back. Both reply with the full current list of removals.
export function dismissAttention(body: {
  kind: DashAttentionKind; key: string; signature: string; title: string | null;
}): Promise<{ dismissed: DashDismissal[] }> {
  return _jsonFetch("/dashboard/dismiss", { method: "POST", body: JSON.stringify(body) });
}

export function restoreAttention(id: number): Promise<{ dismissed: DashDismissal[] }> {
  return _jsonFetch("/dashboard/restore", { method: "POST", body: JSON.stringify({ id }) });
}

export function getBuys(): Promise<BuysResponse> {
  return _jsonFetch<BuysResponse>("/buys.json");
}

export function addBuy(body: BuyCreate): Promise<DealItem> {
  return _jsonFetch<DealItem>("/buys", { method: "POST", body: JSON.stringify(body) });
}

export function updateBuy(
  id: number, patch: { status?: DealItemStatus; notes?: string; qty?: number },
): Promise<DealItem> {
  return _jsonFetch<DealItem>(`/buys/${id}`, { method: "PATCH", body: JSON.stringify(patch) });
}

// The Dashboard tab: Google Sheet + Seller Central, cached server-side for
// 10 minutes. refresh=true asks for a re-read (the server still limits that
// to once a minute because of Amazon's Orders API rate).
export async function getDashboard(refresh: boolean | "listings" = false): Promise<DashboardData> {
  // "listings" re-reads only listings + FBA stock (Needs attention's
  // "Recheck with Amazon"), which the server allows every 15 seconds.
  const query = refresh === "listings" ? "?refresh=listings" : refresh ? "?refresh=true" : "";
  let resp: Response;
  try {
    resp = await fetch(`${API_BASE_URL}/dashboard.json${query}`, {
      headers: await authHeader(),
    });
  } catch {
    throw { status: 0, message: "Network error -- check your connection" } satisfies ApiError;
  }

  if (resp.status === 401 || resp.status === 403) throw await handleAuthFailure(resp.status);
  if (!resp.ok) {
    throw { status: resp.status, message: `Server error (${resp.status})` } satisfies ApiError;
  }
  return (await resp.json()) as DashboardData;
}

async function _crawlFetch(path: string, init?: RequestInit): Promise<CrawlStatus & { started?: boolean }> {
  let resp: Response;
  try {
    resp = await fetch(`${API_BASE_URL}${path}`, { ...init, headers: { ...init?.headers, ...(await authHeader()) } });
  } catch {
    throw { status: 0, message: "Network error -- check your connection" } satisfies ApiError;
  }
  if (resp.status === 401 || resp.status === 403) throw await handleAuthFailure(resp.status);
  if (!resp.ok) {
    throw { status: resp.status, message: `Server error (${resp.status})` } satisfies ApiError;
  }
  return await resp.json();
}

// sources omitted/undefined runs every enabled source (unchanged default
// behaviour); an explicit list restricts the run to just those keys (see
// app/crawl_runner.py's start_crawl).
export function triggerCrawl(sources?: string[]): Promise<CrawlStatus & { started: boolean }> {
  return _crawlFetch("/crawl", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sources: sources ?? null }),
  }) as Promise<CrawlStatus & { started: boolean }>;
}

// Live crawl status over a WebSocket instead of polling /crawl/status on a
// timer. Browsers can't set custom headers on the native WebSocket
// handshake, so the bearer token can't ride as an Authorization header
// like every other request here -- it's sent as the first text frame
// after connecting instead of a ?token= query param, which would land in
// server/proxy logs and browser history (see app/main.py's crawl_ws
// docstring). Auto-reconnects on an unexpected close (e.g. a server
// redeploy) but not on a 4001 (bad/missing/unauthorized token), which the
// caller must re-authenticate for. Returns a cleanup function to close the
// socket and stop reconnecting.
export function connectCrawlWebSocket(
  onStatus: (status: CrawlStatus) => void,
  onError: (err: ApiError) => void,
): () => void {
  let closedByCaller = false;
  let socket: WebSocket | null = null;
  let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

  async function connect() {
    // Fetched fresh on every connect() call, including reconnects -- not
    // once at the top -- since access tokens expire (~1h) and this socket
    // can live for hours (see CrawlPanel.tsx: connected for as long as the
    // Buys tab's Scanner section is mounted). Reusing a token captured at the first
    // connect would start failing auth on any reconnect after it expires.
    const { data } = await supabase.auth.getSession();
    if (!data.session) {
      onError({ status: 401, message: "Not signed in" });
      return;
    }
    if (closedByCaller) return;

    const wsBase = API_BASE_URL.replace(/^http/, "ws");
    socket = new WebSocket(`${wsBase}/crawl/ws`);
    const token = data.session.access_token;

    socket.onopen = () => {
      socket?.send(token);
    };
    socket.onmessage = (event) => {
      try {
        onStatus(JSON.parse(event.data as string) as CrawlStatus);
      } catch {
        // malformed frame -- drop it, the next one will self-correct
      }
    };
    socket.onclose = (event) => {
      if (closedByCaller) return;
      if (event.code === 4001) {
        supabase.auth.signOut();
        onError({ status: 401, message: "Session expired -- please sign in again" });
        return;
      }
      reconnectTimer = setTimeout(connect, 2000);
    };
  }

  connect();

  return () => {
    closedByCaller = true;
    if (reconnectTimer) clearTimeout(reconnectTimer);
    socket?.close();
  };
}
