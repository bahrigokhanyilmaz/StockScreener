"""
The company's own earnings release from SEC EDGAR: the exhibit (EX-99.x) of the 8-K filed under
Item 2.02 ("Results of Operations and Financial Condition") around the earnings event.

Why: the guidance extraction read whatever the news feeds returned that day, so the same event could
be judged on different text from one run to the next. The 8-K exhibit is the official text and does
not change once filed; it carries the company's outlook and its prior outlook (HLIO 2026-11-05: prior
FY26 sales $880-900M, new $895-902M, Q4 range). Analyst consensus is not in it (see the consensus
snapshot in guidance.py).

Pure parsing functions plus fetch_earnings_release, which takes an HTTP getter so tests never touch
the network. SEC asks for a User-Agent with contact details and at most 10 requests per second.
"""

import html
import re
from datetime import date

SEC_HEADERS = {"User-Agent": "stock-screener-app bahrigokhanyilmaz@gmail.com", "Accept-Encoding": "gzip, deflate"}
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
INDEX_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{acc_nodash}/{acc}-index.htm"
ARCHIVE_ROOT = "https://www.sec.gov"

FILING_WINDOW_DAYS = 4          # the release is filed the day of the event or within a few days
MAX_EXHIBIT_BYTES = 6_000_000   # exhibits embed images (HLIO 2026-11-05: 2.5 MB of HTML, 45k chars of text)
HEAD_CHARS = 3_500              # headline bullets and the CEO summary
OUTLOOK_CHARS = 5_000           # the outlook section and its table
MAX_RELEASE_CHARS = HEAD_CHARS + OUTLOOK_CHARS + 20

_OUTLOOK = re.compile(r"\b(outlook|guidance)\b", re.IGNORECASE)
_FIGURE = re.compile(r"\$\s?\d|\d\s?%|\d+(\.\d+)?\s?(million|billion)", re.IGNORECASE)
_BOILERPLATE = re.compile(r"forward[- ]looking|safe harbor|conference call|webcast", re.IGNORECASE)


def find_earnings_8k(submissions: dict, event_date: str, window_days: int = FILING_WINDOW_DAYS):
    """(accession number, filing date) of the Item 2.02 8-K filed closest to `event_date` within
    `window_days`, or None. Reads the `filings.recent` arrays of SEC's submissions JSON."""
    recent = (submissions or {}).get("filings", {}).get("recent", {})
    try:
        target = date.fromisoformat(event_date)
    except (TypeError, ValueError):
        return None
    best = None
    for form, filed, items, acc in zip(recent.get("form", []), recent.get("filingDate", []),
                                       recent.get("items", []), recent.get("accessionNumber", [])):
        if form != "8-K" or "2.02" not in (items or "").split(","):
            continue
        try:
            gap = abs((date.fromisoformat(filed) - target).days)
        except ValueError:
            continue
        if gap <= window_days and (best is None or gap < best[0]):
            best = (gap, acc, filed)
    return (best[1], best[2]) if best else None


_ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.IGNORECASE | re.DOTALL)
_CELL = re.compile(r"<td[^>]*>(.*?)</td>", re.IGNORECASE | re.DOTALL)
_HREF = re.compile(r'href="(/Archives/[^"]+)"', re.IGNORECASE)


def exhibit_url(index_html: str):
    """URL of the first EX-99 document (.htm/.html/.txt) in a filing index page, or None."""
    for row in _ROW.findall(index_html or ""):
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in _CELL.findall(row)]
        href = _HREF.search(row)
        if href and any(c.upper().startswith("EX-99") for c in cells) \
                and re.search(r"\.(htm|html|txt)$", href.group(1), re.IGNORECASE):
            return ARCHIVE_ROOT + href.group(1)
    return None


def release_text(document: str) -> str:
    """Plain text of an HTML exhibit: tags removed, page headers repeated on every page dropped."""
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", document or "")
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</h\d>|</li>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = html.unescape(s).replace("\xa0", " ")
    lines = [re.sub(r"\s+", " ", line).strip() for line in s.split("\n")]
    lines = [line for line in lines if line]
    counts = {}
    for line in lines:
        counts[line] = counts.get(line, 0) + 1
    # a line on 3+ pages is a running header or footer ("Page 4 of 16" lines differ and are dropped below)
    kept = [line for line in lines if counts[line] < 3 and not re.fullmatch(r"page \d+ of \d+", line, re.I)]
    return "\n".join(kept)


def release_excerpt(text: str) -> str:
    """
    The parts of a release that state the outlook: the opening (headline bullets, CEO summary) and
    the outlook section, found as the first "outlook"/"guidance" mention after the opening that is
    followed by figures ($, %, million) and is not legal boilerplate. Opening only when none is found.
    """
    head = text[:HEAD_CHARS]
    if len(text) <= HEAD_CHARS + OUTLOOK_CHARS:
        return text
    for m in _OUTLOOK.finditer(text, HEAD_CHARS):
        line_start = text.rfind("\n", 0, m.start()) + 1
        window = text[line_start:line_start + OUTLOOK_CHARS]
        if _BOILERPLATE.search(text[line_start:m.end() + 200]):
            continue
        if len(_FIGURE.findall(window[:1500])) >= 3:
            return f"{head}\n[...]\n{window}"
    return head


def fetch_earnings_release(cik: int, event_date: str, get):
    """
    {"text", "url", "accession", "filed", "chars"} for the Item 2.02 8-K nearest `event_date`, or None.
    `get(url)` returns the response body as text, or None on any failure.
    """
    import json
    body = get(SUBMISSIONS_URL.format(cik=cik))
    if not body:
        return None
    try:
        found = find_earnings_8k(json.loads(body), event_date)
    except ValueError:
        return None
    if not found:
        return None
    acc, filed = found
    url = exhibit_url(get(INDEX_URL.format(cik=cik, acc_nodash=acc.replace("-", ""), acc=acc)) or "")
    if not url:
        return None
    document = get(url)
    if not document:
        return None
    text = release_excerpt(release_text(document))
    if not text:
        return None
    return {"text": text, "url": url, "accession": acc, "filed": filed, "chars": len(text)}


def ticker_ciks(tickers_json: dict) -> dict:
    """{ticker: CIK} from SEC's company_tickers.json; the first listing per ticker wins."""
    out = {}
    for entry in (tickers_json or {}).values():
        out.setdefault(entry.get("ticker"), entry.get("cik_str"))
    return out
