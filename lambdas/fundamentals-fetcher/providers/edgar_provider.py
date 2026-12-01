"""
SEC EDGAR Data Provider
========================
Free, unlimited, official US government financial data.

Single responsibility: Fetch bulk financial metrics for ALL companies
via the EDGAR Frames API (~10 requests for the entire US market).

Does NOT handle price data — that's the enrichment Lambda's job (Twelve Data).

EDGAR API docs: https://www.sec.gov/edgar/sec-api-documentation
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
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


def ttm_ending_at_latest(periods: list, rows: dict, annual, latest_end, shift_years: int = 0):
    """
    Trailing-12-month value that ends at the company's latest reported quarter, or None.

    periods: four (year, quarter) pairs, oldest first. rows: {(year, quarter): (value, end)} or
    None per missing quarter. annual: (value, end) for the fiscal year that holds the Q4 in
    `periods`. latest_end: the company's end date in the latest-quarter frame (None if unknown).
    Returns (value, source), source one of direct | derived_q4 | misaligned | missing.

    - All four quarters present: their sum.
    - Only the Q4 missing (10-K filers do not tag a standalone Q4): Q4 = annual - Q1 - Q2 - Q3.
    - Any other gap: None. The old fallback (annual + latest Q1 - prior Q1) ended at Q1 and was
      stored as the current TTM even when the latest quarter was Q2 or Q3.
    Every accepted TTM has four consecutive quarter ends, the newest within
    TTM_LATEST_END_TOLERANCE_DAYS of latest_end (shifted back a year for shift_years=1).
    """
    lo, hi = EdgarProvider.QUARTER_GAP_DAYS
    have = {p: rows.get(p) for p in periods}
    source = "direct"
    missing = [p for p in periods if have[p] is None]
    if missing:
        if len(missing) != 1 or missing[0][1] != 4 or annual is None:
            return None, "missing"
        year = missing[0][0]
        parts = [rows.get((year, q)) for q in (1, 2, 3)]
        if any(part is None for part in parts):
            return None, "missing"
        have[missing[0]] = (annual[0] - sum(part[0] for part in parts), annual[1])
        source = "derived_q4"
        chain = [part[1] for part in parts] + [annual[1]]
    else:
        chain = [have[p][1] for p in periods]
    ends = [have[p][1] for p in periods]
    for sequence in (chain, ends):
        for first, second in zip(sequence, sequence[1:]):
            gap = _days_between(first, second)
            if gap is None or not lo <= gap <= hi:
                return None, "misaligned"
    if latest_end:
        offset = _days_between(ends[-1], latest_end)
        if offset is None or abs(offset - 365 * shift_years) > EdgarProvider.TTM_LATEST_END_TOLERANCE_DAYS:
            return None, "misaligned"
    return sum(have[p][0] for p in periods), source


# Tags whose latest 10-Q/10-K period end defines "the company's latest reported quarter" in companyfacts.
FACTS_PERIOD_TAGS = ("NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "Revenues",
                     "RevenueFromContractWithCustomerExcludingAssessedTax", "InterestIncomeExpenseNet",
                     "OperatingIncomeLoss", "NetCashProvidedByUsedInOperatingActivities")
# Annual reports: 10-K (domestic), 10-KT (transition), 20-F / 40-F (foreign private issuers).
ANNUAL_FORMS = ("10-K", "10-KT", "20-F", "40-F")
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
# Contract revenue INCLUDING excise taxes is a last resort only: it overstates revenue for companies
# that collect such taxes. (All recorded 2026-12-01.)
REVENUE_SOURCES = (
    ("Revenues",),
    ("RevenuesNetOfInterestExpense",),
    ("InterestIncomeExpenseNet", "NoninterestIncome"),
    ("RevenueFromContractWithCustomerExcludingAssessedTax",),
    ("RevenueFromContractWithCustomerIncludingAssessedTax",),
)
REVENUE_LAST_RESORT = frozenset({4})      # used only when no other source has a TTM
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


def _facts_entries(facts: dict, tag: str, unit: str = "USD") -> list:
    """
    Periodic-report duration entries of one tag since 2023, one per (start, end): the latest filing
    wins. Each entry also carries `first_val`, the value as first filed, so a later restatement
    (a spin-off or discontinued operation restating prior periods) can be detected.
    """
    units = facts.get("facts", {}).get("us-gaap", {}).get(tag, {}).get("units", {}).get(unit, [])
    latest, first = {}, {}
    for u in units:
        if (u.get("form") in PERIODIC_FORMS and u.get("start") and u.get("end", "") >= "2023-01-01"
                and u.get("val") is not None):
            key = (u["start"], u["end"])
            if key not in latest or u.get("filed", "") >= latest[key].get("filed", ""):
                latest[key] = u
            if key not in first or u.get("filed", "") < first[key].get("filed", ""):
                first[key] = u
    return [{**u, "first_val": first[key]["val"]} for key, u in latest.items()]


# A prior-year figure restated after the annual report was filed means the annual and the
# year-to-date figures describe different businesses (APTV 2026: Q2 2025 revenue $5,208M as filed,
# $3,199M restated after a spin-off). The TTM is rejected when the restatement would move it by more
# than this share of the annual figure; smaller reclassifications are kept (BMRC 2026: one quarter's
# net interest income restated by $1.0M, under 1% of the year).
RESTATEMENT_TOLERANCE = 0.02


def restated_after(entry: dict, annual: dict) -> bool:
    """True when `entry` was restated in a filing made after `annual` was filed, by more than
    RESTATEMENT_TOLERANCE of the annual value."""
    first, now, year = entry.get("first_val"), entry.get("val"), annual.get("val")
    if first is None or now is None or not year:
        return False
    material = abs(now - first) / abs(year) > RESTATEMENT_TOLERANCE
    return material and entry.get("filed", "") > annual.get("filed", "")


def facts_latest_end(facts: dict):
    """Newest period end the company reported in a periodic report (income and cash-flow tags), or None."""
    ends = [u["end"] for tag in FACTS_PERIOD_TAGS for u in _facts_entries(facts, tag)]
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
    annual_now = [u for u in current if 350 <= days(u) <= 380 and u["form"] in ANNUAL_FORMS]
    if annual_now:
        return annual_now[0]["val"], None
    ytd = max(current, key=days)
    if days(ytd) < 60 or days(ytd) > 300:
        return None, None
    def gap_is(first, second, expected, tolerance):
        gap = _days_between(first, second)
        return gap is not None and abs(gap - expected) <= tolerance
    annuals = [u for u in entries if 350 <= days(u) <= 380 and u["form"] in ANNUAL_FORMS
               and gap_is(u["end"], ytd["start"], 1, 7)]
    prior = [u for u in entries if abs(days(u) - days(ytd)) <= 7 and gap_is(u["end"], ytd["end"], 365, 10)]
    if not annuals or not prior:
        return None, None
    if restated_after(prior[0], annuals[0]):
        # The annual is on the old basis, the year-to-date and prior year-to-date on the new one:
        # adding them mixes two businesses. No TTM until a 10-K on the new basis (Missing Data = FAIL).
        return None, "restated"
    return annuals[0]["val"] + ytd["val"] - prior[0]["val"], None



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


def choose_source(values: dict, largest: bool, last_resort=frozenset()):
    """From {source index: TTM}: the largest (largest=True) or the first by index, preferring sources
    outside `last_resort`. Returns (value, index) or (None, None)."""
    if not values:
        return None, None
    preferred = {i: v for i, v in values.items() if i not in last_resort} or values
    idx = max(preferred, key=lambda i: preferred[i]) if largest else min(preferred)
    return preferred[idx], idx


def source_ttm(facts: dict, sources, latest_end: str, unit: str = "USD", only=None,
               largest: bool = False, last_resort=frozenset()):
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
        parts = [ttm_from_companyfacts(facts, tag, unit, latest_end) for tag in tags]
        if all(part is not None for part in parts):
            values[idx] = sum(parts)
            if not largest:
                break
    return choose_source(values, largest, last_resort)


RESTATEMENT_CHECK_TAGS = tuple(dict.fromkeys(
    [tag for src in REVENUE_SOURCES for tag in src] + list(NET_INCOME_TAGS) + list(OPERATING_CF_TAGS)))


def restated_since_annual(facts: dict, latest_end: str) -> bool:
    """True when any revenue, net income or operating cash flow TTM would mix an annual report with
    year-to-date figures restated after it (spin-off, discontinued operation)."""
    return any(ttm_detail(_facts_entries(facts, tag), latest_end)[1] == "restated"
               for tag in RESTATEMENT_CHECK_TAGS)


def revenue_ttm(facts: dict, latest_end: str, only=None):
    """(revenue TTM, source index) by the REVENUE_SOURCES rule."""
    return source_ttm(facts, REVENUE_SOURCES, latest_end, only=only, largest=True, last_resort=REVENUE_LAST_RESORT)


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
    Fetches bulk financial data from SEC EDGAR's Frames API.

    The Frames API returns a single metric for ALL reporting companies
    in one request. We fetch ~10 metrics and join them by CIK to build
    complete fundamental profiles.
    """

    EDGAR_BASE_URL = "https://data.sec.gov/api/xbrl/frames"
    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
    TICKERS_EXCHANGE_URL = "https://www.sec.gov/files/company_tickers_exchange.json"

    # A TTM is accepted only when its four quarters end one after another (a quarter is 91 days,
    # 52/53-week calendars give 84-98) and the newest one ends within TTM_LATEST_END_TOLERANCE_DAYS
    # of the company's own latest-quarter end. The Frames API files a fiscal year under the
    # calendar year it mostly overlaps, so a non-calendar filer's CY2025 row can be a year that
    # ended 2025-07-31 (INTU, recorded); the end-date chain rejects it.
    QUARTER_GAP_DAYS = (60, 125)
    TTM_LATEST_END_TOLERANCE_DAYS = 20

    # SEC requires a User-Agent header with contact info
    HEADERS = {
        "User-Agent": "stock-screener-app bahrigokhanyilmaz@gmail.com",
        "Accept-Encoding": "gzip, deflate",
    }

    def __init__(self, fiscal_year: int = 2025, min_market_cap: float = 300_000_000, **kwargs):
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
        self._latest_quarter: str = ""            # frame name of the newest quarter with coverage
        self._latest_ends: dict[int, str] = {}    # CIK -> period end in that frame (first tag wins)
        self.stale_excluded: dict = {}            # reason -> count of stocks dropped for an old or missing period end
        self.ttm_stats: dict = {}                 # per metric: companies by TTM source (see _build_ttm)
        self.backfill_stats: dict = {}            # companyfacts recoveries by field (see backfill)
        self.off_frame_stats: dict = {}           # companies built from their own filings (see _build_from_companyfacts)
        self._ttm_tag: dict = {}                  # metric -> {cik: tag} chosen by _build_ttm
        self._frame_cache: dict = {}              # (namespace, tag, unit, frame) -> rows, one download per run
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

    def _frame_rows(self, xbrl_tag: str, unit: str, frame: str, record_latest: bool = True,
                    namespace: str = "us-gaap") -> dict:
        """
        One Frames API call: {CIK: (value, period end date)} for every company that reported it.
        Remembers each company's end date in the latest-quarter frame (`_latest_ends`); parallel
        callers pass record_latest=False and call _record_latest_ends in a fixed order instead.
        """
        cache_key = (namespace, xbrl_tag, unit, frame)
        if cache_key in self._frame_cache:
            result = self._frame_cache[cache_key]
            if record_latest:
                self._record_latest_ends(frame, result)
            return result
        url = f"{self.EDGAR_BASE_URL}/{namespace}/{xbrl_tag}/{unit}/{frame}.json"
        try:
            response = http_requests.get(url, headers=self.HEADERS, timeout=30)
            if response.status_code != 200:
                return {}
            result = {}
            for company in response.json().get("data", []):
                cik, val, end = company.get("cik"), company.get("val"), company.get("end")
                if cik is None or val is None:
                    continue
                result[cik] = (val, end)
            self._frame_cache[cache_key] = result      # a frame is downloaded once per run
            if record_latest:
                self._record_latest_ends(frame, result)
            return result
        except Exception as e:
            print(f"    Warning: Failed to fetch frame {xbrl_tag}/{frame}: {e}")
            return {}
    def _record_latest_ends(self, frame: str, rows: dict):
        if frame == self._latest_quarter:
            for cik, (_val, end) in rows.items():
                if end:
                    self._latest_ends.setdefault(cik, end)
    def _fetch_frame(self, xbrl_tag: str, unit: str, is_instant: bool, year: int = None, quarter: str = None) -> dict[int, float]:
        """
        Fetch a single metric for all companies via the Frames API.
        Args:
            xbrl_tag: The XBRL taxonomy tag (e.g., "NetIncomeLoss")
            unit: The unit (e.g., "USD" or "shares")
            is_instant: True for balance sheet items (point-in-time),
                       False for income statement items (period/duration)
            year: Fiscal year (used when quarter is None)
            quarter: Specific frame string override (e.g., "CY2026Q1", "CY2025Q4I")
                    If provided, year and is_instant are ignored.
        Returns:
            Dict mapping CIK → value for all companies that reported this metric
        """
        if quarter:
            frame = quarter
        else:
            fiscal_year = year or self._fiscal_year
            frame = f"CY{fiscal_year}Q4I" if is_instant else f"CY{fiscal_year}"
        return {cik: val for cik, (val, _end) in self._frame_rows(xbrl_tag, unit, frame).items()}
    @staticmethod
    def _quarters_ending(year: int, quarter: int) -> list:
        """The four (year, quarter) pairs ending at (year, quarter), oldest first."""
        out = []
        for _ in range(4):
            out.append((year, quarter))
            quarter -= 1
            if quarter == 0:
                quarter, year = 4, year - 1
        return out[::-1]
    def _build_ttm(self, label: str, tags: list, shift_years: int = 0, same_tag_as: str = None,
                   unit: str = "USD") -> dict:
        """
        TTM per company for one metric (tags merged, first tag wins), ending at the latest
        reported quarter (shift_years=1: one year earlier, for the YoY comparison).
        See ttm_ending_at_latest for the rules. Counts of companies with a row in the latest-quarter
        frame, by outcome, are kept in `self.ttm_stats[label]`.
        """
        periods = self._quarters_ending(self._lq_year - shift_years, self._lq_q)
        q4_year = next(y for y, q in periods if q == 4)
        wanted = {(y, q): None for y, q in periods}
        wanted.update({(q4_year, q): None for q in (1, 2, 3)})
        # Frames are large; fetch them 4 at a time (SEC allows 10 requests/second), then merge the
        # tags in fixed order so "first tag wins" does not depend on thread timing.
        frames = [f"CY{y}Q{q}" for y, q in wanted] + [f"CY{q4_year}"]
        jobs = [(tag, frame) for frame in frames for tag in tags]
        with ThreadPoolExecutor(max_workers=4) as pool:
            fetched = list(pool.map(lambda job: self._frame_rows(job[0], unit, job[1], record_latest=False), jobs))
        by_tag = {tag: {frame: {} for frame in frames} for tag in tags}
        for (tag, frame), got in zip(jobs, fetched):
            self._record_latest_ends(frame, got)
            by_tag[tag][frame] = got
        ciks = set()
        for frames_of_tag in by_tag.values():
            for got in frames_of_tag.values():
                ciks.update(got)
        result, stats = {}, {"direct": 0, "derived_q4": 0, "missing": 0, "misaligned": 0}
        for cik in ciks:
            # Prefer one tag (the first whose own quarters give a TTM). Otherwise combine the tags,
            # one row per frame with the earlier tag winning (a company may file one item under
            # different tags in its 10-K and 10-Qs). ttm_ending_at_latest checks the period chain
            # either way, so periods are never mixed.
            value, source = None, "missing"
            candidates = [(tag, by_tag[tag]) for tag in tags]
            if len(tags) > 1 and set(tags) <= COMBINABLE_TAGS:
                merged = {frame: {} for frame in frames}
                for _tag, frames_of_tag in candidates:
                    for frame, got in frames_of_tag.items():
                        if cik in got:
                            merged[frame].setdefault(cik, got[cik])
                candidates.append((COMBINED, merged))
            if same_tag_as is not None:       # prior-year TTM: the tag the current TTM used
                chosen = self._ttm_tag.get(same_tag_as, {}).get(cik)
                candidates = [c for c in candidates if c[0] == chosen]
            used = None
            for used, frames_of_tag in candidates:
                rows = {key: frames_of_tag[f"CY{key[0]}Q{key[1]}"].get(cik) for key in wanted}
                annual = frames_of_tag[f"CY{q4_year}"].get(cik)
                if annual is None and not any(rows.values()):
                    continue
                value, source = ttm_ending_at_latest(periods, rows, annual, self._latest_ends.get(cik), shift_years)
                if value is not None:
                    break
            if value is not None:
                self._ttm_tag.setdefault(label, {})[cik] = used
            if cik in self._latest_ends:      # stats describe companies with a latest-quarter row
                stats[source] += 1
            if value is not None:
                result[cik] = value
        self.ttm_stats[label] = stats
        print(f"    {label} (TTM ending at the latest quarter): {len(result)} companies "
              f"(direct {stats['direct']}, derived Q4 {stats['derived_q4']}, "
              f"no TTM {stats['missing']}, period mismatch {stats['misaligned']})")
        return result
    def _build_source_ttm(self, label: str, sources, shift_years: int = 0, unit: str = "USD",
                          same_source_as: str = None, largest: bool = False, last_resort=frozenset()) -> dict:
        """
        TTM per company from ordered `sources` (see REVENUE_SOURCES): each tag's own TTM is built once,
        then per company the first source whose tags all have a TTM wins (a multi-tag source is their
        sum). The chosen source index is kept in self._ttm_tag[label]; `same_source_as` makes a
        prior-year TTM use the source the current one used.
        """
        tags = []
        for src in sources:
            for tag in src:
                if tag not in tags:
                    tags.append(tag)
        per_tag = {tag: self._build_ttm(f"{label}:{tag}", [tag], shift_years, unit=unit) for tag in tags}
        chosen = self._ttm_tag.setdefault(label, {})
        reference = self._ttm_tag.get(same_source_as, {}) if same_source_as else None
        ciks = set()
        for rows in per_tag.values():
            ciks.update(rows)
        result, by_source = {}, [0] * len(sources)
        for cik in ciks:
            candidates = range(len(sources)) if reference is None else [reference.get(cik)]
            values = {}
            for idx in candidates:
                if idx is None:
                    continue
                parts = [per_tag[tag].get(cik) for tag in sources[idx]]
                if all(part is not None for part in parts):
                    values[idx] = sum(parts)
            value, idx = choose_source(values, largest, last_resort)
            if idx is not None:
                result[cik] = value
                chosen[cik] = idx
                by_source[idx] += 1
        self.ttm_stats[label] = {"companies": len(result),
                                 "by_source": {"+".join(src): n for src, n in zip(sources, by_source)}}
        print(f"    {label} (ordered sources): {len(result)} companies {self.ttm_stats[label]['by_source']}")
        return result

    def _fetch_all_frames(self) -> dict[str, dict[int, float]]:
        """
        Fetch all metrics from the Frames API using proper TTM for income statement items.

        All periods are computed dynamically from today's date:
        - Discovers the latest quarter with >= 4000 companies reporting
        - TTM = sum of 4 most recent quarters (with annual+Q1 fallback for sparse Q4)
        - Prior TTM = same derivation, one year earlier (for YoY growth)
        - Balance sheet = latest quarter instant + prior quarter fallback
        - Shares = CommonStockSharesOutstanding instant + WeightedAverageDiluted fallback

        No hardcoded dates — adapts automatically as new quarters become available.
        """
        print(f"  Fetching EDGAR frames for TTM calculation...")
        all_data = {}

        # =============================================
        # INCOME STATEMENT: Build TTM per company
        # =============================================
        # Dynamically determine the 4 most recent quarters based on current date.
        # Then validate which ones have adequate EDGAR coverage.
        # TTM = sum of most recent 4 quarters with data.

        # Tag lists and ordered sources are module constants (NET_INCOME_TAGS, REVENUE_SOURCES, ...), shared with companyfacts.

        # Determine latest available quarter with adequate coverage
        # by testing NetIncomeLoss frames from newest to oldest
        today = _today()
        current_year = today.year
        current_month = today.month

        # Generate candidate quarters (most recent 6, newest first)
        candidate_quarters = []
        y, q = current_year, ((current_month - 1) // 3)  # q=0 means Q1 just ended
        if q == 0:
            y -= 1
            q = 4
        for _ in range(6):
            candidate_quarters.append(f"CY{y}Q{q}")
            q -= 1
            if q == 0:
                q = 4
                y -= 1

        # Find the latest quarter with >= 4000 companies (adequate coverage)
        print(f"  Finding latest quarter with coverage (candidates: {candidate_quarters[:4]})...")
        latest_quarter = None
        for cq in candidate_quarters:
            test_data = self._fetch_frame("NetIncomeLoss", "USD", False, quarter=cq)
            count = len(test_data)
            print(f"    {cq}: {count} companies")
            time.sleep(0.1)
            if count >= 4000:
                latest_quarter = cq
                break

        if not latest_quarter:
            # Fallback: use the first candidate with any data
            latest_quarter = candidate_quarters[0]
            print(f"    Warning: no quarter with 4000+ companies, using {latest_quarter}")

        self._latest_quarter = latest_quarter
        self._latest_ends = {}

        # Build the 4 TTM quarters from the latest
        # Parse latest_quarter (e.g., "CY2026Q1") → year=2026, quarter=1
        lq_year = int(latest_quarter[2:6])
        lq_q = int(latest_quarter[7])

        self._lq_year, self._lq_q = lq_year, lq_q
        self.ttm_stats = {}
        self._ttm_tag = {}      # metric -> {cik: tag the TTM came from}; prior-year TTMs reuse it
        print(f"  TTM quarters: {[f'CY{y}Q{q}' for y, q in self._quarters_ending(lq_year, lq_q)]}")
        # Every TTM ends at the company's latest reported quarter (see _build_ttm). A company
        # whose quarters cannot be assembled for that period gets no value here; the
        # companyfacts backfill may recover it, otherwise the field stays None (Missing Data = FAIL).
        all_data["net_income"] = self._build_ttm("net_income", NET_INCOME_TAGS)
        all_data["revenue"] = self._build_source_ttm("revenue", REVENUE_SOURCES, largest=True,
                                                     last_resort=REVENUE_LAST_RESORT)
        all_data["eps_reported"] = self._build_source_ttm("eps_reported", EPS_SOURCES, unit="USD-per-shares")
        all_data["interest_expense"] = self._build_ttm("interest_expense", INTEREST_EXPENSE_TAGS)
        all_data["capex"] = self._build_ttm("capex", CAPEX_TAGS)
        all_data["operating_income"] = self._build_ttm("operating_income", OPERATING_INCOME_TAGS)
        all_data["operating_cash_flow"] = self._build_ttm("operating_cash_flow", OPERATING_CF_TAGS)
        # Prior TTM for YoY growth: the same derivation, one year earlier
        all_data["prev_revenue"] = self._build_source_ttm("prev_revenue", REVENUE_SOURCES, shift_years=1,
                                                          same_source_as="revenue")
        for metric_name, xbrl_tags in [("net_income", NET_INCOME_TAGS),
                                        ("operating_income", OPERATING_INCOME_TAGS)]:
            all_data[f"prev_{metric_name}"] = self._build_ttm(f"prev_{metric_name}", xbrl_tags, shift_years=1,
                                                              same_tag_as=metric_name)
        # =============================================
        # BALANCE SHEET: latest quarter instant only. A prior-quarter balance sheet is never used
        # in its place: ratios would combine a balance sheet a quarter older than the TTM.
        # =============================================
        # Instant frames use "I" suffix (e.g., CY2026Q1I)
        balance_primary = f"{latest_quarter}I"
        balance_metrics = {
            "stockholders_equity": ("StockholdersEquity", "USD"),
            "liabilities": ("Liabilities", "USD"),
            "assets_current": ("AssetsCurrent", "USD"),
            "liabilities_current": ("LiabilitiesCurrent", "USD"),
            "shares_outstanding": ("CommonStockSharesOutstanding", "shares"),
            "inventory": ("InventoryNet", "USD"),
            "cash": ("CashAndCashEquivalentsAtCarryingValue", "USD"),
        }
        for metric_name, (xbrl_tag, unit) in balance_metrics.items():
            frame_data = self._fetch_frame(xbrl_tag, unit, False, quarter=balance_primary)
            all_data[metric_name] = frame_data
            print(f"    {metric_name} ({balance_primary}): {len(frame_data)} companies")
            time.sleep(0.1)
        # Stockholders equity fallback: companies with consolidated subsidiaries
        # report StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest
        # instead of plain StockholdersEquity
        equity_data = all_data.get("stockholders_equity", {})
        equity_alt_tag = "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest"
        for cik, val in self._fetch_frame(equity_alt_tag, "USD", False, quarter=balance_primary).items():
            if cik not in equity_data:
                equity_data[cik] = val
        time.sleep(0.1)
        all_data["stockholders_equity"] = equity_data
        print(f"    stockholders_equity (with NCI fallback): {len(equity_data)} companies")
        # Shares fallback when no CommonStockSharesOutstanding: BASIC weighted-average shares first,
        # then diluted. Net income here is the parent's share (NetIncomeLoss), and basic shares are the
        # parent's shares. Diluted shares of an Up-C count the insiders' units as if converted: FLOC
        # (2026-12-01) basic 44.4M vs diluted 91.4M, so EPS came out $0.63 vs $1.32 public (Google, FMP).
        # Order: balance-sheet count, the cover-page count (dei, the same source shares_at uses), basic,
        # then diluted weighted average. A count under MIN_SHARES is a scaling error in the filing (NPK
        # tags basic weighted shares in thousands: 7,168 vs cover page 7,138,094) and is never used.
        shares_data = {c: v for c, v in all_data.get("shares_outstanding", {}).items() if v and v >= MIN_SHARES}
        added = {}
        cover = self._frame_rows("EntityCommonStockSharesOutstanding", "shares", f"{latest_quarter}I",
                                 record_latest=False, namespace="dei")
        time.sleep(0.1)
        sources = [("dei:EntityCommonStockSharesOutstanding", {c: v for c, (v, _e) in cover.items()})]
        for tag in ("WeightedAverageNumberOfSharesOutstandingBasic", "WeightedAverageNumberOfDilutedSharesOutstanding"):
            sources.append((tag, self._fetch_frame(tag, "shares", False, quarter=latest_quarter)))
            time.sleep(0.1)
        for tag, fallback in sources:
            added[tag] = 0
            for cik, val in fallback.items():
                if cik not in shares_data and val and val >= MIN_SHARES:
                    shares_data[cik] = val
                    added[tag] += 1
        all_data["shares_outstanding"] = shares_data
        print(f"    shares_outstanding (+ basic, then diluted fallback): {added} = {len(shares_data)} total")

        return all_data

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
        Fetch fundamentals for multiple stocks using the bulk Frames API.

        This is the efficient path — ~10 API calls regardless of how many
        stocks are in the list. We fetch all metrics in bulk, then filter
        to only the requested symbols.
        """
        self._load_ticker_mapping()

        # Fetch all metrics in bulk (~10 requests for entire market)
        all_frames = self._fetch_all_frames()

        # Build CIK set for requested symbols
        requested_ciks = {}
        for symbol in symbols:
            cik = self._ticker_to_cik.get(symbol)
            if cik:
                requested_ciks[cik] = symbol

        # Assemble per-company fundamentals. A company with no row in the latest-quarter frame
        # (its latest quarter is a fiscal Q4 filed in a 10-K, SEC filed it under an earlier calendar
        # quarter, or it files a 20-F/40-F) is built from its own filings instead, so its values end
        # at its real latest period and never mix periods from the bulk frames.
        results, off_frame = [], []
        for cik, symbol in requested_ciks.items():
            if cik not in self._latest_ends:
                off_frame.append((symbol, cik))
                continue
            stock = self._assemble(symbol, cik, {key: rows.get(cik) for key, rows in all_frames.items()})
            if stock is not None:
                results.append(stock)
            else:
                off_frame.append((symbol, cik))   # in the latest frame for another metric only

        print(f"  Built fundamentals for {len(results)}/{len(symbols)} stocks")

        # Backfill stocks with missing metrics from non-standard fiscal years
        self._backfill_missing_from_companyfacts(results)
        results.extend(self._build_from_companyfacts(off_frame))
        if requested_ciks and len(results) < self.MIN_BUILT_SHARE * len(requested_ciks):
            raise ProviderError(f"Step 1 built {len(results)} of {len(requested_ciks)} companies "
                                f"(floor {self.MIN_BUILT_SHARE:.0%}); companyfacts failures: {self.companyfacts_failures}")
        # Every stock carries the end date of its latest quarter; fundamentals older than
        # EDGAR_MAX_AGE_DAYS (or undated) are not passed on as current.
        results = self._apply_period_end(results)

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
        Build companies that have no row in the latest-quarter frame from their own filings: every
        value ends at the company's latest periodic report (facts_latest_end), so a fiscal-Q4 10-K,
        a quarter SEC filed under an earlier calendar frame, or a 20-F/40-F is used as it is.
        `period_end` is that date; _apply_period_end then drops it if it is too old.
        """
        self.off_frame_stats = {"needed": len(pairs), "built": 0, "no_facts": 0, "no_period": 0,
                                "no_core_values": 0, "error": 0}
        if not pairs:
            return []
        print(f"  Off-frame build: {len(pairs)} companies from their own filings (companyfacts)...")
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
            return "built", stock

        built = []
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = {pool.submit(build, pair): pair for pair in pairs}
            for future in as_completed(futures):
                try:
                    outcome, stock = future.result()
                except ProviderError:
                    raise                                  # SEC outage (circuit breaker): fail the run
                except Exception as e:                     # one odd filing: counted; the floor catches a systemic bug
                    print(f"    off-frame build error {futures[future][0]} (CIK {futures[future][1]}): {type(e).__name__}: {e}")
                    outcome, stock = "error", None
                with lock:
                    self.off_frame_stats[outcome] += 1
                if stock is not None:
                    built.append(stock)
        built.sort(key=lambda st: st.symbol)
        print(f"  Off-frame build: {self.off_frame_stats}")
        return built

    def _assemble(self, symbol: str, cik: int, v: dict):
        """
        One company's StockFundamentals from raw TTM, balance-sheet and share values (keys as in
        _fetch_all_frames). Both sources use it: the bulk frames and the company's own filings
        (companyfacts), so ratios are computed one way. None when net income and equity are both missing.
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
        revenue_per_share = revenue / shares if revenue and shares and shares > 0 else None
        eps, eps_basis = pick_eps(v.get("eps_reported"), computed_eps, net_income, revenue_per_share)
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
        # row of 0 is a reported zero and is used. Companyfacts recovers the rest (see backfill).
        fcf_per_share = None
        if operating_cf is not None and capex is not None and shares and shares > 0:
            fcf = operating_cf - capex  # capex is positive in EDGAR
            fcf_per_share = fcf / shares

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
        # The share count every per-share value of this record was divided by; the companyfacts
        # backfill reuses it so one record never mixes share counts (not serialized: not a field).
        stock._shares = shares if shares and shares > 0 else None
        return stock

    # A run that builds fewer than this share of its universe failed somewhere (SEC errors, a parsing
    # change); it raises instead of passing a partial market on. 4,397 of 4,663 (94%) on 2026-12-01.
    # Counted before the 180-day drop (those drops are legitimate). It also applies to a `universe`
    # override passed to the handler; the single-stock get_fundamentals has no floor.
    MIN_BUILT_SHARE = 0.85

    def run_stats(self) -> dict:
        """Counts for the Step 1 metadata: where each company's data came from and what was dropped."""
        return {"off_frame": self.off_frame_stats, "backfill": self.backfill_stats,
                "stale_excluded": self.stale_excluded, "ttm": self.ttm_stats,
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
            if getattr(stock, "period_end", None) is None:
                stock.period_end = self._latest_ends.get(self._ticker_to_cik.get(stock.symbol))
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

    @staticmethod
    def _needs_icr(stock) -> bool:
        de = getattr(stock, 'debt_to_equity', None)
        return de is not None and de > 1.0 and getattr(stock, 'interest_coverage_ratio', None) is None
    def _backfill_missing_from_companyfacts(self, results: list) -> list:
        """
        Backfill stocks with missing critical metrics using per-company companyfacts API.

        The Frames API uses calendar-year quarters (CYxxQx) which misses companies
        with non-standard fiscal years (e.g., EZPW ends Sept 30). For these, we
        fetch their individual companyfacts JSON and compute TTM from their actual
        fiscal quarters.

        Rate limited to 10 req/sec (SEC limit) using ThreadPoolExecutor + pacer.
        Every recovered value ends at the company's latest reported quarter (ttm_from_companyfacts);
        otherwise the field stays None. With the frame TTM no longer filled by the stale Q1 fallback,
        about 4,100 stocks need this on 2026-11-22 (almost all for operating cash flow), 460 s or more.
        """
        from concurrent.futures import as_completed
        import threading

        COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"

        # Every frames-built company is read once from its own filings: the frames carry no filing
        # dates, so a restatement (spin-off, discontinued operation) is only visible here, and the
        # same read fills metrics the frames could not give.
        needs_backfill = [(stock, self._ticker_to_cik[stock.symbol]) for stock in results
                          if self._ticker_to_cik.get(stock.symbol)]
        if not needs_backfill:
            print(f"  Backfill: No stocks need companyfacts backfill")
            return results

        print(f"  Backfill: {len(needs_backfill)} stocks need companyfacts data...")
        self.backfill_stats = {"needed": len(needs_backfill), "fcf_per_share": 0, "operating_margin": 0,
                               "eps": 0, "revenue_per_share": 0, "interest_coverage_ratio": 0,
                               "restated_rebuilt": 0}
        stats_lock = threading.Lock()
        def recovered(field: str):
            with stats_lock:
                self.backfill_stats[field] += 1

        rate_limited_fetch = self._fetch_companyfacts

        def backfill_stock(stock_cik_pair):
            """Fetch and compute missing metrics for one stock."""
            stock, cik = stock_cik_pair
            facts = rate_limited_fetch(cik)
            if not facts:
                return

            # Recency check: skip stocks whose most recent filing is older than 180 days
            facts_end = facts_latest_end(facts)
            if not facts_end:
                return
            try:
                if (_today() - date.fromisoformat(facts_end)).days > 180:
                    return  # Data too stale
            except ValueError:
                return
            # Every recovered value must end at the same quarter as the bulk Frames data.
            latest_end = self._latest_ends.get(cik) or facts_end
            if getattr(stock, "period_end", None) is None:
                stock.period_end = latest_end
            if restated_since_annual(facts, latest_end):
                # The frame TTMs combine an annual on the old basis with restated quarters: rebuild
                # every value from the company's own filings (restated TTMs become None).
                rebuilt = self._assemble(stock.symbol, cik, values_from_companyfacts(facts, latest_end))
                for name in StockFundamentals.__dataclass_fields__:
                    if name not in ("symbol", "company_name", "period_end"):
                        setattr(stock, name, getattr(rebuilt, name) if rebuilt is not None else None)
                stock._shares = getattr(rebuilt, "_shares", None)
                recovered("restated_rebuilt")
                return
            # Shares: the count this record's other per-share values were divided by; else the count
            # dated at the latest period. The old "newest CommonStockSharesOutstanding at any date" gave
            # DUOL one share class (16.65M of 49.84M), so its FCF per share was 3x FMP's (2026-12-01).
            shares = getattr(stock, "_shares", None) or shares_at(facts, latest_end)
            if not shares or shares <= 0:
                return

            # Backfill operating cash flow → FCF
            if getattr(stock, 'fcf_per_share', None) is None:
                ocf = first_ttm(facts, OPERATING_CF_TAGS, latest_end)
                capex = first_ttm(facts, CAPEX_TAGS, latest_end)
                if ocf is not None and capex is not None:   # no capex tag: FCF stays None, never ocf - 0
                    fcf = ocf - capex
                    stock.fcf_per_share = round(fcf / shares, 4)
                    recovered("fcf_per_share")

            # Backfill operating income → operating margin
            if getattr(stock, 'operating_margin', None) is None:
                op_income = first_ttm(facts, OPERATING_INCOME_TAGS, latest_end)
                revenue = revenue_ttm(facts, latest_end)[0]
                if op_income is not None and revenue and revenue > 0:
                    stock.operating_margin = round(op_income / revenue, 4)
                    recovered("operating_margin")

            # Backfill interest coverage (operating income / interest expense) for stocks whose D/E > 1.0
            if self._needs_icr(stock):
                op_income = first_ttm(facts, OPERATING_INCOME_TAGS, latest_end)
                interest = first_ttm(facts, INTEREST_EXPENSE_TAGS, latest_end)
                if op_income and interest and interest > 0:
                    stock.interest_coverage_ratio = op_income / interest
                    recovered("interest_coverage_ratio")
            # Backfill net income → EPS
            if getattr(stock, 'eps', None) is None:
                net_income = first_ttm(facts, NET_INCOME_TAGS, latest_end)
                reported = source_ttm(facts, EPS_SOURCES, latest_end, unit="USD/shares")[0]
                revenue = revenue_ttm(facts, latest_end)[0]
                eps, basis = pick_eps(reported, net_income / shares if net_income is not None else None,
                                      net_income, revenue / shares if revenue else None)
                if eps is not None:
                    stock.eps = round(eps, 4)
                    stock.eps_basis = basis
                    recovered("eps")

            # Backfill revenue → revenue_per_share
            if getattr(stock, 'revenue_per_share', None) is None:
                revenue = revenue_ttm(facts, latest_end)[0]
                if revenue is not None and shares > 0:
                    stock.revenue_per_share = round(revenue / shares, 4)
                    recovered("revenue_per_share")

        # Execute backfill with 8 threads (stays under 10 req/sec with rate limiter)
        backfilled = 0
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = {executor.submit(backfill_stock, pair): pair for pair in needs_backfill}
            for future in as_completed(futures):
                try:
                    future.result()
                    stock = futures[future][0]
                    if getattr(stock, 'fcf_per_share', None) is not None:
                        backfilled += 1
                except ProviderError:
                    raise                                  # SEC outage (circuit breaker): fail the run
                except Exception as e:                     # one odd filing: counted, the stock keeps its frame values
                    print(f"    backfill error {futures[future][0].symbol}: {type(e).__name__}: {e}")
                    with stats_lock:
                        self.backfill_stats["error"] = self.backfill_stats.get("error", 0) + 1

        print(f"  Backfill complete: {backfilled}/{len(needs_backfill)} stocks got FCF data; "
              f"recovered from companyfacts: {self.backfill_stats}")
        return results

    def get_rate_limit_delay(self) -> float:
        """SEC asks for max 10 requests/second. 0.12s = ~8 req/sec (safe)."""
        return 0.12
