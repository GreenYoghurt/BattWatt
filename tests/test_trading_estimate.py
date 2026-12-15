"""'Handelen': the published-figures trading estimate (trading_estimate.py),
its tables and its PDF report section. Synthetic data only."""
import pandas as pd
import pytest

import report
import trading_estimate as te
from battery import Battery, get_battery
from results_tables import (published_figures_dataframe, trading_dataframe,
                            trading_display_baseline, trading_provider_dataframe)
from test_report import (DYNAMIC, FIXED, GENERATED_AT, _context, _read,  # noqa: F401
                         baseline, merged_df)
from billing import BillingEngine, compare_providers


def test_range_scales_with_capacity():
    est = te.estimate_trading(get_battery("Bliq_10kwh"))  # 10 kWh, 3.68 kW: not power-limited
    assert est.power_factor == 1.0
    assert est.low_year == pytest.approx(10 * te.LOW_EUR_PER_KWH_YEAR)
    assert est.central_year == pytest.approx(10 * te.CENTRAL_EUR_PER_KWH_YEAR)
    assert est.high_year == pytest.approx(10 * te.HIGH_EUR_PER_KWH_YEAR)
    assert est.low_year < est.central_year < est.high_year
    # A full year of data: the period amounts equal the yearly ones.
    assert est.central == pytest.approx(est.central_year)


def test_power_limited_battery_gets_less_per_kwh():
    slow = Battery(capacity_kwh=10.4, max_charge_kw=2.2, max_discharge_kw=2.2)  # ~0.21 C
    est = te.estimate_trading(slow)
    assert est.power_factor == pytest.approx((2.2 / 10.4) / te.REFERENCE_C_RATE)
    assert est.central_year < 10.4 * te.CENTRAL_EUR_PER_KWH_YEAR


def test_estimate_is_scaled_to_the_data_period():
    est = te.estimate_trading(get_battery("Bliq_10kwh"), period_days=73)
    assert est.period_fraction == pytest.approx(0.2)
    assert est.central == pytest.approx(0.2 * est.central_year)


def test_period_days_counts_intervals():
    idx = pd.date_range("2025-01-01", periods=96 * 3, freq="15min")
    assert te.period_days(idx) == pytest.approx(3.0)
    assert te.period_days(idx[:1]) == 0.0


def test_efficiency_does_not_change_the_estimate():
    a = te.estimate_trading(get_battery("Bliq_10kwh", efficiency=0.8))
    b = te.estimate_trading(get_battery("Bliq_10kwh", efficiency=0.95))
    assert a.as_dict() == b.as_dict()


def test_every_published_figure_has_a_source():
    df = published_figures_dataframe()
    assert len(df) >= 4
    assert df["Link"].str.startswith("https://").all()


def _trading_result(merged_df, baseline, providers, mode="Handmatige batterijen"):
    billing = BillingEngine(providers[0])
    days = te.period_days(merged_df.index)
    batteries = ([(f"{s} kWh", get_battery(p)) for s, p in [(5, "Bliq_5kwh"), (10, "Bliq_10kwh")]]
                 if mode == "Batterijgrootte vergelijking" else [("Mijn accu", get_battery("Bliq_10kwh"))])
    return {
        "cost_baseline": billing.calculate_bill(baseline),
        "breakdown_baseline": billing.calculate_bill_breakdown(baseline),
        "estimates": [{"label": l, "battery": b, "estimate": te.estimate_trading(b, days).as_dict()}
                      for l, b in batteries],
        "battery_mode": mode,
        "period_days": days,
        "strategy": "Trade",
        "provider_name": providers[0].name,
        "provider_comparison": compare_providers(providers, baseline, []) if len(providers) > 1 else None,
        "report_context": _context(merged_df, providers),
    }


def test_trading_tables(merged_df, baseline):
    data = _trading_result(merged_df, baseline, [DYNAMIC, FIXED])
    table = trading_dataframe(data, include_fixed=True)
    est = data["estimates"][0]["estimate"]
    assert table.loc[0, "Kosten met batterij, midden (€)"] == pytest.approx(
        round(data["cost_baseline"] - est["central"], 2))
    no_fixed = trading_dataframe(data, include_fixed=False)
    assert (table["Kosten met batterij, midden (€)"] - no_fixed["Kosten met batterij, midden (€)"]).iloc[0] \
        == pytest.approx(data["cost_baseline"] - trading_display_baseline(data, False), abs=0.01)

    prov = trading_provider_dataframe(data, include_fixed=True)
    assert list(prov["Leverancier"]) == [DYNAMIC.name, FIXED.name]
    for _, row in prov.iterrows():  # the same benefit for every contract
        assert row["Zonder batterij (€)"] - row["Mijn accu, midden (€)"] == pytest.approx(est["central"], abs=0.01)


@pytest.mark.parametrize("mode", ["Handmatige batterijen", "Batterijgrootte vergelijking"])
def test_trading_report(merged_df, baseline, mode):
    data = _trading_result(merged_df, baseline, [DYNAMIC, FIXED], mode)
    _, text, _ = _read(report.build_report(data, generated_at=GENERATED_AT))
    assert "Handelen (schatting" in text
    assert "Schatting, geen simulatie" in text
    assert mode in text
    assert "Gebruikte bronnen" in text and "zonneplan.nl" in text
    assert "Vergelijking energieleveranciers" in text
    assert report.eur(trading_display_baseline(data, True)) in text


def test_period_months_and_links_cover_the_data_period():
    start, end = pd.Timestamp("2024-04-20"), pd.Timestamp("2024-07-03 23:45")
    assert te.period_months(start, end) == ["2024-04", "2024-05", "2024-06", "2024-07"]
    links = te.month_overview_links(start, end)
    # mijnbatterij.nl has monthly results from mid-2024 only.
    assert [m for m, _ in links] == ["2024-06", "2024-07"]
    assert links[0][1] == "https://mijnbatterij.nl/resultaten/handel/maand/2024-06"
    assert te.month_overview_links(None, None) == []


def test_period_note_states_annual_average_and_season_warning():
    short = te.period_note(14)
    assert "14 dagen" in short and "jaargemiddelde" in short and "seizoen" in short
    assert "minder dan een jaar" not in te.period_note(365)


def test_report_has_live_links_and_check_date(merged_df, baseline):
    data = _trading_result(merged_df, baseline, [DYNAMIC])
    reader, text, _ = _read(report.build_report(data, generated_at=GENERATED_AT))
    assert te.FIGURES_CHECKED_ON in text
    assert "Actuele resultaten bekijken" in text and "jaargemiddelde" in text
    uris = [a.get_object()["/A"].get("/URI") for page in reader.pages
            for a in (page.get("/Annots") or []) if "/A" in a.get_object()]
    assert "https://mijnbatterij.nl/resultaten/handel/maand/2025-06" in uris
    assert "https://www.zonneplan.nl/thuisbatterij/opbrengst" in uris
