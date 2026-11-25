"""Foreign-filer reference file: a missing capex is not zero (round 4, item 3)."""
import importlib.util
import os
from datetime import date, timedelta

import pytest

from conftest import LAMBDAS_DIR, REPO_ROOT


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MODULES = [
    ("lambda", os.path.join(LAMBDAS_DIR, "tag-discovery", "generate_foreign_filers.py")),
    ("script", os.path.join(REPO_ROOT, "scripts", "generate_foreign_filers.py")),
]


def _fundamentals(mod, monkeypatch, ocf, capex):
    end = (date.today() - timedelta(days=20)).isoformat()
    facts = {"facts": {"us-gaap": {
        "CommonStockSharesOutstanding": {"units": {"shares": [{"end": end, "val": 100, "form": "20-F"}]}}}}}

    class Resp:
        status_code = 200
        def json(self):
            return facts
    monkeypatch.setattr(mod.http_requests, "get", lambda *a, **k: Resp())
    ttm = {"NetCashProvidedByUsedInOperatingActivities": ocf, "NetIncomeLoss": 50.0,
           "PaymentsToAcquirePropertyPlantAndEquipment": capex}
    monkeypatch.setattr(mod, "compute_ttm", lambda f, tag, unit="USD", ifrs_tag=None: ttm.get(tag))
    monkeypatch.setattr(mod, "get_latest_instant", lambda *a, **k: 500.0)
    import threading
    return mod.fetch_stock_fundamentals("AAA", 1, "Aaa", threading.Lock(), [])


@pytest.mark.regression
@pytest.mark.parametrize("name,path", MODULES)
def test_ocf_without_capex_gives_no_fcf(name, path, monkeypatch):
    mod = _load(path, f"ff_{name}_1")
    assert _fundamentals(mod, monkeypatch, ocf=200.0, capex=None)["fcf_per_share"] is None   # old code: 2.0


@pytest.mark.parametrize("name,path", MODULES)
def test_reported_zero_capex_is_a_real_zero(name, path, monkeypatch):
    mod = _load(path, f"ff_{name}_2")
    assert _fundamentals(mod, monkeypatch, ocf=200.0, capex=0.0)["fcf_per_share"] == pytest.approx(2.0)


@pytest.mark.parametrize("name,path", MODULES)
def test_positive_capex_is_subtracted(name, path, monkeypatch):
    mod = _load(path, f"ff_{name}_3")
    assert _fundamentals(mod, monkeypatch, ocf=200.0, capex=50.0)["fcf_per_share"] == pytest.approx(1.5)
