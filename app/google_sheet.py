"""Read-only access to the Brightside Google Sheet (Stock & Sales, Monthly,
Expenses tabs) for the business dashboard (app/business_dashboard.py).

Auth is a Google service account: GOOGLE_SERVICE_ACCOUNT_JSON holds the
account's key file (the whole JSON, as one env var), and the sheet is shared
with that account's client_email as a Viewer. The token is a self-signed
RS256 JWT exchanged at Google's token endpoint -- PyJWT and cryptography are
already installed for Supabase, so this needs no Google client library. The
scope is spreadsheets.readonly: the dashboard can never write to the sheet.

Everything below `fetch_tabs` is pure parsing, so tests can feed it the
same rows the Sheets API returns (lists of cell values, ragged rows, numbers
as numbers because of UNFORMATTED_VALUE) without any network."""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field

import jwt
import requests

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
_API = "https://sheets.googleapis.com/v4/spreadsheets"
_TIMEOUT = 20

# Tab names as they are in the sheet. The ranges are generous on purpose:
# the API trims trailing empty rows and columns.
TABS = {
    "stock": "'Stock & Sales'!A1:AF2000",
    "monthly": "'Monthly'!A1:L60",
    "expenses": "'Expenses'!A1:J1000",
}

_token_cache: dict = {}


class SheetError(Exception):
    """Anything that stops the sheet being read: not configured, bad key,
    not shared with the service account, API error."""


def is_configured() -> bool:
    return bool(os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON"))


def _service_account() -> dict:
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "")
    if not raw:
        raise SheetError("GOOGLE_SERVICE_ACCOUNT_JSON is not set")
    try:
        info = json.loads(raw)
        info["client_email"], info["private_key"]  # noqa: B018 -- presence check
    except (ValueError, KeyError, TypeError) as e:
        raise SheetError(f"GOOGLE_SERVICE_ACCOUNT_JSON is not a service-account key file ({type(e).__name__})")
    return info


def service_account_email() -> str | None:
    try:
        return _service_account()["client_email"]
    except SheetError:
        return None


def _access_token() -> str:
    cached = _token_cache.get("token")
    if cached and _token_cache.get("expires", 0) > time.time() + 60:
        return cached
    info = _service_account()
    now = int(time.time())
    assertion = jwt.encode(
        {"iss": info["client_email"], "scope": _SCOPE, "aud": _TOKEN_URL, "iat": now, "exp": now + 3600},
        info["private_key"], algorithm="RS256",
    )
    try:
        resp = requests.post(_TOKEN_URL, data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion,
        }, timeout=_TIMEOUT)
    except requests.RequestException as e:
        raise SheetError(f"Google token request failed: {type(e).__name__}")
    if resp.status_code != 200:
        raise SheetError(f"Google refused the service-account key (HTTP {resp.status_code})")
    data = resp.json()
    _token_cache.update(token=data["access_token"], expires=now + int(data.get("expires_in", 3600)))
    return data["access_token"]


