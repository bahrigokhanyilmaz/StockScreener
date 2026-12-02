"""
Maximum age of every market, fundamental and analyst input, and the gate that enforces it.

User rule: "I don't want any stale data. All data should be recent to inform investment
decisions." Every element below has an as-of date stored beside the value, a maximum age in
days, and a gate: a value older than its maximum (or with no as-of date) is set to None, so a
hard filter that needs it fails (Missing Data = FAIL) and the UI shows the date instead of the
number. Numbers and reasons: architecture.md "Data Freshness: Market and Fundamental Data".

Pure stdlib, no I/O. Vendored byte-identical into every Lambda that uses it
(tests/test_data_freshness.py checks the copies).
"""
from datetime import date, datetime

# Daily-refreshed inputs: 4 days = a Friday run still valid on Tuesday across a Monday holiday
# (no run on the holiday), with no missed run.
PRICE_MAX_AGE_DAYS = 4
FMP_MAX_AGE_DAYS = 4
INDUSTRY_PE_MAX_AGE_DAYS = 4
# EDGAR period end: 90 days of quarter + 90 days of the latest 10-K deadline (non-accelerated
# filers, 90 days after fiscal year end) = 180. A 10-Q is due 40-45 days after the quarter.
EDGAR_MAX_AGE_DAYS = 180
# FMP annual-growth fallback row: one fiscal year + 35 days to file.
GROWTH_PERIOD_MAX_AGE_DAYS = 400
GUIDANCE_MAX_AGE_DAYS = 30        # same as the guidance penalty decay
HHI_MAX_AGE_DAYS = 7              # industry HHI is recomputed daily: a long weekend plus one missed run
INDUSTRY_AVG_MAX_AGE_DAYS = 7


