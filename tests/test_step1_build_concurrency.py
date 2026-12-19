"""
Regression: Step 1 timed out at 900 s on 2026-12-18 (600 s on 2026-12-01..14, 770-840 s on 6 days after 12-03).
The companyfacts build ran 8 worker threads: with the 9 req/s limiter, 8 workers only keep up while one request
(download + parse + build) takes under 0.89 s, so any slowdown cut throughput directly. The build now uses
BUILD_WORKERS threads, so the limiter stays the bound up to about 1.7 s per request.
"""
import os
import sys
import threading
import time
import pytest
from conftest import LAMBDAS_DIR
sys.path.insert(0, os.path.join(LAMBDAS_DIR, "fundamentals-fetcher"))
from providers import edgar_provider as ep  # noqa: E402
@pytest.mark.regression
def test_workers_keep_the_rate_limiter_the_bound_up_to_1_7_seconds_per_request():
    assert ep.EdgarProvider.BUILD_WORKERS >= 9 * 1.7
@pytest.mark.regression
def test_build_runs_BUILD_WORKERS_requests_at_once():
    provider = ep.EdgarProvider.__new__(ep.EdgarProvider)
    provider.companyfacts_attempts = provider.companyfacts_failures = 0
    active = peak = 0
    lock = threading.Lock()
    def slow_fetch(cik):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return {}
    provider._fetch_companyfacts = slow_fetch
    provider._build_from_companyfacts([(f"T{i}", i) for i in range(ep.EdgarProvider.BUILD_WORKERS * 4)])
    assert peak == ep.EdgarProvider.BUILD_WORKERS
    assert provider.build_stats["no_facts"] == ep.EdgarProvider.BUILD_WORKERS * 4
