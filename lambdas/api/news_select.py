"""
Pure selection helpers for the news fetcher (Step 5), pure stdlib.

- is_company_article / filter_company_articles: drop TickerTick stories about
  other companies (the feed tags every story that mentions "Helios" with HLIO).
- detect_earnings_event: find an earnings event from titles. Two windows: 7 days
  (EVENT_WINDOW_DAYS, triggers a TickerTick call) and 30 days (GUIDANCE_WINDOW_DAYS,
  the life of the guidance penalty, so the event stays selectable for extraction).
- is_title_evidence: a short or title-only item that still evidences an earnings
  or analyst event, so it is kept despite an empty description.
- needs_older_page: whether a TickerTick page is full (page size) and its oldest
  story falls within the newest 2 days, so an older page is fetched.
- plan_tickertick_calls: decide which stocks get a (paced, capped) TickerTick call.
- split_by_freshness: the published_at filter applied before sentiment (14-day scoring window; older
  earnings-titled articles of a detected event are kept as evidence_only up to 30 days).
- cap_articles: keep the newest articles, earnings/analyst items first.
"""

import re
from datetime import date, timedelta

from news_text import EVENT_EVIDENCE_MAX_AGE_DAYS, NEWS_MAX_AGE_DAYS, article_age_days, is_fresh, published_utc

EVENT_WINDOW_DAYS = 7          # a new event this recent triggers a TickerTick call
GUIDANCE_WINDOW_DAYS = 30      # matches the 30-day decay of the guidance penalty

_LEGAL_SUFFIXES = {
    "inc", "corp", "corporation", "co", "company", "ltd", "limited", "plc",
    "llc", "lp", "holdings", "nv", "sa", "ag",
}
# A short one-word company name ("Apple", "Visa") is also an everyday word, so
# it only counts when the text has an equity cue.
SHORT_NAME_MAX_LEN = 7
_EQUITY_CUE = re.compile(
    r"\b(stock|shares|earnings|analyst|price target|quarter|guidance|nyse|nasdaq|revenue|eps)\b")

_EARNINGS_TITLE = re.compile(
    r"earnings|results|guidance|outlook|\bq[1-4]\b.{0,40}(sales|revenue|eps)"
    r"|(first|second|third|fourth)[- ]quarter|earnings call|transcript|\bform 10-[qk]\b"
    r"|\bbeats?\b|\btops\b|\bmisses\b", re.IGNORECASE)
_SCHEDULING_TITLE = re.compile(
    r"\b(to|will)\s+(report|release|announce|host|webcast|present)\b"
    r"|earnings (date|preview|calendar)|what to expect|ahead of (earnings|results)"
    r"|\breports? next week\b|\bconference\b|\bwebcast\b|\bschedul", re.IGNORECASE)
_ANALYST_TITLE = re.compile(
    r"price target|downgrade|upgrade|guidance|outlook|\bcuts?\b|\braises?\b|reiterat", re.IGNORECASE)