def fetch_tabs(sheet_id: str) -> dict[str, list[list]]:
    """{"stock": rows, "monthly": rows, "expenses": rows} in one batchGet.
    Numbers come back as numbers, dates as the sheet shows them."""
    token = _access_token()
    params = [("ranges", r) for r in TABS.values()] + [
        ("valueRenderOption", "UNFORMATTED_VALUE"), ("dateTimeRenderOption", "FORMATTED_STRING"),
    ]
    try:
        resp = requests.get(f"{_API}/{sheet_id}/values:batchGet", params=params,
                            headers={"Authorization": f"Bearer {token}"}, timeout=_TIMEOUT)
    except requests.RequestException as e:
        raise SheetError(f"Sheets API request failed: {type(e).__name__}")
    if resp.status_code == 403:
        raise SheetError(f"The sheet isn't shared with {service_account_email()} (HTTP 403)")
    if resp.status_code == 404:
        raise SheetError("Sheet not found (check dashboard.sheet_id in config.yaml)")
    if resp.status_code != 200:
        raise SheetError(f"Sheets API error (HTTP {resp.status_code})")
    ranges = resp.json().get("valueRanges", [])
    return {key: (ranges[i].get("values", []) if i < len(ranges) else []) for i, key in enumerate(TABS)}


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def num(v) -> float | None:
    """A cell as a number: numbers pass through; strings like "£1,234.50",
    "37.5%" or "-£4.20" are parsed; blanks and text give None."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace("£", "")
    if not s:
        return None
    pct = s.endswith("%")
    s = s.rstrip("%")
    try:
        n = float(s)
    except ValueError:
        return None
    return n / 100 if pct else n


def _text(v) -> str:
    return "" if v is None else str(v).strip()


def _find_header(rows: list[list], must: tuple[str, ...]) -> int | None:
    for i, row in enumerate(rows[:15]):
        cells = {_text(c).lower() for c in row}
        if all(m.lower() in cells for m in must):
            return i
    return None


def _norm_key(h: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", h.lower()).strip("_")


@dataclass
class Buy:
    """One Stock & Sales row (one purchase of one product)."""
    ref: str
    date: str
    supplier: str
    brand: str
    product: str
    asin: str
    sku: str
    status: str
    units_bought: float = 0
    units_sold: float = 0
    units_left: float = 0
    cost_per_unit: float | None = None
    total_cost: float | None = None
    stock_value: float | None = None
    gross_sales: float | None = None
    amazon_fees: float | None = None
    net_received: float | None = None
    cost_of_sold: float | None = None
    profit: float | None = None
    roi: float | None = None
    notes: str = ""
    extra: dict = field(default_factory=dict)


_BUY_NUMBERS = {
    "units_bought": "units_bought", "units_sold": "units_sold", "units_left": "units_left",
    "cost_per_unit": "cost_per_unit", "total_cost": "total_cost", "stock_value": "stock_value",
    "gross_sales": "gross_sales", "amazon_fees": "amazon_fees", "net_received": "net_received",
    "cost_of_units_sold": "cost_of_sold", "profit": "profit", "roi": "roi",
}


def parse_stock(rows: list[list]) -> list[Buy]:
    """Stock & Sales rows -> Buys. Columns are found by header name, so
    reordering or adding columns in the sheet doesn't break this. Rows with
    no Product are skipped (the sheet carries hundreds of empty formula
    rows below the real ones)."""
    h = _find_header(rows, ("Ref", "Product", "ASIN"))
    if h is None:
        raise SheetError("Stock & Sales: header row (Ref / Product / ASIN) not found")
    cols = {_norm_key(_text(c)): i for i, c in enumerate(rows[h]) if _text(c)}

    def cell(row, key):
        i = cols.get(key)
        return row[i] if i is not None and i < len(row) else None

    out = []
    for row in rows[h + 1:]:
        product = _text(cell(row, "product"))
        if not product:
            continue
        b = Buy(
            ref=_text(cell(row, "ref")), date=_text(cell(row, "date_bought")),
            supplier=_text(cell(row, "supplier")), brand=_text(cell(row, "brand")), product=product,
            asin=_text(cell(row, "asin")).upper(), sku=_text(cell(row, "sku")),
            status=_text(cell(row, "status")), notes=_text(cell(row, "notes")),
        )
        for col, attr in _BUY_NUMBERS.items():
            v = num(cell(row, col))
            if v is not None:
                setattr(b, attr, v)
        # Units left is a formula in the sheet; if it's blank, derive it.
        if num(cell(row, "units_left")) is None and b.units_bought:
            b.units_left = max(b.units_bought - b.units_sold, 0)
        out.append(b)
    return out


def parse_table(rows: list[list], first_col: str) -> list[dict]:
    """A simple tab (Monthly, Expenses): find the header row whose first
    cell is `first_col`, return the rows under it as dicts keyed by the
    normalised header, numbers parsed. Stops at the first fully blank row."""
    h = next((i for i, r in enumerate(rows[:15]) if r and _text(r[0]).lower() == first_col.lower()), None)
    if h is None:
        return []
    keys = [_norm_key(_text(c)) for c in rows[h]]
    out = []
    for row in rows[h + 1:]:
        if not any(_text(c) for c in row):
            break
        rec = {}
        for i, k in enumerate(keys):
            if not k:
                continue
            v = row[i] if i < len(row) else None
            n = num(v)
            rec[k] = n if (n is not None and k not in ("month", "date", "description", "notes")) else _text(v)
        out.append(rec)
    return out
