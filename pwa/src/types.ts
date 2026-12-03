// Mirrors app/schemas.py's ScanResponse -- keep in sync by hand (no shared
// schema generation for a 3-user tool; see pwa/README for that call).
export interface ScanResponse {
  verdict: "PASS" | "PASS_WITH_FLAGS" | "REJECT";
  reasons: string[];
  flags: string[];
  asin: string | null;
  match_confidence: string | null;
  buy_price_pence: number;
  sell_price_pence: number | null;
  net_profit_pence: number | null;
  roi: number | null;
  posted_to_discord: boolean;
  keepa_url: string | null;
  amazon_url: string | null;
}

export interface ApiError {
  status: number;
  message: string;
}

// Mirrors app/crawl_runner.py's SourceRun/CrawlRun.to_dict().
export interface CrawlSourceStatus {
  key: string;
  label: string;
  status: "pending" | "running" | "done" | "error" | "skipped";
  new_deals: number | null;
  error: string | null;
}

export interface CrawlStatus {
  running: boolean;
  started_at: string | null;
  finished_at: string | null;
  sources: CrawlSourceStatus[];
}

// Mirrors app/buy_list.py's to_dict() (GET /buys.json, POST/PATCH /buys).
export type DealItemStatus = "new" | "buy" | "bought" | "bin";

export interface DealItem {
  id: number;
  status: DealItemStatus;
  source: "scanner" | "manual";
  asin: string | null;
  title: string;
  retailer: string | null;
  retailer_url: string | null;
  image_url: string | null;
  buy_price_pence: number | null;
  sell_price_pence: number | null;
  net_profit_pence: number | null;
  roi: number | null;
  est_monthly_sales: number | null;
  flags: string[];
  qty: number | null;
  notes: string | null;
  created_at: string | null;
  created_by: string | null;
  status_changed_at: string | null;
  status_changed_by: string | null;
  amazon_url: string | null;
  selleramp_url: string | null;
}

export interface BuysResponse {
  items: DealItem[];
  scanner_on: boolean;
}

// Mirrors app/schemas.py's BuyCreate. Money in pence.
export interface BuyCreate {
  title: string;
  asin?: string | null;
  retailer?: string | null;
  retailer_url?: string | null;
  buy_price?: number | null;
  sell_price?: number | null;
  net_profit?: number | null;
  qty?: number | null;
  notes?: string | null;
}

// Mirrors app/business_dashboard.py's combine() output (GET /dashboard.json).
// Each section is absent when its source isn't connected or failed; the
// `sources` map says which and why.
export interface DashSource {
  ok: boolean;
  error?: string;
  rows?: number;
  partial?: boolean;
  share_with?: string | null;
}

export interface DashBuy {
  ref: string;
  date: string;
  supplier: string;
  brand: string;
  product: string;
  asin: string;
  sku: string;
  status: string;
  units_bought: number;
  units_sold: number;
  units_left: number;
  cost_per_unit: number | null;
  total_cost: number | null;
  stock_value: number | null;
  profit: number | null;
  notes: string;
}

export interface DashStockRow {
  asin: string;
  title: string;
  brand: string;
  skus: string[];
  sheet_left: number;
  sheet_at_amazon: number;
  sheet_on_way: number;
  sheet_at_home: number;
  sheet_value: number;
  cost_per_unit: number | null;
  fulfillable: number;
  inbound: number;
  reserved: number;
  unfulfillable: number;
  amazon_total: number;
  price: number | null;
  channel: string;
  listing_status: string[];
  issues: number;
  fbm_quantity?: number | null;
  flag: string | null;
  todo: string | null;
}

// Mirrors app/seller_central.py's _offer_row(): lowest New prices from
// other sellers (ours left out), landed = item + delivery.
export interface DashPrice {
  asin: string;
  lowest_fba: number | null;
  lowest_fbm: number | null;
  fba_offers: number;
  fbm_offers: number;
  buy_box: number | null;
  buy_box_ours: boolean;
}

// GET /dashboard/prices.json
export interface DashPrices {
  prices: Record<string, DashPrice>;
  checked_at: string | null;
  updating: boolean;
  partial: boolean;
  error: string | null;
}

export interface DashListingProblem {
  sku: string;
  asin: string;
  title: string;
  price: number | null;
  channel: string;
  status: string[];
  buyable: boolean;
  last_updated: string | null;   // when the listing was last changed on Amazon
  checked_at: string;            // when we last asked Amazon about it
  issues: { severity: string; message: string }[];
}

// Mirrors app/attention.py's to_dict(): an item removed from Needs attention.
export type DashAttentionKind = "listing_error" | "stock_mismatch" | "to_list";

export interface DashDismissal {
  id: number;
  kind: DashAttentionKind;
  key: string;          // SKU for a listing error, ASIN otherwise
  signature: string;    // the problem's text when removed
  title: string | null;
  dismissed_by: string | null;
  dismissed_at: string | null;
}

export interface DashRecheck {
  sku: string;
  title: string;
  fixed: boolean;
  errors: string[];
  buyable: boolean;
  checked_at: string;
}

export interface DashboardData {
  generated_at: string;
  listings_checked_at?: string;
  recheck?: DashRecheck;
  dismissed?: DashDismissal[];
  sources: Record<string, DashSource>;
  sheet?: {
    kpis: {
      units_in_stock: number;
      stock_value: number;
      open_buys: number;
      units_sold: number;
      gross_sales: number;
      amazon_fees: number;
      net_received: number;
      cost_of_sold: number;
      profit: number;
      expenses: number;
      net_profit: number;
      roi: number | null;
      margin: number | null;
    };
    by_status: { status: string; buys: number; units_left: number; value: number }[];
    suppliers: { supplier: string; buys: number; spent: number; profit: number; units_sold: number }[];
    buy_list: DashBuy[];
    monthly: Record<string, string | number>[];
    expense_count: number;
  };
  amazon?: {
    fulfillable: number;
    inbound: number;
    reserved: number;
    unfulfillable: number;
    skus_in_stock: number;
    listings: number;
    listings_buyable: number;
    listing_problems: DashListingProblem[];
  };
  orders?: {
    days: number;
    orders: number;
    items: number;
    revenue: number;
    fba: number;
    fbm: number;
    to_ship: number;   // FBM orders still to post (Unshipped / PartiallyShipped)
    cancelled: number;
    per_day: { date: string; orders: number; items: number; revenue: number }[];
  };
  stock?: DashStockRow[];
}

// Mirrors app/sales.py's list_sales() (GET /sales.json): every Amazon order
// line since the first sale. Money in pounds; `price` is the whole line.
export interface SaleLine {
  order_id: string;
  date: string;
  status: string | null;
  item_status: string | null;
  channel: "FBA" | "FBM" | null;
  sku: string | null;
  asin: string;
  qty: number;
  price: number | null;
  shipping: number | null;
  promo: number | null;
  business: boolean;
  fee: number | null;   // estimated Amazon fees per unit, VAT included where we can't reclaim it
}

export interface ProductCost {
  cost: number;   // pounds per unit
  source: string | null;
  updated_by: string | null;
  updated_at: string | null;
}

export interface SalesData {
  items: SaleLine[];
  products: Record<string, string>;
  costs: Record<string, ProductCost>;
  syncing: boolean;
  synced_at: string | null;
  error: string | null;
}