def _plain(text: str) -> str:
    """Lowercase, drop periods (n.v. -> nv), turn other punctuation into spaces."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower().replace(".", "")).split())


def company_core_name(company_name: str) -> str:
    """Company name without legal suffixes, in `_plain` form ("Helios Technologies, Inc." -> "helios technologies")."""
    tokens = _plain(company_name).split()
    while tokens and tokens[-1] in _LEGAL_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def is_company_article(article: dict, ticker: str, company_name: str) -> bool:
    """True if the article is about this company: core name in title/description, or an explicit ticker reference."""
    title = article.get("title") or ""
    body = title + " " + (article.get("description") or "")[:600]
    if ticker:
        sym = re.escape(ticker)
        ticker_ref = (
            r"(nyse|nasdaq|nysemkt|nysearca|amex|otc)\w*\s*:\s*" + sym + r"\b",
            r"\(" + sym + r"\)",
            r"\$" + sym + r"\b",
        )
        if any(re.search(p, body, re.IGNORECASE) for p in ticker_ref):
            return True
    core = company_core_name(company_name)
    if not core:
        return False
    plain_body = _plain(body)
    if not re.search(r"\b" + re.escape(core) + r"\b", plain_body):
        return False
    if " " not in core and len(core) < SHORT_NAME_MAX_LEN:
        return bool(_EQUITY_CUE.search(plain_body))
    return True


def filter_company_articles(articles: list, ticker: str, company_name: str) -> list:
    return [a for a in articles if is_company_article(a, ticker, company_name)]


def _published_date(article: dict):
    dt = published_utc(article.get("published_at"))
    return dt.date() if dt else None


def detect_earnings_event(articles: list, today: str, window_days: int = EVENT_WINDOW_DAYS,
                          prior_event_date: str = None):
    """
    Earnings event from article titles published in the last `window_days` days.

    A title counts when it matches the earnings regex and not the scheduling /
    preview regex. `event_date` is the earliest matching publish date. If a
    previously stored event date lies within `window_days` of it, that stored
    date is kept so the event key stays stable as old articles age out.
    Returns {event_date, evidence_titles[:3]} or None. The caller owns the symbol
    and builds the event key.
    """
    today_d = date.fromisoformat(today)
    oldest = today_d - timedelta(days=window_days)
    newest = today_d + timedelta(days=1)  # one-day skew for timestamps just past midnight
    hits = []
    for art in articles:
        d = _published_date(art)
        title = art.get("title") or ""
        if d is None or not (oldest <= d <= newest):
            continue
        if _EARNINGS_TITLE.search(title) and not _SCHEDULING_TITLE.search(title):
            hits.append((d, title))
    if not hits:
        return None
    hits.sort(key=lambda h: h[0])
    event_date = hits[0][0]
    if prior_event_date:
        try:
            prior = date.fromisoformat(prior_event_date)
            if abs((event_date - prior).days) <= window_days:
                event_date = prior
        except ValueError:
            pass
    return {"event_date": event_date.isoformat(), "evidence_titles": [t for _, t in hits[:3]]}


def is_earnings_title(title: str) -> bool:
    """True for a title that reports earnings (not a scheduling or preview notice)."""
    return bool(_EARNINGS_TITLE.search(title or "") and not _SCHEDULING_TITLE.search(title or ""))


def split_by_freshness(articles: list, now, has_event: bool) -> tuple:
    """
    Apply the news age rule to FMP and TickerTick articles alike.
    Returns (fresh, evidence_only, stats):
    - fresh: dated and at most NEWS_MAX_AGE_DAYS old (these are scored);
    - evidence_only: older than that but within EVENT_EVIDENCE_MAX_AGE_DAYS, earnings-titled, and
      the stock has an earnings event (kept for the guidance extraction, copies are marked
      `evidence_only` and are never scored or stored for display);
    - everything else is dropped: undated, too old, or too far in the future.
    stats = {"stale", "undated", "evidence_only"} counts.
    """
    fresh, evidence = [], []
    stats = {"stale": 0, "undated": 0, "evidence_only": 0}
    for art in articles:
        if article_age_days(art.get("published_at"), now) is None:
            stats["undated"] += 1
        elif is_fresh(art.get("published_at"), now, NEWS_MAX_AGE_DAYS):
            fresh.append(art)
        elif (has_event and is_earnings_title(art.get("title"))
              and is_fresh(art.get("published_at"), now, EVENT_EVIDENCE_MAX_AGE_DAYS)):
            evidence.append({**art, "evidence_only": True})
            stats["evidence_only"] += 1
        else:
            stats["stale"] += 1
    return fresh, evidence, stats


def is_title_evidence(article: dict) -> bool:
    """True when the title alone is an earnings or analyst item (not a scheduling notice)."""
    title = article.get("title") or ""
    return bool((_EARNINGS_TITLE.search(title) or _ANALYST_TITLE.search(title))
                and not _SCHEDULING_TITLE.search(title))


def newest_date(articles: list):
    dates = [d for d in (_published_date(a) for a in articles) if d]
    return max(dates) if dates else None


def needs_older_page(page: list, anchor_date, page_size: int) -> bool:
    """
    True when `page` is full and its oldest story is within the newest 2 calendar
    days of `anchor_date` (the newest story of the first page): the page is all
    recent, so older stories may still be behind it.
    """
    if len(page) < page_size or anchor_date is None:
        return False
    dates = [d for d in (_published_date(a) for a in page) if d]
    if not dates:
        return False
    return min(dates) >= anchor_date - timedelta(days=1)


def plan_tickertick_calls(candidates: list, max_calls: int, today: str) -> tuple:
    """
    Choose which stocks get a TickerTick call. Candidate:
    {symbol, fmp_count, earnings_event, pending_event, divergence}.
    `earnings_event` is an event inside the 7-day trigger window; `pending_event`
    is an event inside the 30-day guidance window whose guidance is not yet
    extracted. Eligible when divergence is set, either event is present, or
    fewer than 4 FMP articles.
    Order: divergence first, then 7-day events (newest first), then pending
    30-day events (newest first), then stocks that are only under-covered,
    rotated by the day number so every stock gets a turn when the cap binds.
    Returns (selected, deferred) symbol lists.
    """
    priority, under_covered = [], []
    for c in candidates:
        if c.get("divergence") or c.get("earnings_event") or c.get("pending_event"):
            priority.append(c)
        elif c.get("fmp_count", 0) < 4:
            under_covered.append(c)

    def priority_key(c):
        event = c.get("earnings_event") or {}
        pending = c.get("pending_event") or {}
        return (not c.get("divergence"), not event, _neg_date(event.get("event_date")),
                not pending, _neg_date(pending.get("event_date")), c["symbol"])
    priority.sort(key=priority_key)
    under_covered.sort(key=lambda c: c["symbol"])
    if under_covered:
        shift = date.fromisoformat(today).toordinal() % len(under_covered)
        under_covered = under_covered[shift:] + under_covered[:shift]

    ordered = [c["symbol"] for c in priority + under_covered]
    return ordered[:max_calls], ordered[max_calls:]


def _neg_date(value):
    """Sort key putting newer ISO dates first (missing last)."""
    return -date.fromisoformat(value).toordinal() if value else 0


LONG_TEXT_CHARS = 2000   # transcripts / full releases; the guidance step needs them


def cap_articles(articles: list, limit: int = 12) -> list:
    """
    Keep at most `limit` articles. Earnings/analyst titles rank first; within
    them, long texts (transcripts, full releases) before short snippets, then
    newest. Output newest first.
    """
    def ts(a):
        dt = published_utc(a.get("published_at"))
        return dt.timestamp() if dt else 0.0

    def priority(a):
        title = a.get("title") or ""
        return bool(_EARNINGS_TITLE.search(title) or _ANALYST_TITLE.search(title))

    def long_text(a):
        return len(a.get("description") or "") >= LONG_TEXT_CHARS

    chosen = sorted(articles, key=lambda a: (not priority(a), not long_text(a), -ts(a)))[:limit]
    return sorted(chosen, key=ts, reverse=True)
