"""
SEC EDGAR Data Provider
========================
Free, unlimited, official US government financial data.

Single responsibility: Fetch bulk financial metrics for ALL companies
via the EDGAR Frames API (~10 requests for the entire US market).

Does NOT handle price data — that's the enrichment Lambda's job (Twelve Data).

EDGAR API docs: https://www.sec.gov/edgar/sec-api-documentation
"""

import time
from concurrent.futures import ThreadPoolExecutor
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
FACTS_PERIOD_TAGS = ("NetIncomeLoss", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                     "OperatingIncomeLoss", "NetCashProvidedByUsedInOperatingActivities")


def _facts_entries(facts: dict, tag: str, unit: str = "USD") -> list:
    """10-K/10-Q duration entries of one tag since 2023, one per (start, end): the latest filing wins."""
    units = facts.get("facts", {}).get("us-gaap", {}).get(tag, {}).get("units", {}).get(unit, [])
    latest = {}
    for u in units:
        if (u.get("form") in ("10-K", "10-Q") and u.get("start") and u.get("end", "") >= "2023-01-01"
                and u.get("val") is not None):
            key = (u["start"], u["end"])
            if key not in latest or u.get("filed", "") >= latest[key].get("filed", ""):
                latest[key] = u
    return list(latest.values())


def facts_latest_end(facts: dict):
    """Newest period end the company reported in a 10-Q or 10-K (income and cash-flow tags), or None."""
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
    entries = _facts_entries(facts, tag, unit)
    def days(u):
        return _days_between(u["start"], u["end"])
    current = [u for u in entries if abs(_days_between(u["end"], latest_end) or 0) <= 7 and days(u)]
    if not current:
        return None
    annual_now = [u for u in current if 350 <= days(u) <= 380 and u["form"] == "10-K"]
    if annual_now:
        return annual_now[0]["val"]
    ytd = max(current, key=days)
    if days(ytd) < 60 or days(ytd) > 300:
        return None
    annuals = [u for u in entries if 350 <= days(u) <= 380 and u["form"] == "10-K"
               and abs(_days_between(u["end"], ytd["start"]) - 1) <= 7]
    prior = [u for u in entries if abs(days(u) - days(ytd)) <= 7
             and abs(_days_between(u["end"], ytd["end"]) - 365) <= 10]
    if not annuals or not prior:
        return None
    return annuals[0]["val"] + ytd["val"] - prior[0]["val"]