def parse_day(value):
    """date for 'YYYY-MM-DD', an ISO timestamp (Z or offset) or a date/datetime; None otherwise."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if len(text) < 10:
        return None
    try:
        if len(text) == 10:
            return date.fromisoformat(text)
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def age_days(as_of, today):
    """Whole days from as_of to today, or None when as_of is missing or not a date."""
    a, t = parse_day(as_of), parse_day(today)
    if a is None or t is None:
        return None
    return (t - a).days


def is_fresh(as_of, max_days, today):
    """True when as_of is a real date, not in the future, and at most max_days old."""
    age = age_days(as_of, today)
    return age is not None and 0 <= age <= max_days


def _estimates_as_of(item):
    if item.get("estimates_as_of"):
        return item["estimates_as_of"]
    snap = item.get("estimates")
    return snap.get("fetched_at") if isinstance(snap, dict) else None


def _guidance_as_of(item):
    sig = item.get("guidance_signal")
    return sig.get("event_date") if isinstance(sig, dict) else None


# element -> as-of resolver, max age, `data` (a present value means the as-of is required)
# and `fields` (set to None by the gate; derived metrics that cannot be recomputed are listed too).
# `hard` marks elements that feed a hard filter: a stale one fails the screen.
ELEMENTS = {
    "price": {
        "as_of": lambda i: i.get("price_as_of"), "max_days": PRICE_MAX_AGE_DAYS,
        "data": ("price",), "fields": (), "hard": False,
    },
    "edgar": {
        "as_of": lambda i: i.get("period_end"), "max_days": EDGAR_MAX_AGE_DAYS,
        "data": ("eps_ttm",),
        "fields": ("eps_ttm", "pe_ratio", "eps_growth_yoy", "revenue_growth_yoy", "operating_income_growth_yoy"),
        "hard": True,
    },
    "fmp_ratios": {
        "as_of": lambda i: i.get("fmp_ratios_as_of"), "max_days": FMP_MAX_AGE_DAYS,
        "data": ("fcf_per_share_fmp", "revenue_per_share_fmp", "fcf_ttm_fmp", "revenue_ttm_fmp"),
        # D/E, quick ratio, margin and ICR hold the FMP value when the call worked and the EDGAR
        # value otherwise; with a stale FMP date the source cannot be shown, so they are cleared too.
        "fields": ("fcf_per_share_fmp", "revenue_per_share_fmp", "fcf_ttm_fmp", "revenue_ttm_fmp",
                   "price_to_fcf", "price_to_sales",
                   "debt_to_equity", "quick_ratio", "operating_margin", "interest_coverage_ratio"),
        "hard": True,
    },
    "fmp_profile": {
        "as_of": lambda i: i.get("fmp_profile_as_of"), "max_days": FMP_MAX_AGE_DAYS,
        "data": ("shares_implied",), "fields": ("shares_implied", "market_cap"), "hard": False,
    },
    "estimates": {
        "as_of": _estimates_as_of, "max_days": FMP_MAX_AGE_DAYS,
        "data": ("eps_ntm", "est_lt_growth", "est_lt_revenue_growth", "forward_pe", "peg_ratio"),
        "fields": ("eps_ntm", "eps_ntm_basis", "est_lt_growth", "est_lt_revenue_growth", "estimate_thin",
                   "analyst_count", "forward_pe", "peg_ratio"),
        "hard": True,
    },
    "growth_fy": {
        "as_of": lambda i: i.get("growth_fy_period"), "max_days": GROWTH_PERIOD_MAX_AGE_DAYS,
        "data": ("eps_growth_fy", "revenue_growth_fy"), "fields": ("eps_growth_fy", "revenue_growth_fy"),
        "hard": False,
    },
    "grades": {
        "as_of": lambda i: i.get("grades_as_of"), "max_days": FMP_MAX_AGE_DAYS,
        "data": ("analyst_recommendation", "analyst_grades"),
        "fields": ("analyst_recommendation", "analyst_firm_count", "analyst_grades", "analyst_actions",
                   "grades_unmapped"),
        "hard": False,
    },
    "targets": {
        "as_of": lambda i: i.get("targets_as_of"), "max_days": FMP_MAX_AGE_DAYS,
        "data": ("analyst_target_price", "analyst_targets"),
        "fields": ("analyst_target_price", "analyst_target_count", "analyst_targets",
                   "analyst_target_changes", "target_price_upside"),
        "hard": False,
    },
    "industry_pe": {
        "as_of": lambda i: i.get("pe_industry_as_of"), "max_days": INDUSTRY_PE_MAX_AGE_DAYS,
        "data": ("pe_industry_median",), "fields": ("pe_industry_median",), "hard": True,
    },
    "guidance": {
        "as_of": _guidance_as_of, "max_days": GUIDANCE_MAX_AGE_DAYS,
        "data": ("guidance_signal",), "fields": (), "hard": False,
    },
    "hhi": {
        "as_of": lambda i: i.get("hhi_as_of"), "max_days": HHI_MAX_AGE_DAYS,
        "data": ("hhi_score",), "fields": (), "hard": False,
    },
}
# The gate nulls these. Price is decided where the bars are read; guidance and HHI have their own
# window logic (guidance_is_current, fresh_hhi_by_industry) and are only audited here.
GATED = ("edgar", "fmp_ratios", "fmp_profile", "estimates", "growth_fy", "grades", "targets", "industry_pe")


# Values Step 7 copies from the previous LATEST (LATEST is rewritten whole every run). A group is
# copied only when none of its `anchor` fields has a value today, only while the stored as-of is at
# most `max_days` old, and together with that stored as-of, so a value is never shown under a newer
# date than the one it was fetched on and a group never mixes two fetch days.
# `as_of` lists the stored date fields that travel with the values.
CARRY_GROUPS = {
    "edgar": {
        "max_days": EDGAR_MAX_AGE_DAYS, "as_of": ("period_end",), "anchor": ("eps_ttm",),
        "values": ("eps_ttm", "pe_ratio", "eps_growth_yoy", "revenue_growth_yoy",
                   "eps_growth_basis", "revenue_growth_basis"),
    },
    "fmp_ratios": {
        "max_days": FMP_MAX_AGE_DAYS, "as_of": ("fmp_ratios_as_of",),
        "anchor": ("fcf_per_share_fmp", "revenue_per_share_fmp"),
        "values": ("fcf_per_share_fmp", "revenue_per_share_fmp", "fcf_ttm_fmp", "revenue_ttm_fmp",
                   "price_to_fcf", "price_to_sales",
                   "pe_ratio_fmp", "debt_to_equity", "quick_ratio", "operating_margin",
                   "interest_coverage_ratio"),
    },
    "fmp_profile": {
        "max_days": FMP_MAX_AGE_DAYS, "as_of": ("fmp_profile_as_of",), "anchor": ("shares_implied",),
        "values": ("shares_implied", "market_cap"),
    },
    "estimates": {
        "max_days": FMP_MAX_AGE_DAYS, "as_of": ("estimates_as_of",),
        "anchor": ("eps_ntm", "est_lt_growth", "est_lt_revenue_growth", "forward_pe", "peg_ratio"),
        "values": ("eps_ntm", "eps_ntm_basis", "forward_pe", "est_lt_growth", "est_lt_revenue_growth",
                   "estimate_thin", "analyst_count", "peg_ratio", "estimates"),
    },
    "grades": {
        "max_days": FMP_MAX_AGE_DAYS, "as_of": ("grades_as_of",),
        "anchor": ("analyst_recommendation", "analyst_grades"),
        "values": ("analyst_recommendation", "analyst_firm_count", "analyst_grades", "analyst_actions",
                   "grades_unmapped"),
    },
    "targets": {
        "max_days": FMP_MAX_AGE_DAYS, "as_of": ("targets_as_of",),
        "anchor": ("analyst_target_price", "analyst_targets"),
        "values": ("analyst_target_price", "analyst_target_count", "analyst_targets",
                   "analyst_target_changes", "target_price_upside"),
    },
    "industry_pe": {
        "max_days": INDUSTRY_PE_MAX_AGE_DAYS, "as_of": ("pe_industry_as_of",),
        "anchor": ("pe_industry_median",), "values": ("pe_industry_median",),
    },
    "screen_price": {
        "max_days": PRICE_MAX_AGE_DAYS, "as_of": ("screen_price_as_of",), "anchor": ("screen_price",),
        "values": ("screen_price", "screen_price_source"),
    },
    "growth_fy": {
        "max_days": GROWTH_PERIOD_MAX_AGE_DAYS, "as_of": ("growth_fy_period",),
        "anchor": ("eps_growth_fy", "revenue_growth_fy"),
        "values": ("eps_growth_fy", "revenue_growth_fy", "growth_fy_period"),
    },
}
# Copied from the previous LATEST with no age limit, each with the reason.
CARRY_EXEMPT = {
    "company_description": "Descriptive text; no number or date feeds a filter, score or alert.",
    "logo": "Image URL; no number or date feeds a filter, score or alert.",
    "weburl": "Company website URL; no number or date feeds a filter, score or alert.",
    "sector": "Classification label, changes about once in years; feeds no filter or score.",
    "industry": "Classification label, changes about once in years; feeds no filter or score.",
    "pe_industry_q1": "Legacy name of pe_industry_median, renamed before carrying; the group rules apply.",
}
def _has_data(item, names):
    return any(item.get(n) is not None for n in names)


def stale_report(item, today, elements=None):
    """
    One entry per element that has data but no as-of date, or an as-of older than its maximum:
    {element, as_of, age_days, max_days, reason: 'too_old'|'missing_as_of'}.
    An element with no data is not reported (absent data is Missing Data, not stale data).
    """
    out = []
    for name in elements or ELEMENTS:
        spec = ELEMENTS[name]
        if not _has_data(item, spec["data"]):
            continue
        as_of = spec["as_of"](item)
        age = age_days(as_of, today)
        if age is None:
            out.append({"element": name, "as_of": None, "age_days": None,
                        "max_days": spec["max_days"], "reason": "missing_as_of"})
        elif not 0 <= age <= spec["max_days"]:
            out.append({"element": name, "as_of": str(as_of)[:10], "age_days": age,
                        "max_days": spec["max_days"], "reason": "too_old"})
    return out


def apply_stale_gate(item, today, elements=GATED):
    """
    Set the fields of every stale element to None (the as-of fields stay, so the UI can say how
    old the data was) and return the stale_report entries. Mutates `item`.
    """
    report = stale_report(item, today, elements)
    for entry in report:
        for field in ELEMENTS[entry["element"]]["fields"]:
            if field in item:
                item[field] = None
    return report


INDUSTRY_MEDIAN_FIELDS = ("debt_to_equity", "quick_ratio", "operating_margin", "revenue_growth_yoy", "sample_size")


def industry_avg_stale(item, today):
    """
    True when an INDUSTRY_AVG item's data is older than INDUSTRY_AVG_MAX_AGE_DAYS or undated. The date is
    `last_updated` (Step 2 medians). An item with no Step 2 medians holds only Step 3's P/E median (an
    industry with under 5 companies for the Step 2 metrics: 58 of 245 on 2026-12-02) and is dated by
    `pe_updated`; judging it by the missing `last_updated` labelled a current P/E median stale.
    """
    has_medians = item.get("last_updated") is not None or any(item.get(f) is not None for f in INDUSTRY_MEDIAN_FIELDS)
    as_of = item.get("last_updated") if has_medians else item.get("pe_updated")
    return not is_fresh(as_of, INDUSTRY_AVG_MAX_AGE_DAYS, today)
