"""App-level tests for the 'Geen dubbele energiebelasting op batterijstroom
(vanaf 2027)' option under 🎛️ Aansturing: only offered with Kosten Optimaal
(MPC), off by default. Synthetic meter data and prices only."""
import pytest

from test_app_provider_comparison import _button, app  # noqa: F401  (fixture)

OPTION_KEY = "battery_tax_exemption"


def _strategy(at):
    return next(s for s in at.selectbox if s.label == "Selecteer Strategie")


def _has_option(at):
    return any(c.key == OPTION_KEY for c in at.checkbox)


def test_option_only_shown_with_mpc(app):
    app.radio[1].set_value("Handmatige batterijen").run()
    assert _strategy(app).value == "PV Prioriteit (Zelfconsumptie)"
    assert not _has_option(app)

    _strategy(app).set_value("Kosten Optimaal (MPC)").run()
    assert _has_option(app)
    assert app.checkbox(key=OPTION_KEY).value is False


def test_option_is_billed_and_reported(app):
    app.radio[1].set_value("Handmatige batterijen").run()
    _strategy(app).set_value("Kosten Optimaal (MPC)").run()
    app.checkbox(key=OPTION_KEY).check().run()
    _button(app, "🚀 Start Simulatie").click().run()
    assert not app.exception

    res = app.session_state["simulation_result"]
    assert res["report_context"]["battery_tax_exemption"] is True
    assert "energiebelasting_vrijgesteld_kwh" in res["all_results"][0]["breakdown_simulated"]
    assert any("Geen dubbele energiebelasting" in c.value for c in app.caption)


def test_default_run_has_no_exemption(app):
    app.radio[1].set_value("Handmatige batterijen").run()
    _strategy(app).set_value("Kosten Optimaal (MPC)").run()
    _button(app, "🚀 Start Simulatie").click().run()
    assert not app.exception
    res = app.session_state["simulation_result"]
    assert res["report_context"]["battery_tax_exemption"] is False
    assert res["all_results"][0]["breakdown_simulated"]["energiebelasting_vrijgesteld_kwh"] == 0.0
    assert not any("Geen dubbele energiebelasting" in c.value for c in app.caption)
