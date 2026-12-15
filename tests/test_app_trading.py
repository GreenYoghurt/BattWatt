"""App-level tests for the 'Handelen' strategy (published-figures estimate).
Synthetic meter data and prices only."""
import pytest

from test_app_provider_comparison import _add_fixed_provider, _button, app  # noqa: F401  (fixture)

TRADE = "Handelen (schatting)"


def _strategy(at):
    return next(s for s in at.selectbox if s.label == "Selecteer Strategie")


def test_trading_offered_only_with_dynamic_contract(app):
    app.radio[1].set_value("Handmatige batterijen").run()
    assert TRADE in _strategy(app).options
    app.radio(key="prov_type_0").set_value("Vast contract").run()
    assert TRADE not in _strategy(app).options


@pytest.mark.parametrize("mode", ["Handmatige batterijen", "Batterijgrootte vergelijking"])
def test_trading_estimate_runs_and_explains(app, mode):
    app.radio[1].set_value(mode).run()
    _strategy(app).set_value(TRADE).run()
    assert not any(c.key == "battery_tax_exemption" for c in app.checkbox)  # MPC-only option
    _button(app, "🚀 Start Simulatie").click().run()
    assert not app.exception

    res = app.session_state["trading_result"]
    assert "simulation_result" not in app.session_state and "sweep_result" not in app.session_state
    assert res["strategy"] == "Trade" and res["battery_mode"] == mode
    expected = 4 if mode == "Batterijgrootte vergelijking" else 1
    assert len(res["estimates"]) == expected
    assert "Resultaten Overzicht: Handelen (schatting)" in [h.value for h in app.header]
    assert any("geen simulatie" in w.value for w in app.warning)
    assert any("Gebruikte bronnen" in m.value for m in app.markdown)
    # Same period as the other runs, with links to the live monthly overviews of that period.
    assert any("Actuele resultaten bekijken" in m.value for m in app.markdown)
    assert any("mijnbatterij.nl/resultaten/handel/maand/2025-06" in m.value for m in app.markdown)
    assert any("jaargemiddelde" in c.value for c in app.caption)


def test_trading_with_two_providers(app):
    app.radio[1].set_value("Handmatige batterijen").run()
    _add_fixed_provider(app)
    _strategy(app).set_value(TRADE).run()
    _button(app, "🚀 Start Simulatie").click().run()
    assert not app.exception
    res = app.session_state["trading_result"]
    assert [c["contract_type"] for c in res["provider_comparison"]] == ["dynamic", "fixed"]
    assert "Vergelijking energieleveranciers" in [s.value for s in app.subheader]
