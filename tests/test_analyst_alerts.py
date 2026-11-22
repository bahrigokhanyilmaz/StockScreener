"""Step 8 analyst alerts: downgrade, target cut, EPS-revision cut (plan F)."""
import pytest

from conftest import load_handler

ac = load_handler("alert-checker")
TODAY = "2026-11-20"


def _stock(**kw):
    return {"symbol": "HLIO", "company_name": "Helios", **kw}


def _down(firm, first_seen, date="2026-11-06"):
    return {"firm": firm, "from": "Outperform", "to": "Neutral", "action": "downgrade",
            "date": date, "first_seen": first_seen}


@pytest.mark.unit
def test_downgrade_alert_medium_with_firm_from_to_date():
    alerts = ac.check_analyst_alerts([_stock(analyst_actions=[_down("Baird", TODAY)])], TODAY)
    assert len(alerts) == 1
    a = alerts[0]
    assert a["type"] == "analyst_downgrade" and a["severity"] == "medium"
    for part in ("Baird", "Outperform", "Neutral", "2026-11-06"):
        assert part in a["message"]


@pytest.mark.unit
def test_two_recent_downgrades_is_high():
    acts = [_down("Baird", TODAY), _down("JPM", "2026-11-17")]
    alerts = ac.check_analyst_alerts([_stock(analyst_actions=acts)], TODAY)
    down = [a for a in alerts if a["type"] == "analyst_downgrade"]
    assert down and all(a["severity"] == "high" for a in down)


@pytest.mark.regression
def test_no_repeat_alert_next_day():
    s = _stock(analyst_actions=[_down("Baird", TODAY)],
               analyst_target_changes=[{"firm": "Baird", "from_target": 85, "to_target": 65,
                                        "pct": -23.5, "date": TODAY, "first_seen": TODAY}],
               eps_revision={"fy1_7d": -8.0, "new_cut": False})
    assert ac.check_analyst_alerts([s], "2026-11-21") == []


@pytest.mark.unit
def test_old_first_seen_downgrade_outside_window_is_silent():
    assert ac.check_analyst_alerts([_stock(analyst_actions=[_down("Baird", "2026-11-06")])], TODAY) == []


@pytest.mark.unit
def test_target_cut_alert_only_when_first_seen_today():
    chg = {"firm": "Baird", "from_target": 85, "to_target": 65, "pct": -23.53, "date": "2026-11-19"}
    alerts = ac.check_analyst_alerts([_stock(analyst_target_changes=[{**chg, "first_seen": TODAY}])], TODAY)
    assert [a["type"] for a in alerts] == ["target_cut"] and alerts[0]["severity"] == "medium"
    assert "Baird" in alerts[0]["message"] and "85" in alerts[0]["message"] and "65" in alerts[0]["message"]
    assert ac.check_analyst_alerts([_stock(analyst_target_changes=[{**chg, "first_seen": "2026-11-10"}])], TODAY) == []
    raise_ = {**chg, "pct": 20.0, "first_seen": TODAY}
    assert ac.check_analyst_alerts([_stock(analyst_target_changes=[raise_])], TODAY) == []


@pytest.mark.unit
def test_eps_revision_cut_alert_on_new_cut_only():
    s = _stock(eps_revision={"fy1_7d": -6.0, "new_cut": True})
    alerts = ac.check_analyst_alerts([s], TODAY)
    assert [a["type"] for a in alerts] == ["eps_revision_cut"] and alerts[0]["severity"] == "medium"
    assert "-6.0" in alerts[0]["message"]
    assert ac.check_analyst_alerts([_stock(eps_revision={"fy1_7d": -6.0, "new_cut": False})], TODAY) == []


@pytest.mark.unit
def test_no_analyst_data_no_alerts():
    assert ac.check_analyst_alerts([_stock()], TODAY) == []
