"""
SEC EDGAR Data Provider
========================
Free, unlimited, official US government financial data.

Single responsibility: fundamentals for every listed company, built from each company's own
filings (companyfacts API, one request per company).

Does NOT handle price data: that is the enrichment Lambda's job.

EDGAR API docs: https://www.sec.gov/edgar/sec-api-documentation
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from typing import Optional

import requests as http_requests

from providers.base import DataProvider, StockFundamentals, ProviderError
from freshness import EDGAR_MAX_AGE_DAYS, age_days


def _today() -> date:
    """Today's date; a function so tests can freeze it."""
    return date.today()


def _days_between(earlier: str, later: str):
    try:
        return (date.fromisoformat(later) - date.fromisoformat(earlier)).days
    except (TypeError, ValueError):
        return None


# Tags whose latest 10-Q/10-K period end defines "the company's latest reported quarter" in companyfacts.
FACTS_PERIOD_TAGS = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "Revenues",
                     "RevenueFromContractWithCustomerExcludingAssessedTax", "InterestIncomeExpenseNet",
                     "OperatingIncomeLoss", "NetCashProvidedByUsedInOperatingActivities")
# Annual reports: 10-K (domestic), 10-KT (transition), 20-F / 40-F (foreign private issuers), and the
# audited annual statements in a registration statement (S-1 / F-1 and amendments): a company that
# listed this year has its only annual figures there (RNA, 2026-12-01).
ANNUAL_FORMS = ("10-K", "10-KT", "20-F", "40-F", "S-1", "S-1/A", "F-1", "F-1/A")
PERIODIC_FORMS = ("10-Q",) + ANNUAL_FORMS
# Tag lists, in priority order. A company's value comes from ONE tag (the first that gives a value
# for the period), never from quarters of different tags added together.
# JLL tags quarterly net income only as NetIncomeLossAvailableToCommonStockholdersBasic (recorded
# 2026-12-01); its NetIncomeLoss exists only in the 10-K.
NET_INCOME_TAGS = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic")
# Revenue sources. A source is one tag or a sum of tags for the same period. Revenue is the LARGEST
# of the total-revenue candidates for the period (a part of revenue is never larger than the whole),
# and the prior-year TTM uses the same source. Which tag holds the total varies by company:
# - AMT (REIT): Revenues $11,010M; contract revenue (ASC 606, excludes lease income) $850M.
# - VRRM: contract revenue $1,004M; its Revenues line is a $114M subset.
# - Banks file no total line: net interest income + noninterest income (BKU $1,023M + $104M; its
#   contract-revenue tag is $25M of fees).
# - REITs file rent as lease income, which contract revenue excludes: total = lease income + contract
#   revenue (CPT: $1,554M + $15M; it files no Revenues line).
# - A bank that files no total noninterest income: net interest income alone is the closest total
#   (FVCB: $71.9M vs $2.2M of fee revenue under the contract-revenue tag). Only for a lender, whose
#   net interest income is a large share of its gross interest income (FVCB 59%; NII_ALONE_MIN_SHARE);
#   a fund's minor net interest line is not its revenue (TRIN 1%).
# - Business development companies (lending funds) file total investment income: TRIN nine months
#   $275.7M vs net interest income $3.1M.
# (All recorded 2026-12-01.)
REVENUE_SOURCES = (
    ("Revenues",),
    ("RevenuesNetOfInterestExpense",),
    ("InterestIncomeExpenseNet", "NoninterestIncome"),
    ("OperatingLeaseLeaseIncome", "RevenueFromContractWithCustomerExcludingAssessedTax"),
    ("LeaseIncome", "RevenueFromContractWithCustomerExcludingAssessedTax"),
    ("OperatingLeaseLeaseIncome",),
    ("LeaseIncome",),
    ("RevenueFromContractWithCustomerExcludingAssessedTax",),
    ("RevenueFromContractWithCustomerIncludingAssessedTax",),
    ("InterestIncomeExpenseNet",),
    ("GrossInvestmentIncomeOperating",),
)
# Contract revenue INCLUDING excise taxes repeats Revenues / contract revenue excluding taxes with the
# taxes added, so it is ignored when either has a value; otherwise it competes like any total (CPRT,
# WYNN and LOCO file no other total line: CPRT $4,666M vs its $17.1M lease income, recorded 2026-12-01).
REVENUE_DUPLICATES = {8: frozenset({0, 7})}
NII_ALONE = 9
NII_ALONE_MIN_SHARE = 0.25
# EPS: the company's reported per-share earnings over the last 4 quarters (the standard TTM EPS, as
# quote services show it). Net income / shares is the fallback; it is wrong after a large change in
# share count (WAT after its merger: $1.00 vs reported $2.35).
EPS_SOURCES = (("EarningsPerShareDiluted",), ("EarningsPerShareBasic",))
OPERATING_INCOME_TAGS = ("OperatingIncomeLoss",
                         "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest")
