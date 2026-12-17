"""Fee sourcing seam. FeeTableProvider is config-driven (referral % by
category, FBA fee by size tier) — the fallback whenever a real per-ASIN fee
component isn't available. SP-API's getMyFeesEstimate/gating were dropped as
a Phase 2 target (Pro-seller developer registration + ongoing cost, for a
seller account that doesn't have one); instead, get_fees() accepts two
optional per-ASIN Keepa values, each independently preferred over its
config-table guess when present (estimated=True only if either still had to
fall back): keepa_fulfilment_fee_pence (fbaFees.pickAndPackFee, computed from
the catalog's real weight/dims against Amazon's published rate card) and
keepa_referral_pct (referralFeePercentage — also sidesteps the config
table's category-name string matching, which already drifts: see
config.yaml's separate "Home & Kitchen"/"Kitchen & Home" entries). Both
confirmed live 2026-07-23 — see keepa_client.py. Gating remains unchecked;
buyers verify manually in Seller Central before purchasing."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace

from sqlalchemy.orm import Session

from app.decision.engine import FeeInput

_SIZE_TIER_ORDER = ("small_standard", "standard", "large_standard")


def _by_max_kg(table: dict, weight_kg: float) -> int | None:
    """Price from a {max kg: pence} table: the first band the weight fits, or None if it's heavier than all."""
    for max_kg, pence in sorted(table.items(), key=lambda kv: float(kv[0])):
        if weight_kg <= float(max_kg):
            return pence
    return None


@dataclass
class SizeDims:
    weight_kg: float
    longest_cm: float
    dims_sum_cm: float   # length + width + height


class FeeProvider(ABC):
    @abstractmethod
    def get_fees(
        self, category: str, sell_price_pence: int, dims: SizeDims | None,
        keepa_fulfilment_fee_pence: int | None = None,
        keepa_referral_pct: float | None = None,
        asin: str | None = None,
    ) -> FeeInput:
        ...

    @abstractmethod
    def classify_size_tier(self, dims: SizeDims | None) -> str:
        ...


class FeeTableProvider(FeeProvider):
    """Category referral % + FBA fee by size tier, from config.yaml's `fees`
    section. Always returns FeeInput(estimated=True)."""

    def __init__(self, fees_cfg: dict):
        self._default_referral_pct = fees_cfg["default_referral_pct"]
        self._category_referral_pct = fees_cfg["category_referral_pct"]
        self._fba_fee_by_tier = fees_cfg["fba_fee_by_size_tier_pence"]
        self._storage_fee_by_tier = fees_cfg["monthly_storage_fee_pence"]
        self._q4_storage_fee_by_tier = fees_cfg.get("monthly_storage_fee_pence_q4") or self._storage_fee_by_tier
        self._dg_storage_fee_by_tier = fees_cfg.get("monthly_storage_fee_pence_dg") or {}
        self._dg_q4_storage_fee_by_tier = fees_cfg.get("monthly_storage_fee_pence_dg_q4") or {}
        self._size_thresholds = fees_cfg["size_tier_thresholds_cm_kg"]
        self.fulfilment = fees_cfg.get("fulfilment", "fba")
        if self.fulfilment not in ("fba", "fbm"):
            raise ValueError(f"fees.fulfilment must be fba or fbm, not {self.fulfilment!r}")
        self._fbm = fees_cfg.get("fbm") or {}

    def fbm_postage_pence(self, dims: SizeDims | None) -> int:
        """Our postage + packaging for one order, by Royal Mail parcel size.
        Unknown dimensions count as a small parcel, like the FBA table's
        "standard" default: best case rather than a false reject."""
        f = self._fbm
        small = f["small_parcel_max"]
        if dims is None or (dims.weight_kg <= small["max_weight_kg"] and dims.longest_cm <= small["max_longest_cm"]
                            and dims.dims_sum_cm <= small["max_dims_sum_cm"]):
            return f["small_parcel_pence"]
        medium = f["medium_parcel_max"]
        if dims.longest_cm <= medium["max_longest_cm"] and dims.dims_sum_cm <= medium["max_dims_sum_cm"]:
            pence = _by_max_kg(f["medium_parcel_pence_by_max_kg"], dims.weight_kg)
            if pence is not None:
                return pence
        # Too big for Royal Mail: courier (Evri, Shae's choice since 12 Dec 2026).
        # Length plus girth is the longest side plus twice the other two.
        large = f.get("large_parcel_max")
        if large and dims.longest_cm <= large["max_longest_cm"] \
                and 2 * dims.dims_sum_cm - dims.longest_cm <= large["max_length_plus_girth_cm"]:
            pence = _by_max_kg(f.get("large_parcel_pence_by_max_kg") or {}, dims.weight_kg)
            if pence is not None:
                return pence
        return f["large_pence"]

    def classify_size_tier(self, dims: SizeDims | None) -> str:
        if dims is None:
            # Unknown dimensions: assume standard rather than risk a false
            # "oversize" hard-reject on a perfectly good deal.
            return "standard"
        for tier in _SIZE_TIER_ORDER:
            t = self._size_thresholds[tier]
            if (
                dims.weight_kg <= t["max_weight_kg"]
                and dims.longest_cm <= t["max_longest_cm"]
                and dims.dims_sum_cm <= t["max_dims_sum_cm"]
            ):
                return tier
        return "oversize"

    def get_fees(
        self, category: str, sell_price_pence: int, dims: SizeDims | None,
        keepa_fulfilment_fee_pence: int | None = None,
        keepa_referral_pct: float | None = None,
        asin: str | None = None,   # accepted, ignored -- this provider has no per-ASIN data source
    ) -> FeeInput:
        tier = self.classify_size_tier(dims)
        storage_key = "oversize" if tier == "oversize" else "standard"

        if keepa_referral_pct is not None:
            # Keepa reports this in percentage points (13.0 == 13%), not a
            # 0-1 fraction -- confirmed live 2026-07-23. Same "prefer the
            # real per-ASIN Keepa value over the config-table category-name
            # guess" pattern already used for the FBA fulfilment fee below;
            # also sidesteps the config table's fragile category-name
            # matching (e.g. "Home & Kitchen" vs "Kitchen & Home" drift).
            referral_pct = keepa_referral_pct / 100
            referral_estimated = False
        else:
            referral_pct = self._category_referral_pct.get(category, self._default_referral_pct)
            referral_estimated = True

        if self.fulfilment == "fbm":
            return FeeInput(
                referral_fee_pence=round(sell_price_pence * referral_pct),
                fba_fulfilment_fee_pence=0,
                monthly_storage_fee_pence=0,
                estimated=referral_estimated,
                q4_monthly_storage_fee_pence=0,
                dg_monthly_storage_fee_pence=0,
                dg_q4_monthly_storage_fee_pence=0,
                fbm_postage_pence=self.fbm_postage_pence(dims),
            )

        if keepa_fulfilment_fee_pence is not None:
            fulfilment_fee_pence = keepa_fulfilment_fee_pence
            fulfilment_estimated = False
        else:
            fulfilment_fee_pence = self._fba_fee_by_tier[tier]
            fulfilment_estimated = True

        return FeeInput(
            referral_fee_pence=round(sell_price_pence * referral_pct),
            fba_fulfilment_fee_pence=fulfilment_fee_pence,
            monthly_storage_fee_pence=self._storage_fee_by_tier[storage_key],
            estimated=referral_estimated or fulfilment_estimated,
            q4_monthly_storage_fee_pence=self._q4_storage_fee_by_tier[storage_key],
            dg_monthly_storage_fee_pence=self._dg_storage_fee_by_tier.get(storage_key),
            dg_q4_monthly_storage_fee_pence=self._dg_q4_storage_fee_by_tier.get(storage_key),
        )