class EdgarProvider(DataProvider):
    """
    Fetches bulk financial data from SEC EDGAR's Frames API.

    The Frames API returns a single metric for ALL reporting companies
    in one request. We fetch ~10 metrics and join them by CIK to build
    complete fundamental profiles.
    """

    EDGAR_BASE_URL = "https://data.sec.gov/api/xbrl/frames"
    TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"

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

    # Metrics we fetch from the Frames API
    # Format: (XBRL tag, unit, is_instant)
    # Duration (income statement): CY{year}
    # Instant (balance sheet): CY{year}Q4I
    FRAME_METRICS = {
        "net_income": ("NetIncomeLoss", "USD", False),
        "revenue": ("RevenueFromContractWithCustomerExcludingAssessedTax", "USD", False),
        "operating_income": ("OperatingIncomeLoss", "USD", False),
        "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities", "USD", False),
        "capex": ("PaymentsToAcquirePropertyPlantAndEquipment", "USD", False),
        "stockholders_equity": ("StockholdersEquity", "USD", True),
        "long_term_debt": ("LongTermDebt", "USD", True),
        "assets_current": ("AssetsCurrent", "USD", True),
        "liabilities_current": ("LiabilitiesCurrent", "USD", True),
        "shares_outstanding": ("CommonStockSharesOutstanding", "shares", True),
        "inventory": ("InventoryNet", "USD", True),
        "cash": ("CashAndCashEquivalentsAtCarryingValue", "USD", True),
    }

    # Alternative revenue tags (companies use different XBRL tags)
    REVENUE_ALTERNATIVES = [
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "SalesRevenueNet",
    ]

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
            self._cik_to_ticker[cik] = ticker
            self._cik_to_company[cik] = title

        print(f"  Loaded {len(self._ticker_to_cik)} ticker mappings")

    def _frame_rows(self, xbrl_tag: str, unit: str, frame: str, record_latest: bool = True) -> dict:
        """
        One Frames API call: {CIK: (value, period end date)} for every company that reported it.
        Remembers each company's end date in the latest-quarter frame (`_latest_ends`); parallel
        callers pass record_latest=False and call _record_latest_ends in a fixed order instead.
        """
        url = f"{self.EDGAR_BASE_URL}/us-gaap/{xbrl_tag}/{unit}/{frame}.json"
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
    def _build_ttm(self, label: str, tags: list, shift_years: int = 0) -> dict:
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
            fetched = list(pool.map(lambda job: self._frame_rows(job[0], "USD", job[1], record_latest=False), jobs))
        by_frame = {frame: {} for frame in frames}
        for (tag, frame), got in zip(jobs, fetched):
            self._record_latest_ends(frame, got)
            for cik, row in got.items():
                by_frame[frame].setdefault(cik, row)
        rows = {key: by_frame[f"CY{key[0]}Q{key[1]}"] for key in wanted}
        annual = by_frame[f"CY{q4_year}"]
        ciks = set(annual)
        for merged in rows.values():
            ciks.update(merged)
        result, stats = {}, {"direct": 0, "derived_q4": 0, "missing": 0, "misaligned": 0}
        for cik in ciks:
            value, source = ttm_ending_at_latest(
                periods, {key: rows[key].get(cik) for key in rows}, annual.get(cik),
                self._latest_ends.get(cik), shift_years)
            if cik in self._latest_ends:      # stats describe companies with a latest-quarter row
                stats[source] += 1
            if value is not None:
                result[cik] = value
        self.ttm_stats[label] = stats
        print(f"    {label} (TTM ending at the latest quarter): {len(result)} companies "
              f"(direct {stats['direct']}, derived Q4 {stats['derived_q4']}, "
              f"no TTM {stats['missing']}, period mismatch {stats['misaligned']})")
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

        income_tags = {
            "net_income": "NetIncomeLoss",
        }

        # Operating income needs multi-tag merge
        # Some companies don't report OperatingIncomeLoss but report pre-tax income
        OPERATING_INCOME_TAGS = [
            "OperatingIncomeLoss",  # Primary: true operating income
            "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
            # Fallback: pre-tax income (includes non-operating items but covers 90% of gap)
        ]

        # Operating cash flow needs multi-tag merge
        # Companies with discontinued operations only report the ContinuingOperations variant
        OPERATING_CF_TAGS = [
            "NetCashProvidedByUsedInOperatingActivities",  # Primary (most common)
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            # Fallback: continuing operations variant
        ]

        # Capex needs multi-tag merge (like revenue and interest expense)
        # Financial/service companies use PaymentsToAcquireProductiveAssets instead of PP&E
        CAPEX_TAGS = [
            "PaymentsToAcquirePropertyPlantAndEquipment",  # Most common (mfg, tech)
            "PaymentsToAcquireProductiveAssets",            # Financial/service companies (EZPW, etc.)
        ]

        # Interest expense needs multi-tag merge (like revenue)
        INTEREST_EXPENSE_TAGS = [
            "InterestExpense",          # Total interest (most comprehensive)
            "InterestAndDebtExpense",   # Same concept, alternative name
            "InterestPaidNet",          # Cash-basis equivalent (acceptable proxy)
        ]

        # Revenue needs multiple tags merged — handled separately below
        REVENUE_TAGS_FOR_TTM = [
            "RevenueFromContractWithCustomerExcludingAssessedTax",
            "Revenues",
            "RevenueFromContractWithCustomerIncludingAssessedTax",
            # Retailers/telecom that include sales tax in top-line revenue
        ]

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
        print(f"  TTM quarters: {[f'CY{y}Q{q}' for y, q in self._quarters_ending(lq_year, lq_q)]}")
        # Every TTM ends at the company's latest reported quarter (see _build_ttm). A company
        # whose quarters cannot be assembled for that period gets no value here; the
        # companyfacts backfill may recover it, otherwise the field stays None (Missing Data = FAIL).
        all_data["net_income"] = self._build_ttm("net_income", ["NetIncomeLoss"])
        all_data["revenue"] = self._build_ttm("revenue", REVENUE_TAGS_FOR_TTM)
        all_data["interest_expense"] = self._build_ttm("interest_expense", INTEREST_EXPENSE_TAGS)
        all_data["capex"] = self._build_ttm("capex", CAPEX_TAGS)
        all_data["operating_income"] = self._build_ttm("operating_income", OPERATING_INCOME_TAGS)
        all_data["operating_cash_flow"] = self._build_ttm("operating_cash_flow", OPERATING_CF_TAGS)
        # Prior TTM for YoY growth: the same derivation, one year earlier
        for metric_name, xbrl_tags in [("net_income", ["NetIncomeLoss"]),
                                        ("revenue", REVENUE_TAGS_FOR_TTM),
                                        ("operating_income", OPERATING_INCOME_TAGS)]:
            all_data[f"prev_{metric_name}"] = self._build_ttm(f"prev_{metric_name}", xbrl_tags, shift_years=1)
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
        # Shares fallback: many companies report diluted weighted average shares
        # (a duration metric) instead of CommonStockSharesOutstanding (instant).
        shares_data = all_data.get("shares_outstanding", {})
        diluted_shares = self._fetch_frame(
            "WeightedAverageNumberOfDilutedSharesOutstanding", "shares", False, quarter=latest_quarter
        )
        time.sleep(0.1)
        added_shares = 0
        for cik, val in diluted_shares.items():
            if cik not in shares_data:
                shares_data[cik] = val
                added_shares += 1
        all_data["shares_outstanding"] = shares_data
        print(f"    shares_outstanding (+ diluted fallback): +{added_shares} = {len(shares_data)} total")

        return all_data

    def get_stock_universe(self) -> list[str]:
        """
        Return all tickers that have financial data in EDGAR.

        Discovers the latest quarter with adequate coverage dynamically,
        then returns all companies that reported Net Income in that quarter.
        """
        self._load_ticker_mapping()

        # Determine latest quarter with coverage (same logic as _fetch_all_frames)
        today = _today()
        y, q = today.year, ((today.month - 1) // 3)
        if q == 0:
            y -= 1
            q = 4
        # Try up to 4 candidates
        latest_q = None
        for _ in range(4):
            candidate = f"CY{y}Q{q}"
            test_data = self._fetch_frame("NetIncomeLoss", "USD", False, quarter=candidate)
            if len(test_data) >= 4000:
                latest_q = candidate
                break
            q -= 1
            if q == 0:
                q = 4
                y -= 1
            import time as _time
            _time.sleep(0.1)

        if not latest_q:
            latest_q = f"CY{today.year}Q{max(1, (today.month - 1) // 3)}"

        # Fetch net income frame to identify universe
        net_income_data = self._fetch_frame("NetIncomeLoss", "USD", False, quarter=latest_q)

        # Map CIKs back to tickers
        symbols = []
        for cik in net_income_data:
            ticker = self._cik_to_ticker.get(cik)
            if ticker:
                symbols.append(ticker)

        print(f"  Universe: {len(symbols)} stocks with {latest_q} data")
        return sorted(symbols)

    def get_fundamentals(self, symbol: str) -> Optional[StockFundamentals]:
        """
        Get fundamentals for a single stock.

        Note: This is less efficient than get_fundamentals_batch() because
        EDGAR's Frames API is designed for bulk retrieval. For single stocks,
        we'd need to use the per-company endpoint (companyfacts).

        For the pipeline, always prefer get_fundamentals_batch().
        """
        self._load_ticker_mapping()
        cik = self._ticker_to_cik.get(symbol)
        if not cik:
            return None

        # For single stock, fetch from companyfacts endpoint
        cik_padded = str(cik).zfill(10)
        url = f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik_padded}.json"

        try:
            response = http_requests.get(url, headers=self.HEADERS, timeout=30)
            if response.status_code != 200:
                return None

            facts = response.json()
            us_gaap = facts.get("facts", {}).get("us-gaap", {})

            # Extract latest annual values
            def get_latest_annual(tag, unit="USD"):
                if tag not in us_gaap:
                    return None
                values = us_gaap[tag].get("units", {}).get(unit, [])
                annual = [v for v in values if v.get("form") == "10-K"]
                return annual[-1]["val"] if annual else None

            net_income = get_latest_annual("NetIncomeLoss")
            equity = get_latest_annual("StockholdersEquity")
            debt = get_latest_annual("LongTermDebt")
            assets_current = get_latest_annual("AssetsCurrent")
            liabilities_current = get_latest_annual("LiabilitiesCurrent")
            shares = get_latest_annual("CommonStockSharesOutstanding", "shares")
            operating_income = get_latest_annual("OperatingIncomeLoss")
            inventory = get_latest_annual("InventoryNet")

            # Try multiple revenue tags
            revenue = None
            for rev_tag in self.REVENUE_ALTERNATIVES:
                revenue = get_latest_annual(rev_tag)
                if revenue:
                    break

            # Calculate ratios
            eps = net_income / shares if net_income and shares and shares > 0 else None
            debt_to_equity = debt / equity if debt and equity and equity > 0 else None
            current_ratio = assets_current / liabilities_current if assets_current and liabilities_current and liabilities_current > 0 else None
            quick_ratio = ((assets_current or 0) - (inventory or 0)) / liabilities_current if assets_current and liabilities_current and liabilities_current > 0 else None
            operating_margin = operating_income / revenue if operating_income and revenue and revenue > 0 else None
            net_margin = net_income / revenue if net_income and revenue and revenue > 0 else None

            return StockFundamentals(
                symbol=symbol,
                company_name=self._cik_to_company.get(cik, ""),
                sector="",  # EDGAR doesn't provide sector (we'd add from NASDAQ file)
                industry="",
                market_cap=None,  # Needs price data (separate source)
                price=None,  # Needs price data
                exchange="",
                pe_ratio=None,  # Needs price / EPS
                forward_pe=None,
                peg_ratio=None,  # Needs growth + PE
                price_to_fcf=None,  # Needs price
                price_to_book=None,
                price_to_sales=None,
                ev_to_ebitda=None,
                debt_to_equity=debt_to_equity,
                quick_ratio=quick_ratio,
                current_ratio=current_ratio,
                operating_margin=operating_margin,
                net_profit_margin=net_margin,
                gross_margin=None,
                return_on_equity=net_income / equity if net_income and equity and equity > 0 else None,
                eps_growth_yoy=None,  # Needs prior year comparison
                revenue_growth_yoy=None,
                operating_income_growth_yoy=None,
                revenue_growth_qoq=None,
                earnings_growth_qoq=None,
                estimated_lt_growth=None,
                analyst_recommendation=None,
                analyst_target_price=None,
                target_price_upside=None,
                institutional_ownership=None,
                institutional_transactions=None,
                eps=eps,
                revenue_per_share=revenue / shares if revenue and shares and shares > 0 else None,
                fcf_per_share=None,
                dividend_yield=None,
                payout_ratio=None,
            )

        except Exception as e:
            print(f"  Warning: EDGAR error for {symbol}: {e}")
            return None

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

        # Assemble per-company fundamentals
        results = []
        for cik, symbol in requested_ciks.items():
            net_income = all_frames.get("net_income", {}).get(cik)
            revenue = all_frames.get("revenue", {}).get(cik)
            operating_income = all_frames.get("operating_income", {}).get(cik)
            operating_cf = all_frames.get("operating_cash_flow", {}).get(cik)
            capex = all_frames.get("capex", {}).get(cik)
            equity = all_frames.get("stockholders_equity", {}).get(cik)
            liabilities = all_frames.get("liabilities", {}).get(cik)
            assets_current = all_frames.get("assets_current", {}).get(cik)
            liabilities_current = all_frames.get("liabilities_current", {}).get(cik)
            shares = all_frames.get("shares_outstanding", {}).get(cik)
            inventory = all_frames.get("inventory", {}).get(cik)
            interest_expense = all_frames.get("interest_expense", {}).get(cik)

            # Prior year data for growth calculations
            prev_net_income = all_frames.get("prev_net_income", {}).get(cik)
            prev_revenue = all_frames.get("prev_revenue", {}).get(cik)

            # Need at least net income and equity to be useful
            if net_income is None and equity is None:
                continue

            # Calculate ratios
            eps = net_income / shares if net_income and shares and shares > 0 else None
            # D/E: (Total Liabilities - Current Liabilities) / Equity
            # Uses broadest tags (4,800+ coverage) instead of specific LongTermDebt (1,600)
            noncurrent_liabilities = None
            if liabilities is not None and liabilities_current is not None:
                noncurrent_liabilities = liabilities - liabilities_current
            debt_to_equity = noncurrent_liabilities / equity if noncurrent_liabilities is not None and equity and equity > 0 else None
            current_ratio = assets_current / liabilities_current if assets_current and liabilities_current and liabilities_current > 0 else None
            quick_ratio = ((assets_current or 0) - (inventory or 0)) / liabilities_current if assets_current and liabilities_current and liabilities_current > 0 else None
            operating_margin = operating_income / revenue if operating_income and revenue and revenue > 0 else None
            net_margin = net_income / revenue if net_income and revenue and revenue > 0 else None
            roe = net_income / equity if net_income and equity and equity > 0 else None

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
            prev_operating_income = all_frames.get("prev_operating_income", {}).get(cik)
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
            if operating_income and interest_expense and interest_expense > 0:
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
                revenue_per_share=revenue / shares if revenue and shares and shares > 0 else None,
                fcf_per_share=fcf_per_share,
                dividend_yield=None,
                payout_ratio=None,
            )
            results.append(stock)

        print(f"  Built fundamentals for {len(results)}/{len(symbols)} stocks")

        # Backfill stocks with missing metrics from non-standard fiscal years
        self._backfill_missing_from_companyfacts(results)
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

        # Identify stocks needing backfill (missing key income/cash flow metrics)
        needs_backfill = []
        for stock in results:
            cik = self._ticker_to_cik.get(stock.symbol)
            if not cik:
                continue
            # Only backfill if we have shares (needed for per-share calc) but missing key metrics
            if getattr(stock, 'eps', None) is not None:
                # Has EPS, so has shares+net_income. Check if FCF or operating margin missing
                needs = getattr(stock, 'fcf_per_share', None) is None or getattr(stock, 'operating_margin', None) is None
            else:
                # Has balance sheet but missing income metrics entirely
                needs = getattr(stock, 'quick_ratio', None) is not None
            # The interest-coverage override only matters when D/E fails (> 1.0)
            needs = needs or self._needs_icr(stock)
            if needs:
                needs_backfill.append((stock, cik))
        if not needs_backfill:
            print(f"  Backfill: No stocks need companyfacts backfill")
            return results

        print(f"  Backfill: {len(needs_backfill)} stocks need companyfacts data...")
        self.backfill_stats = {"needed": len(needs_backfill), "fcf_per_share": 0, "operating_margin": 0,
                               "eps": 0, "revenue_per_share": 0, "interest_coverage_ratio": 0}
        stats_lock = threading.Lock()
        def recovered(field: str):
            with stats_lock:
                self.backfill_stats[field] += 1

        # Rate limiter: max 10 requests per second
        rate_lock = threading.Lock()
        request_times: list[float] = []

        def rate_limited_fetch(cik: int) -> dict:
            """Fetch companyfacts with rate limiting."""
            with rate_lock:
                now = time.time()
                # Remove timestamps older than 1 second
                while request_times and now - request_times[0] > 1.0:
                    request_times.pop(0)
                # If at limit, wait
                if len(request_times) >= 9:  # Leave 1 slot margin
                    sleep_time = 1.0 - (now - request_times[0])
                    if sleep_time > 0:
                        time.sleep(sleep_time)
                request_times.append(time.time())

            url = COMPANYFACTS_URL.format(cik=cik)
            try:
                resp = http_requests.get(url, headers=self.HEADERS, timeout=15)
                if resp.status_code == 200:
                    return resp.json()
            except Exception:
                pass
            return {}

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
            def compute_ttm_from_facts(facts_: dict, tag: str, unit: str = "USD"):
                return ttm_from_companyfacts(facts_, tag, unit, latest_end)
            # Shares: latest instant value (not a TTM)
            shares = None
            us_gaap = facts.get("facts", {}).get("us-gaap", {})
            shares_data = us_gaap.get("CommonStockSharesOutstanding", {}).get("units", {}).get("shares", [])
            if shares_data:
                latest_shares = sorted(
                    [s for s in shares_data if s.get("end") and s.get("val")],
                    key=lambda x: x["end"], reverse=True
                )
                if latest_shares:
                    shares = latest_shares[0]["val"]
            if not shares:
                shares_data2 = us_gaap.get("WeightedAverageNumberOfDilutedSharesOutstanding", {}).get("units", {}).get("shares", [])
                if shares_data2:
                    latest = sorted(
                        [s for s in shares_data2 if s.get("end") and s.get("val") and s.get("form") in ("10-Q", "10-K")],
                        key=lambda x: x["end"], reverse=True
                    )
                    if latest:
                        shares = latest[0]["val"]

            if not shares or shares <= 0:
                return

            # Backfill operating cash flow → FCF
            if getattr(stock, 'fcf_per_share', None) is None:
                ocf = compute_ttm_from_facts(facts, "NetCashProvidedByUsedInOperatingActivities")
                if ocf is None:
                    ocf = compute_ttm_from_facts(facts, "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations")
                capex = compute_ttm_from_facts(facts, "PaymentsToAcquirePropertyPlantAndEquipment")
                if capex is None:
                    capex = compute_ttm_from_facts(facts, "PaymentsToAcquireProductiveAssets")
                if ocf is not None and capex is not None:   # no capex tag: FCF stays None, never ocf - 0
                    fcf = ocf - capex
                    stock.fcf_per_share = round(fcf / shares, 4)
                    recovered("fcf_per_share")

            # Backfill operating income → operating margin
            if getattr(stock, 'operating_margin', None) is None:
                op_income = compute_ttm_from_facts(facts, "OperatingIncomeLoss")
                if op_income is None:
                    op_income = compute_ttm_from_facts(facts, "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest")
                revenue = compute_ttm_from_facts(facts, "RevenueFromContractWithCustomerExcludingAssessedTax")
                if revenue is None:
                    revenue = compute_ttm_from_facts(facts, "Revenues")
                if revenue is None:
                    revenue = compute_ttm_from_facts(facts, "RevenueFromContractWithCustomerIncludingAssessedTax")
                if op_income is not None and revenue and revenue > 0:
                    stock.operating_margin = round(op_income / revenue, 4)
                    recovered("operating_margin")

            # Backfill interest coverage (operating income / interest expense) for stocks whose D/E > 1.0
            if self._needs_icr(stock):
                op_income = compute_ttm_from_facts(facts, "OperatingIncomeLoss")
                if op_income is None:
                    op_income = compute_ttm_from_facts(facts, "IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest")
                interest = None
                for interest_tag in ("InterestExpense", "InterestAndDebtExpense", "InterestPaidNet"):
                    interest = compute_ttm_from_facts(facts, interest_tag)
                    if interest is not None:
                        break
                if op_income and interest and interest > 0:
                    stock.interest_coverage_ratio = op_income / interest
                    recovered("interest_coverage_ratio")
            # Backfill net income → EPS
            if getattr(stock, 'eps', None) is None:
                net_income = compute_ttm_from_facts(facts, "NetIncomeLoss")
                if net_income is not None:
                    stock.eps = round(net_income / shares, 4)
                    recovered("eps")

            # Backfill revenue → revenue_per_share
            if getattr(stock, 'revenue_per_share', None) is None:
                revenue = compute_ttm_from_facts(facts, "RevenueFromContractWithCustomerExcludingAssessedTax")
                if revenue is None:
                    revenue = compute_ttm_from_facts(facts, "Revenues")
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
                except Exception:
                    pass

        print(f"  Backfill complete: {backfilled}/{len(needs_backfill)} stocks got FCF data; "
              f"recovered from companyfacts: {self.backfill_stats}")
        return results

    def get_rate_limit_delay(self) -> float:
        """SEC asks for max 10 requests/second. 0.12s = ~8 req/sec (safe)."""
        return 0.12