OPERATING_CF_TAGS = ("NetCashProvidedByUsedInOperatingActivities",
                     "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
# CXT, LNTH and PSIX report capex only as PaymentsForCapitalImprovements (recorded 2026-12-01).
CAPEX_TAGS = ("PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets",
              "PaymentsForCapitalImprovements")
INTEREST_EXPENSE_TAGS = ("InterestExpense", "InterestAndDebtExpense", "InterestPaidNet")
EQUITY_TAGS = ("StockholdersEquity", "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest")
# A NYSE/Nasdaq-listed company has at least about a million publicly held shares (listing standards);
# a smaller count is a scaling error in the filing and is treated as missing.
MIN_SHARES = 1_000_000


# Filings that repeat a company's audited annual figures. SEC's companyfacts lists a fact under one
# filing when several report the same value, so an annual can appear only under the proxy statement
# (VRSN FY2025 net income $825.7M: DEF 14A, not the 10-K; recorded 2026-12-01). Such an entry is used
# only for a full-year period that no periodic report carries.
ANNUAL_COPY_FORMS = ("DEF 14A", "DEFA14A", "8-K")
YEAR_FORMS = ANNUAL_FORMS + ANNUAL_COPY_FORMS


def _is_year(u: dict) -> bool:
    days = _days_between(u.get("start"), u.get("end"))
    return days is not None and 350 <= days <= 380


def _facts_entries(facts: dict, tag: str, unit: str = "USD") -> list:
    """
    Periodic-report duration entries of one tag since 2023, one per (start, end): the latest filing
    wins. Each entry also carries `first_val` (the value as first filed) and `history` ((filed, value)
    pairs, oldest first), so a later restatement can be detected and the value known on a given date
    read (value_as_of). A full year that only an ANNUAL_COPY_FORMS filing carries is included.
    """
    units = facts.get("facts", {}).get("us-gaap", {}).get(tag, {}).get("units", {}).get(unit, [])
    latest, first, copies, history = {}, {}, {}, {}
    for u in units:
        if not (u.get("start") and u.get("end", "") >= "2023-01-01" and u.get("val") is not None):
            continue
        key = (u["start"], u["end"])
        if u.get("form") in PERIODIC_FORMS:
            if key not in latest or u.get("filed", "") >= latest[key].get("filed", ""):
                latest[key] = u
            if key not in first or u.get("filed", "") < first[key].get("filed", ""):
                first[key] = u
            history.setdefault(key, []).append((u.get("filed", ""), u["val"]))
        elif u.get("form") in ANNUAL_COPY_FORMS and _is_year(u):
            if key not in copies or u.get("filed", "") < copies[key].get("filed", ""):
                copies[key] = u                  # the earliest copy: closest to the annual report
    out = [{**u, "first_val": first[key]["val"], "history": sorted(history[key])} for key, u in latest.items()]
    out += [{**u, "first_val": u["val"], "history": [(u.get("filed", ""), u["val"])]}
            for key, u in copies.items() if key not in latest]
    return out


# A prior-year year-to-date figure restated after the annual report was filed:
# - TTM = annual + year-to-date - prior year-to-date AS KNOWN WHEN THE ANNUAL WAS FILED, so the annual
#   and the subtracted figure are on one basis and only the fiscal Q4 stays on the old basis. Subtracting
#   the restated figure mixed bases: BAC 2025 nine-month revenue $81.9B as filed, $84.7B restated (2.5%
#   of the year), recorded 2026-12-01.
# - A restatement larger than RESTATEMENT_TOLERANCE of the annual figure means the business changed
#   (spin-off, discontinued operation: APTV 2026 restated by 39% of the year): no TTM until a 10-K on
#   the new basis (Missing Data = FAIL).
RESTATEMENT_TOLERANCE = 0.10


def value_as_of(entry: dict, filed: str):
    """The entry's value as last filed on or before `filed` (its first value if none was), ignoring a
    later units correction (_scale_fix)."""
    known = [v for f, v in entry.get("history") or [] if f <= filed]
    value = known[-1] if known else entry.get("first_val", entry.get("val"))
    return entry.get("val") if _scale_fix(value, entry.get("val")) else value


def _scale_fix(first, now) -> bool:
    """True when `now` is `first` corrected by a factor of 1,000 or 1,000,000 (a units error in the
    first filing: BE's 2025 nine-month diluted EPS filed as -380, corrected to -0.38)."""
    if not first or not now:
        return False
    ratio = abs(first / now)
    return any(abs(ratio / k - 1) < 0.01 for k in (1e3, 1e6, 1e-3, 1e-6))


def restated_after(entry: dict, annual: dict) -> bool:
    """True when `entry` was restated in a filing made after `annual` was filed, by more than
    RESTATEMENT_TOLERANCE of the annual value. A units correction (_scale_fix) is not a restatement."""
    first, now, year = value_as_of(entry, annual.get("filed", "")), entry.get("val"), annual.get("val")
    if first is None or now is None or not year:
        return False
    material = abs(now - first) / abs(year) > RESTATEMENT_TOLERANCE
    return material and entry.get("filed", "") > annual.get("filed", "")


def facts_latest_filed(facts: dict, latest_end: str):
    """Filing date of the report that holds `latest_end` (the earliest periodic filing reporting a period
    that ends there), or None."""
    filed = [u.get("filed") for tag in FACTS_PERIOD_TAGS for u in _facts_entries(facts, tag)
             if u["form"] in PERIODIC_FORMS and u["end"] == latest_end and u.get("filed")]
    return min(filed) if filed else None


# Stock splits. A company restates its per-share figures and share counts for a split that happens
# before its report is filed; a split executed AFTER the filing leaves every EDGAR per-share value on
# the old share count until the next report (SNDK 8-for-1 on 2026-11-20, 10-Q filed 2026-10-30: EPS
# $125.61 per old share, P/E 0.75 at $93.87; per new share $15.70, P/E 5.98).
POLYGON_SPLITS_URL = "https://api.polygon.io/v3/reference/splits"
SPLIT_PER_SHARE_FIELDS = ("eps", "revenue_per_share", "fcf_per_share")


def split_factor(splits: list, filed: str, today: str):
    """Product of split_to / split_from over the splits executed after `filed` and on or before `today`,
    or None when there is none (or the filing date is unknown)."""
    if not filed:
        return None
    factor = 1.0
    for sp in splits:
        day = sp.get("execution_date") or ""
        frm, to = sp.get("split_from"), sp.get("split_to")
        if filed < day <= today and frm and to and frm > 0 and to > 0:
            factor *= to / frm
    return factor if abs(factor - 1.0) > 1e-9 else None


def apply_split(stock, factor) -> None:
    """Divide the EDGAR per-share values by `factor` and record it (split_factor)."""
    if not factor:
        return
    for name in SPLIT_PER_SHARE_FIELDS:
        value = getattr(stock, name, None)
        if value is not None:
            setattr(stock, name, value / factor)
    stock.split_factor = factor


def facts_latest_end(facts: dict):
    """Newest period end the company reported in a periodic report (income and cash-flow tags), or None."""
    ends = [u["end"] for tag in FACTS_PERIOD_TAGS for u in _facts_entries(facts, tag) if u["form"] in PERIODIC_FORMS]
    return max(ends) if ends else None


def ttm_from_companyfacts(facts: dict, tag: str, unit: str, latest_end: str):
    """
    TTM of one tag from a company's own filings, ending at `latest_end`, or None.

    Latest period is a fiscal year (10-K ending at latest_end): that year. Latest period is a
    10-Q: TTM = last 10-K + year-to-date (the longest duration ending at latest_end) - the same
    year-to-date one year earlier. The 10-K must end the day before the YTD starts. If the tag
    has no filing ending at latest_end, or no matching 10-K or prior-year YTD exists, the result
    is None; an older annual is never returned as if it were current.
    """
    if not latest_end:
        return None
    return ttm_from_entries(_facts_entries(facts, tag, unit), latest_end)


def ttm_from_entries(entries: list, latest_end: str):
    """The TTM rule of ttm_from_companyfacts applied to a list of duration entries."""
    return ttm_detail(entries, latest_end)[0]


def ttm_detail(entries: list, latest_end: str) -> tuple:
    """(TTM or None, reason). reason is "restated" when the annual predates a restatement of the
    prior-year period (see restated_after), else None."""
    def days(u):
        return _days_between(u["start"], u["end"])
    def near(end, target, tolerance):
        gap = _days_between(end, target)
        return gap is not None and abs(gap) <= tolerance
    current = [u for u in entries if near(u["end"], latest_end, 7) and days(u)]
    if not current:
        return None, None
    annual_now = [u for u in current if 350 <= days(u) <= 380 and u["form"] in YEAR_FORMS]
    if annual_now:
        return annual_now[0]["val"], None
    # Year-to-date: the longest period of 60-300 days ending at latest_end. Some 10-Qs also carry a
    # trailing 12-month figure (FCBC 2026), which is not a year-to-date and is not picked.
    ytds = [u for u in current if 60 <= days(u) <= 300]
    if not ytds:
        return None, None
    ytd = max(ytds, key=days)
    def gap_is(first, second, expected, tolerance):
        gap = _days_between(first, second)
        return gap is not None and abs(gap - expected) <= tolerance
    annuals = [u for u in entries if 350 <= days(u) <= 380 and u["form"] in YEAR_FORMS
               and gap_is(u["end"], ytd["start"], 1, 7)]
    prior = [u for u in entries if abs(days(u) - days(ytd)) <= 7 and gap_is(u["end"], ytd["end"], 365, 10)]
    if not annuals or not prior:
        return None, None
    if restated_after(prior[0], annuals[0]):
        return None, "restated"            # the business changed (see RESTATEMENT_TOLERANCE)
    return annuals[0]["val"] + ytd["val"] - value_as_of(prior[0], annuals[0].get("filed", "")), None



# Tags that may be combined period by period: they report the same item (cash paid for capital
# assets), so a 10-K under one and 10-Qs under another give one consistent TTM (CXT capex,
# recorded 2026-12-01). Other lists are alternatives for different concepts (operating income vs
# pretax income, net income vs net income to common, accrual vs cash interest) and are never mixed.
COMBINABLE_TAGS = frozenset(CAPEX_TAGS)
COMBINED = "__combined__"


def ttm_and_tag(facts: dict, tags, latest_end: str, unit: str = "USD", only=None):
    """
    (TTM ending at `latest_end`, the tag it came from) or (None, None). The first tag that gives a
    TTM on its own wins; if none does and every tag in `tags` is in COMBINABLE_TAGS, their entries
    are combined one per exact (start, end) period (tag COMBINED). `only` restricts the choice to
    one tag (or COMBINED), so a prior-year TTM uses the same source as the current one.
    """
    if not latest_end:
        return None, None
    for tag in tags:
        if only not in (None, tag):
            continue
        value = ttm_from_companyfacts(facts, tag, unit, latest_end)
        if value is not None:
            return value, tag
    if only in (None, COMBINED) and len(tags) > 1 and set(tags) <= COMBINABLE_TAGS:
        combined = {}
        for tag in tags:
            for entry in _facts_entries(facts, tag, unit):
                combined.setdefault((entry["start"], entry["end"]), entry)
        value = ttm_from_entries(list(combined.values()), latest_end)
        if value is not None:
            return value, COMBINED
    return None, None


def choose_source(values: dict, largest: bool, duplicates=None):
    """From {source index: TTM}: the largest (largest=True) or the first by index. `duplicates` maps a
    source to the sources it repeats; it is ignored when any of those has a value.
    Returns (value, index) or (None, None)."""
    if not values:
        return None, None
    preferred = {i: v for i, v in values.items()
                 if not (duplicates and duplicates.get(i, frozenset()) & values.keys())}
    idx = max(preferred, key=lambda i: preferred[i]) if largest else min(preferred)
    return preferred[idx], idx


def source_ttm(facts: dict, sources, latest_end: str, unit: str = "USD", only=None,
               largest: bool = False, duplicates=None, valid=None):
    """
    (TTM, index of the source) ending at `latest_end`, or (None, None). A source's TTM exists when every
    tag in it has one (a multi-tag source is their sum). Among sources with a TTM: the first in order,
    or the largest when `largest` (see REVENUE_SOURCES). `only` restricts to one source index, so a
    prior-year TTM uses the same source as the current one.
    """
    if not latest_end:
        return None, None
    values = {}
    for idx, tags in enumerate(sources):
        if only is not None and idx != only:
            continue
        details = [ttm_detail(_facts_entries(facts, tag, unit), latest_end) for tag in tags]
        if largest and any(reason == "restated" for _v, reason in details):
            # A candidate for the total was rejected as restated: any other candidate is a part of
            # it (BAC: lease income $2.3B stood in for $120B), so there is no value.
            return None, None
        parts = [value for value, _reason in details]
        if all(part is not None for part in parts) and (valid is None or valid(idx, sum(parts))):
            values[idx] = sum(parts)
            if not largest:
                break
    return choose_source(values, largest, duplicates)


def revenue_ttm(facts: dict, latest_end: str, only=None):
    """(revenue TTM, source index) by the REVENUE_SOURCES rule."""
    def valid(idx, value):
        if idx != NII_ALONE:
            return True
        gross = ttm_from_companyfacts(facts, "InterestAndDividendIncomeOperating", "USD", latest_end)
        return gross is None or (gross > 0 and value >= NII_ALONE_MIN_SHARE * gross)
    return source_ttm(facts, REVENUE_SOURCES, latest_end, only=only, largest=True,
                      duplicates=REVENUE_DUPLICATES, valid=valid)


def first_ttm(facts: dict, tags, latest_end: str, unit: str = "USD"):
    """The TTM of ttm_and_tag without the tag."""
    return ttm_and_tag(facts, tags, latest_end, unit)[0]


def instant_at(facts: dict, tag: str, end: str, unit: str = "USD", namespace: str = "us-gaap"):
    """Balance-sheet (instant) value of `tag` dated within 7 days of `end`, latest filing wins, or None."""
    units = facts.get("facts", {}).get(namespace, {}).get(tag, {}).get("units", {}).get(unit, [])
    best = None
    for u in units:
        gap = _days_between(u.get("end"), end)
        if (u.get("start") is None and gap is not None and abs(gap) <= 7 and u.get("val") is not None
                and u.get("form") in PERIODIC_FORMS):
            if best is None or u.get("filed", "") >= best.get("filed", ""):
                best = u
    return best["val"] if best else None


def prior_period_end(facts: dict, latest_end: str):
    """The company's own period end about one year before `latest_end` (its prior-year quarter), or None."""
    ends = {u["end"] for tag in FACTS_PERIOD_TAGS for u in _facts_entries(facts, tag)}
    best = None
    for end in ends:
        gap = _days_between(end, latest_end)
        if gap is not None and abs(gap - 365) <= 10:
            if best is None or abs(gap - 365) < abs(_days_between(best, latest_end) - 365):
                best = end
    return best


def shares_at(facts: dict, latest_end: str):
    """Shares outstanding at `latest_end`: the balance-sheet count, else the cover-page count filed with
    that report, else basic (then diluted) weighted-average shares for the period. None if none is
    dated there. Basic before diluted: an Up-C's diluted count includes the insiders' units (FLOC)."""
    value = instant_at(facts, "CommonStockSharesOutstanding", latest_end, unit="shares")
    if value and value >= MIN_SHARES:
        return value
    # Cover-page count: dated on or up to 120 days after the period end (the filing date is later).
    cover = facts.get("facts", {}).get("dei", {}).get("EntityCommonStockSharesOutstanding", {}) \
        .get("units", {}).get("shares", [])
    dated = []
    for u in cover:
        after = _days_between(latest_end, u.get("end"))
        if (u.get("val") or 0) >= MIN_SHARES and u.get("form") in PERIODIC_FORMS and after is not None and 0 <= after <= 120:
            dated.append(u)
    if dated:
        return min(dated, key=lambda u: u["end"])["val"]
    for tag in ("WeightedAverageNumberOfSharesOutstandingBasic", "WeightedAverageNumberOfDilutedSharesOutstanding"):
        dated = []
        for u in _facts_entries(facts, tag, "shares"):
            gap = _days_between(u["end"], latest_end)
            if gap is not None and abs(gap) <= 7 and (u.get("val") or 0) >= MIN_SHARES:
                dated.append(u)
        if dated:
            # the shortest period ending at latest_end: the latest quarter's average, not year-to-date
            return min(dated, key=lambda u: _days_between(u["start"], u["end"]) or 0)["val"]
    return None


def diluted_shares_at(facts: dict, latest_end: str):
    """Diluted weighted-average shares of the latest quarter ending at `latest_end`, or None."""
    dated = []
    for u in _facts_entries(facts, "WeightedAverageNumberOfDilutedSharesOutstanding", "shares"):
        gap = _days_between(u["end"], latest_end)
        if gap is not None and abs(gap) <= 7 and (u.get("val") or 0) >= MIN_SHARES:
            dated.append(u)
    return min(dated, key=lambda u: _days_between(u["start"], u["end"]) or 0)["val"] if dated else None


def economic_shares(shares, diluted):
    """
    The share count for whole-company per-share figures (revenue, FCF): the larger of the EPS share
    count and diluted shares. Net income in EPS is the listed company's share, but revenue and cash
    flow are the whole company's, which belongs to all share classes: FLOC's founders hold an unlisted
    class (diluted 91.4M vs 44.4M listed; FMP market cap uses 93.1M). For most companies the two
    counts differ by 1-2%.
    """
    candidates = [n for n in (shares, diluted) if n and n >= MIN_SHARES]
    return max(candidates) if candidates else None


def values_from_companyfacts(facts: dict, latest_end: str) -> dict:
    """
    Every raw value _assemble needs, from one company's own filings, all ending at `latest_end`
    (balance sheet dated at it, TTM ending at it, prior TTM ending one year earlier). USD only:
    a filer that reports in another currency gets None (no FX conversion is done).
    """
    prior_end = prior_period_end(facts, latest_end)
    equity = None
    for tag in EQUITY_TAGS:
        equity = instant_at(facts, tag, latest_end)
        if equity is not None:
            break
    net_income, ni_tag = ttm_and_tag(facts, NET_INCOME_TAGS, latest_end)
    revenue, rev_source = revenue_ttm(facts, latest_end)
    operating_income, oi_tag = ttm_and_tag(facts, OPERATING_INCOME_TAGS, latest_end)

    def prior(tags, tag):
        # Growth compares like with like: the prior-year TTM comes from the same tag.
        return ttm_and_tag(facts, tags, prior_end, only=tag)[0] if prior_end and tag else None
    return {
        "net_income": net_income,
        "revenue": revenue,
        "operating_income": operating_income,
        "operating_cash_flow": first_ttm(facts, OPERATING_CF_TAGS, latest_end),
        "capex": first_ttm(facts, CAPEX_TAGS, latest_end),
        "interest_expense": first_ttm(facts, INTEREST_EXPENSE_TAGS, latest_end),
        "prev_net_income": prior(NET_INCOME_TAGS, ni_tag),
        "prev_revenue": (revenue_ttm(facts, prior_end, only=rev_source)[0]
                         if prior_end and rev_source is not None else None),
        "eps_reported": source_ttm(facts, EPS_SOURCES, latest_end, unit="USD/shares")[0],
        "prev_operating_income": prior(OPERATING_INCOME_TAGS, oi_tag),
        "stockholders_equity": equity,
        "liabilities": instant_at(facts, "Liabilities", latest_end),
        "assets_current": instant_at(facts, "AssetsCurrent", latest_end),
        "liabilities_current": instant_at(facts, "LiabilitiesCurrent", latest_end),
        "inventory": instant_at(facts, "InventoryNet", latest_end),
        "cash": instant_at(facts, "CashAndCashEquivalentsAtCarryingValue", latest_end),
        "shares_outstanding": shares_at(facts, latest_end),
        "shares_diluted": diluted_shares_at(facts, latest_end),
    }


# Periodic reports that carry XBRL financial statements (amendments included).
INDEX_FORMS = {"10-Q", "10-K", "10-KT", "20-F", "40-F", "10-Q/A", "10-K/A", "20-F/A", "40-F/A"}


def ciks_with_periodic_filings(form_idx: str, cutoff_ordinal: int) -> set:
    """
    CIKs that filed one of INDEX_FORMS on or after the cutoff date, from SEC's form.idx text
    (fixed-width: form type first, then company name, CIK, date filed, file name).
    """
    out = set()
    for line in form_idx.splitlines():
        form = line[:12].strip()
        if form not in INDEX_FORMS:
            continue
        parts = line.split()
        try:
            filed = date.fromisoformat(parts[-2]).toordinal()
            cik = int(parts[-3])
        except (ValueError, IndexError):
            continue
        if filed >= cutoff_ordinal:
            out.add(cik)
    return out


EPS_CONFLICT_RATIO = 10


def pick_eps(reported, computed, net_income, revenue_per_share):
    """
    (EPS, basis). The company's reported EPS over the last 4 quarters is the standard TTM EPS and is
    used when it is plausible: it has the sign of net income, and a profit is not larger than revenue
    per share (that is a scaling or tagging error in the filing). Otherwise
    net income / shares. basis: "reported", "computed", "computed_split" or None.
    When both exist and differ more than EPS_CONFLICT_RATIO times, the reported per-share figures mix
    periods before and after a stock split (BKNG 2026: Q3 2025 EPS $84.41, 2026 quarters $1-4; the
    derived TTM is $168, net income / today's shares $9.65). Dollar amounts and today's share count do
    not mix, and implausible share counts are already rejected (MIN_SHARES), so the computed EPS is
    used (basis "computed_split"). Share-count changes without a split give 2-3x and keep the
    reported figure (FLOC 1.36 vs 0.63, WAT 2.35 vs 1.00).
    """
    if reported is not None and computed:
        ratio = abs(reported) / abs(computed)
        if ratio > EPS_CONFLICT_RATIO or ratio < 1 / EPS_CONFLICT_RATIO:
            return computed, "computed_split"
    plausible = reported is not None
    if plausible and net_income is not None and net_income != 0 and (reported > 0) != (net_income > 0):
        plausible = False
    if plausible and revenue_per_share and reported > 0 and reported > revenue_per_share:
        plausible = False        # a profit larger than all revenue (a loss larger than revenue is normal)
    if plausible:
        return reported, "reported"
    if computed is not None:
        return computed, "computed"
    return None, None

class EdgarProvider(DataProvider):
    """
    Fundamentals for every listed company from its own SEC filings (companyfacts API): TTM income
    and cash-flow values, the balance sheet and the share count, all ending at the company's
    latest periodic report.
    """

    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    TICKERS_EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"

    # SEC requires a User-Agent header with contact info
    HEADERS = {
        "User-Agent": "stock-screener-app bahrigokhanyilmaz@gmail.com",
        "Accept-Encoding": "gzip, deflate",
    }

    def __init__(self, fiscal_year: int = 2025, min_market_cap: float = 300_000_000,
                 polygon_api_key: str = None, **kwargs):
        """
        Initialize the EDGAR provider.

        Args:
            fiscal_year: Legacy fallback year (no longer used — quarters are computed dynamically)
            min_market_cap: Minimum market cap filter (applied after price enrichment)
        """
        self._fiscal_year = fiscal_year
        self._min_market_cap = min_market_cap
        self._ticker_to_cik: dict[str, int] = {}
        self._cik_to_ticker: dict[int, str] = {}
        self._cik_to_company: dict[int, str] = {}
        self.stale_excluded: dict = {}            # reason -> count of stocks dropped for an old or missing period end
        self.build_stats: dict = {}               # companies by build outcome (see _build_from_companyfacts)
        self._polygon_api_key = polygon_api_key
        self.split_stats: dict = {}               # splits listed / stocks adjusted (see _apply_splits)
        self._rate_lock = threading.Lock()
        self._request_times: list = []
        self.companyfacts_failures = 0             # companyfacts requests that failed after all retries
        self.companyfacts_attempts = 0
        self.companyfacts_failure_reasons: dict = {}   # HTTP status or exception name -> count

    @property
    def name(self) -> str:
        return "SEC EDGAR"

    def _load_ticker_mapping(self):
        """
        Load the SEC's official ticker → CIK mapping file.

        This file maps all known tickers to their CIK (Central Index Key),
        which is the unique identifier SEC uses for each company.
        """
        if self._ticker_to_cik:
            return  # Already loaded

        print("  Loading SEC ticker → CIK mapping...")
        response = http_requests.get(self.TICKERS_URL, headers=self.HEADERS, timeout=30)
        response.raise_for_status()
        data = response.json()

        for entry in data.values():
            ticker = entry["ticker"]
            cik = entry["cik_str"]
            title = entry["title"]
            self._ticker_to_cik[ticker] = cik
            # SEC lists a company's main common stock first and its preferreds, warrants and notes
            # after it. Keep the first: the old "last wins" mapped Alphabet to GOOGM, Meta to METAM,
            # Bank of America to BML-PJ, AMG to MGRB and Dave to DAVEW (1,419 companies on
            # 2026-12-01), so those were priced with the other security's quote.
            self._cik_to_ticker.setdefault(cik, ticker)
            self._cik_to_company.setdefault(cik, title)

        print(f"  Loaded {len(self._ticker_to_cik)} ticker mappings")

    def get_stock_universe(self) -> list[str]:
        """
        Every NYSE/Nasdaq-listed company that filed a periodic report (10-Q, 10-K, 10-KT, 20-F,
        40-F, or an amendment) in the last EDGAR_MAX_AGE_DAYS days, one ticker per company.

        Source: SEC's quarterly form index (one file per calendar quarter, current and previous
        two) and SEC's ticker-exchange list. The old universe was "companies with a NetIncomeLoss
        row in the latest calendar-quarter frame", which left out every company whose latest
        quarter was a fiscal Q4 (filed in a 10-K), whose quarter SEC filed under an earlier
        calendar frame, or that tags net income differently (MU, QCOM, TEL, DLB, CNM, MDT, SHOE,
        JLL on 2026-11-30). Raises ProviderError when the index cannot be read, so a run never
        silently uses a smaller universe.
        """
        self._load_ticker_mapping()
        today = _today()
        cutoff = today.toordinal() - EDGAR_MAX_AGE_DAYS
        fresh = set()
        for year, quarter in self._index_quarters(today):
            url = f"https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{quarter}/form.idx"
            resp = http_requests.get(url, headers=self.HEADERS, timeout=120)
            if resp.status_code == 404 and (year, quarter) == self._index_quarters(today)[0]:
                continue        # the new quarter's index may not exist yet on its first day
            if resp.status_code != 200:
                raise ProviderError(f"SEC form index {year} QTR{quarter}: HTTP {resp.status_code}")
            fresh |= ciks_with_periodic_filings(resp.text, cutoff)
        listed = self._listed_tickers()
        symbols = set()
        for cik in fresh:
            ticker = self._cik_to_ticker.get(cik)
            if ticker not in listed.get(cik, ()):
                ticker = next(iter(listed.get(cik, ())), None)      # first listed, in SEC's order
            if ticker:
                symbols.add(ticker)
        print(f"  Universe: {len(symbols)} NYSE/Nasdaq companies with a periodic report filed since "
              f"{date.fromordinal(cutoff)} ({len(fresh)} filers)")
        if not symbols:
            raise ProviderError("SEC form index gave an empty universe")
        return sorted(symbols)

    @staticmethod
    def _index_quarters(today: date) -> list:
        """(year, quarter) of the current calendar quarter and the two before it, newest first."""
        year, quarter = today.year, (today.month - 1) // 3 + 1
        out = []
        for _ in range(3):
            out.append((year, quarter))
            quarter -= 1
            if quarter == 0:
                year, quarter = year - 1, 4
        return out

    def _listed_tickers(self) -> dict:
        """CIK -> clean NYSE/Nasdaq tickers (no '-', '/', '+', '.', at most 5 letters), in SEC's list order."""
        resp = http_requests.get(self.TICKERS_EXCHANGE_URL, headers=self.HEADERS, timeout=30)
        if resp.status_code != 200:
            raise ProviderError(f"SEC ticker-exchange list: HTTP {resp.status_code}")
        data = resp.json()
        fields = data["fields"]
        listed = {}
        for row in data["data"]:
            entry = dict(zip(fields, row))
            ticker = entry.get("ticker") or ""
            if (entry.get("exchange") in ("NYSE", "Nasdaq") and len(ticker) <= 5
                    and not any(c in ticker for c in "-/+.")):
                listed.setdefault(entry["cik"], []).append(ticker)
        return listed

    def get_fundamentals(self, symbol: str) -> Optional[StockFundamentals]:
        """
        One stock from its own filings (companyfacts), with the same rules as the batch path:
        values end at its latest periodic report, `period_end` is set, and data older than
        EDGAR_MAX_AGE_DAYS is not returned. The pipeline uses get_fundamentals_batch().
        """
        self._load_ticker_mapping()
        cik = self._ticker_to_cik.get(symbol)
        if not cik:
            return None
        built = self._apply_period_end(self._build_from_companyfacts([(symbol, cik)]))
        return built[0] if built else None

    def get_fundamentals_batch(self, symbols: list[str]) -> list[StockFundamentals]:
        """
        Every requested stock from its own filings (companyfacts, one request per company, ~9/s).

        The SEC bulk Frames API is not used: its rows carry no filing date (so a restatement is
        invisible), it files a fiscal year under the calendar year it mostly overlaps, and its annual
        rows were mis-scaled for some filers (RCMT FY2025 net income 16,334,000,000 vs $16.3M filed,
        2026-12-01). Raises ProviderError when fewer than MIN_BUILT_SHARE of the companies are built.
        """
        self._load_ticker_mapping()
        pairs = [(symbol, self._ticker_to_cik[symbol]) for symbol in dict.fromkeys(symbols)
                 if self._ticker_to_cik.get(symbol)]
        results = self._build_from_companyfacts(pairs)
        print(f"  Built fundamentals for {len(results)}/{len(symbols)} stocks")
        if pairs and len(results) < self.MIN_BUILT_SHARE * len(pairs):
            raise ProviderError(f"Step 1 built {len(results)} of {len(pairs)} companies "
                                f"(floor {self.MIN_BUILT_SHARE:.0%}); companyfacts failures: {self.companyfacts_failures}")
        # Fundamentals older than EDGAR_MAX_AGE_DAYS (or undated) are not passed on as current.
        results = self._apply_period_end(results)
        self._apply_splits(results)
        # Coverage report: log how many stocks have data for each key metric
        total = len(results)
        if total > 0:
            coverage_metrics = [
                ("eps", "EPS"),
                ("fcf_per_share", "FCF/share"),
                ("operating_margin", "Op Margin"),
                ("debt_to_equity", "D/E"),
                ("quick_ratio", "Quick Ratio"),
                ("revenue_growth_yoy", "Rev Growth"),
                ("eps_growth_yoy", "EPS Growth"),
                ("interest_coverage_ratio", "ICR"),
                ("revenue_per_share", "Rev/share"),
            ]
            print(f"  === COVERAGE REPORT ({total} stocks) ===")
            for field, label in coverage_metrics:
                has_data = sum(1 for s in results if getattr(s, field, None) is not None)
                pct = has_data / total * 100
                flag = " ⚠️" if pct < 75 else ""
                print(f"    {label:<12s}: {has_data:>5d}/{total} ({pct:.1f}%){flag}")

        return results

    COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

    # Worker threads for the companyfacts build. The 9 req/s limiter is meant to be the bound: it is while
    # a request (download + parse + build) takes under BUILD_WORKERS / 9 s. With 8 workers that was 0.89 s;
    # Step 1 ran 600 s on 2026-12-01..14, 770-840 s on 6 days after 12-03 and timed out at 900 s on 2026-12-18.
    BUILD_WORKERS = 16
    COMPANYFACTS_ATTEMPTS = 3        # a 429, 5xx or network error is retried (1 s, then 2 s back-off)
    # Circuit breaker: an SEC outage is a failure RATE, not a count. A full run makes ~5,100 requests;
    # 51 (1%) failed after retries on 2026-12-01 while a 400-request probe had none.
    BREAKER_MIN_ATTEMPTS = 200
    BREAKER_MAX_FAILURE_RATE = 0.05

    def _fetch_companyfacts(self, cik: int) -> dict:
        """
        One company's companyfacts JSON, at most 9 requests per second across threads (SEC allows 10).
        {} when the company has none (404) or every attempt failed; failures are counted in
        `self.companyfacts_failures` so a burst of errors is visible in the Step 1 metadata.
        """
        with self._rate_lock:
            self.companyfacts_attempts += 1
        reason = None
        for attempt in range(self.COMPANYFACTS_ATTEMPTS):
            with self._rate_lock:
                now = time.time()
                while self._request_times and now - self._request_times[0] > 1.0:
                    self._request_times.pop(0)
                if len(self._request_times) >= 9:
                    wait = 1.0 - (now - self._request_times[0])
                    if wait > 0:
                        time.sleep(wait)
                self._request_times.append(time.time())
            try:
                resp = http_requests.get(self.COMPANYFACTS_URL.format(cik=cik), headers=self.HEADERS, timeout=15)
                if resp.status_code == 200:
                    return resp.json()
                if resp.status_code == 404:
                    return {}
                reason = f"HTTP {resp.status_code}"
            except Exception as e:
                reason = type(e).__name__
            if attempt + 1 < self.COMPANYFACTS_ATTEMPTS:
                time.sleep(2 ** attempt)
        with self._rate_lock:
            self.companyfacts_failures += 1
            self.companyfacts_failure_reasons[reason] = self.companyfacts_failure_reasons.get(reason, 0) + 1
            failures, attempts = self.companyfacts_failures, self.companyfacts_attempts
        if attempts >= self.BREAKER_MIN_ATTEMPTS and failures / attempts > self.BREAKER_MAX_FAILURE_RATE:
            # SEC is down or blocking us: stop now (each failure costs up to ~48 s), so the run fails
            # and alarms well inside the 900 s Lambda timeout.
            raise ProviderError(f"companyfacts failed {failures} of {attempts} requests after retries "
                                f"({self.companyfacts_failure_reasons}): SEC unavailable")
        return {}

    def _build_from_companyfacts(self, pairs: list) -> list:
        """
        Build each (symbol, CIK) from the company's own filings (companyfacts): every value ends at
        the company's latest periodic report (facts_latest_end), whatever its fiscal calendar or form
        (10-Q, 10-K, 20-F, 40-F). `period_end` is that date; _apply_period_end drops it if too old.
        """
        self.build_stats = {"needed": len(pairs), "built": 0, "no_facts": 0, "no_period": 0,
                                "no_core_values": 0, "error": 0}
        if not pairs:
            return []
        print(f"  Building {len(pairs)} companies from their own filings (companyfacts)...")
        lock = threading.Lock()

        def build(pair):
            symbol, cik = pair
            facts = self._fetch_companyfacts(cik)
            if not facts:
                return "no_facts", None
            latest_end = facts_latest_end(facts)
            if not latest_end:
                return "no_period", None
            stock = self._assemble(symbol, cik, values_from_companyfacts(facts, latest_end))
            if stock is None:
                return "no_core_values", None
            stock.period_end = latest_end
            stock.period_filed = facts_latest_filed(facts, latest_end)
            return "built", stock

        built = []
        with ThreadPoolExecutor(max_workers=self.BUILD_WORKERS) as pool:
            futures = {pool.submit(build, pair): pair for pair in pairs}
            started, done = time.time(), 0
            for future in as_completed(futures):
                try:
                    outcome, stock = future.result()
                except ProviderError:
                    raise                                  # SEC outage (circuit breaker): fail the run
                except Exception as e:                     # one odd filing: counted; the floor catches a systemic bug
                    print(f"    build error {futures[future][0]} (CIK {futures[future][1]}): {type(e).__name__}: {e}")
                    outcome, stock = "error", None
                with lock:
                    self.build_stats[outcome] += 1
                done += 1
                if done % 500 == 0:
                    print(f"    {done}/{len(pairs)} companies in {time.time() - started:.0f} s "
                          f"({self.companyfacts_attempts} requests, {self.companyfacts_failures} failed)")
                if stock is not None:
                    built.append(stock)
        built.sort(key=lambda st: st.symbol)
        print(f"  Build: {self.build_stats}")
        return built

    def _assemble(self, symbol: str, cik: int, v: dict):
        """
        One company's StockFundamentals from raw TTM, balance-sheet and share values (keys as in
        values_from_companyfacts). None when net income and equity are both missing.
        """
        net_income = v.get("net_income")
        revenue = v.get("revenue")
        operating_income = v.get("operating_income")
        operating_cf = v.get("operating_cash_flow")
        capex = v.get("capex")
        equity = v.get("stockholders_equity")
        liabilities = v.get("liabilities")
        assets_current = v.get("assets_current")
        liabilities_current = v.get("liabilities_current")
        shares = v.get("shares_outstanding")
        inventory = v.get("inventory")
        interest_expense = v.get("interest_expense")

        # Prior year data for growth calculations
        prev_net_income = v.get("prev_net_income")
        prev_revenue = v.get("prev_revenue")

        # Need at least net income and equity to be useful
        if net_income is None and equity is None:
            return None

        # Calculate ratios
        computed_eps = net_income / shares if net_income is not None and shares and shares > 0 else None
        whole = economic_shares(shares, v.get("shares_diluted"))
        revenue_per_share = revenue / whole if revenue and whole else None
        # plausibility on the EPS share basis: a profit per listed share vs revenue per listed share
        eps, eps_basis = pick_eps(v.get("eps_reported"), computed_eps, net_income,
                                  revenue / shares if revenue and shares and shares > 0 else None)
        # D/E: (Total Liabilities - Current Liabilities) / Equity
        # Uses broadest tags (4,800+ coverage) instead of specific LongTermDebt (1,600)
        noncurrent_liabilities = None
        if liabilities is not None and liabilities_current is not None:
            noncurrent_liabilities = liabilities - liabilities_current
        debt_to_equity = noncurrent_liabilities / equity if noncurrent_liabilities is not None and equity and equity > 0 else None
        current_ratio = assets_current / liabilities_current if assets_current and liabilities_current and liabilities_current > 0 else None
        quick_ratio = ((assets_current or 0) - (inventory or 0)) / liabilities_current if assets_current and liabilities_current and liabilities_current > 0 else None
        operating_margin = operating_income / revenue if operating_income is not None and revenue and revenue > 0 else None
        net_margin = net_income / revenue if net_income is not None and revenue and revenue > 0 else None
        roe = net_income / equity if net_income is not None and equity and equity > 0 else None

        # Growth (calculated locally from prior year comparison)
        eps_growth = None
        if net_income and prev_net_income and shares and shares > 0 and prev_net_income != 0:
            prev_eps = prev_net_income / shares
            curr_eps = net_income / shares
            if prev_eps > 0:
                eps_growth = (curr_eps - prev_eps) / prev_eps

        revenue_growth = None
        if revenue and prev_revenue and prev_revenue > 0:
            revenue_growth = (revenue - prev_revenue) / prev_revenue

        # Operating income growth YoY
        prev_operating_income = v.get("prev_operating_income")
        operating_income_growth = None
        if operating_income and prev_operating_income and prev_operating_income > 0:
            operating_income_growth = (operating_income - prev_operating_income) / prev_operating_income

        # Free cash flow per share (operating cash flow - capex) / shares
        # A missing capex is not zero: without it FCF is None (Missing Data = FAIL). A capex
        # row of 0 is a reported zero and is used.
        fcf_per_share = None
        if operating_cf is not None and capex is not None and whole:
            fcf = operating_cf - capex  # capex is positive in EDGAR
            fcf_per_share = fcf / whole

        # Interest Coverage Ratio: Operating Income / Interest Expense
        # Measures how easily a company can pay interest on its debt.
        # > 3.0 = comfortable, > 5.0 = strong, < 1.0 = can't cover interest
        interest_coverage = None
        if operating_income is not None and interest_expense and interest_expense > 0:
            interest_coverage = operating_income / interest_expense

        stock = StockFundamentals(
            symbol=symbol,
            company_name=self._cik_to_company.get(cik, ""),
            sector="",
            industry="",
            market_cap=None,
            price=None,
            exchange="",
            pe_ratio=None,  # Filled by enrichment (Price / EPS)
            forward_pe=None,  # Requires analyst estimates (FMP, filled in Step 3)
            peg_ratio=None,  # Filled by enrichment (P/E / growth)
            price_to_fcf=None,  # Filled by enrichment (Price / FCF per share)
            price_to_book=None,
            price_to_sales=None,
            ev_to_ebitda=None,
            debt_to_equity=debt_to_equity,
            quick_ratio=quick_ratio,
            current_ratio=current_ratio,
            interest_coverage_ratio=interest_coverage,
            operating_margin=operating_margin,
            net_profit_margin=net_margin,
            gross_margin=None,
            return_on_equity=roe,
            eps_growth_yoy=eps_growth,
            revenue_growth_yoy=revenue_growth,
            operating_income_growth_yoy=operating_income_growth,
            revenue_growth_qoq=None,
            earnings_growth_qoq=None,
            estimated_lt_growth=None,  # Requires analyst estimates (FMP, filled in Step 3)
            analyst_recommendation=None,
            analyst_target_price=None,
            target_price_upside=None,  # Requires analyst target (FMP, filled in Step 3)
            institutional_ownership=None,
            institutional_transactions=None,
            eps=eps,
            eps_basis=eps_basis,
            revenue_per_share=revenue_per_share,
            fcf_per_share=fcf_per_share,
            dividend_yield=None,
            payout_ratio=None,
        )
        return stock

    # A run that builds fewer than this share of its universe failed somewhere (SEC errors, a parsing
    # change); it raises instead of passing a partial market on. 4,397 of 4,663 (94%) on 2026-12-01.
    # Counted before the 180-day drop (those drops are legitimate). It also applies to a `universe`
    # override passed to the handler; the single-stock get_fundamentals has no floor.
    MIN_BUILT_SHARE = 0.85

    SPLITS_ATTEMPTS = 3
    SPLITS_PAGE_PAUSE_S = 13          # Polygon free tier: 5 requests per minute

    def _fetch_splits(self, since: str) -> list:
        """Every split Polygon lists with an execution date on or after `since` (all pages). Raises
        ProviderError when a page cannot be read: a run never passes on unadjusted per-share values."""
        url, params, out = POLYGON_SPLITS_URL, {"execution_date.gte": since, "limit": 1000}, []
        while url:
            for attempt in range(self.SPLITS_ATTEMPTS):
                try:
                    resp = http_requests.get(url, params={**params, "apiKey": self._polygon_api_key}, timeout=30)
                    if resp.status_code == 200:
                        break
                    reason = f"HTTP {resp.status_code}"
                except Exception as e:
                    reason = type(e).__name__
                time.sleep(self.SPLITS_PAGE_PAUSE_S)
            else:
                raise ProviderError(f"Polygon splits list unreadable ({reason})")
            data = resp.json()
            out += data.get("results") or []
            url, params = data.get("next_url"), {}
            if url:
                time.sleep(self.SPLITS_PAGE_PAUSE_S)
        return out

    def _apply_splits(self, results: list) -> None:
        """Adjust per-share values for splits executed after each company's latest filing (see split_factor)."""
        if not self._polygon_api_key:
            print("  WARN no Polygon key: per-share values not checked for stock splits")
            self.split_stats = {"checked": False}
            return
        today = _today()
        splits = self._fetch_splits(date.fromordinal(today.toordinal() - EDGAR_MAX_AGE_DAYS).isoformat())
        by_ticker = {}
        for sp in splits:
            by_ticker.setdefault(sp.get("ticker"), []).append(sp)
        adjusted = {}
        for stock in results:
            factor = split_factor(by_ticker.get(stock.symbol, []), stock.period_filed, today.isoformat())
            if factor:
                apply_split(stock, factor)
                adjusted[stock.symbol] = round(factor, 6)
        self.split_stats = {"checked": True, "splits_listed": len(splits), "adjusted": adjusted}
        print(f"  Splits: {len(splits)} listed since {EDGAR_MAX_AGE_DAYS} days ago; per-share values adjusted for "
              f"{len(adjusted)} stocks {adjusted}")

    def run_stats(self) -> dict:
        """Counts for the Step 1 metadata: how each company was built and what was dropped."""
        return {"build": self.build_stats, "stale_excluded": self.stale_excluded, "splits": self.split_stats,
                "companyfacts_failures": self.companyfacts_failures,
                "companyfacts_attempts": self.companyfacts_attempts,
                "companyfacts_failure_reasons": self.companyfacts_failure_reasons}

    def _apply_period_end(self, results: list) -> list:
        """
        Set `period_end` (the company's latest reported quarter end) on each stock and drop the
        ones whose period ended more than EDGAR_MAX_AGE_DAYS ago or has no date: 90 days of
        quarter + 90 days of the 10-K deadline. Counts per reason are kept in `stale_excluded`.
        """
        kept = []
        self.stale_excluded = {"too_old": 0, "no_period_end": 0}
        for stock in results:
            age = age_days(stock.period_end, _today())
            if age is None or age < 0:
                self.stale_excluded["no_period_end"] += 1
            elif age > EDGAR_MAX_AGE_DAYS:
                self.stale_excluded["too_old"] += 1
            else:
                kept.append(stock)
        if self.stale_excluded["too_old"] or self.stale_excluded["no_period_end"]:
            print(f"  Excluded {self.stale_excluded['too_old']} stocks with a latest quarter older than "
                  f"{EDGAR_MAX_AGE_DAYS} days and {self.stale_excluded['no_period_end']} with no period end")
        return kept

    def get_rate_limit_delay(self) -> float:
        """SEC asks for max 10 requests/second. 0.12s = ~8 req/sec (safe)."""
        return 0.12