class SpApiFeeProvider(FeeProvider):
    """Layers SP-API (Phase 2, dormant) on top of an unchanged fallback --
    itself already layered on Keepa-preferred values, see FeeTableProvider
    above. SP-API is tried first when an asin is given and spapi_client.
    is_configured(); falls through unchanged to today's fallback behavior
    otherwise, so nothing regresses while SP-API stays unconfigured (every
    real deployment today -- see app/spapi_client.py's module docstring).
    monthly_storage_fee_pence always comes from the fallback: SP-API's fee
    estimate doesn't include a storage-fee component, that's a separate
    SP-API surface not in scope here."""

    def __init__(self, db: Session, fallback: FeeProvider):
        self._db = db
        self._fallback = fallback

    def classify_size_tier(self, dims: SizeDims | None) -> str:
        return self._fallback.classify_size_tier(dims)

    def get_fees(
        self, category: str, sell_price_pence: int, dims: SizeDims | None,
        keepa_fulfilment_fee_pence: int | None = None,
        keepa_referral_pct: float | None = None,
        asin: str | None = None,
    ) -> FeeInput:
        from app import spapi_client   # deferred: avoids importing spapi_client at module load for every fee lookup

        fallback_fees = self._fallback.get_fees(category, sell_price_pence, dims, keepa_fulfilment_fee_pence, keepa_referral_pct, asin)
        if not asin:
            return fallback_fees

        result = spapi_client.get_fees_estimate(self._db, asin, sell_price_pence)
        if result is None:
            return fallback_fees
        if fallback_fees.fbm_postage_pence is not None:
            # FBM: only Amazon's referral fee applies; keep our postage.
            return replace(fallback_fees, referral_fee_pence=result.referral_fee_pence, estimated=False)

        return FeeInput(
            referral_fee_pence=result.referral_fee_pence,
            fba_fulfilment_fee_pence=result.fba_fulfilment_fee_pence,
            monthly_storage_fee_pence=fallback_fees.monthly_storage_fee_pence,
            estimated=False,
            q4_monthly_storage_fee_pence=fallback_fees.q4_monthly_storage_fee_pence,
            dg_monthly_storage_fee_pence=fallback_fees.dg_monthly_storage_fee_pence,
            dg_q4_monthly_storage_fee_pence=fallback_fees.dg_q4_monthly_storage_fee_pence,
        )


def build_fee_provider(db: Session, app_cfg: dict) -> FeeProvider:
    """Single place the "is SP-API on?" branch lives -- used by both the
    scheduler's poll jobs and /scan, so they can never drift out of sync."""
    from app import spapi_client

    fallback = FeeTableProvider(app_cfg["fees"])
    if spapi_client.is_configured():
        return SpApiFeeProvider(db, fallback)
    return fallback
