"""The 2027 battery correction on energy tax (Stcrt. 2026, 41157): grid power
that is stored in a home battery and fed back to the grid is not taxed, if the
supplier applies it. Off by default. Synthetic data only."""
import numpy as np
import pandas as pd
import pytest

from battery import Battery
from billing import BillingEngine, compare_providers
from controllers.controller_MPC import Controller_MPC
from energy_providers import (VAT_RATE, Provider, battery_grid_reexport_kwh,
                              get_energy_tax_excl_vat)
from models import SimulationResult
from simulator import Simulator


def _provider(exemption, **kw):
    return Provider(name="Test", subscription_cost=0.0, buying_fee=0.02, selling_fee=0.02,
                    net_metering=False, selling_fee_net_metering=True,
                    battery_tax_exemption=exemption, **kw)


# ── The attribution ledger ────────────────────────────────────────────────────

def test_grid_charge_fed_back_is_exempt_up_to_losses():
    # 4 kWh from the grid into the battery, later 3.6 kWh (90% round trip) out to the grid.
    imp = [4.0, 0.0]
    exp = [0.0, 3.6]
    net = [4.0, -3.6]
    assert battery_grid_reexport_kwh(imp, exp, net, 0.9) == pytest.approx([0.0, 3.6])


def test_grid_charge_used_at_home_is_not_exempt():
    # Charged from the grid, then discharged to cover the home's own use: no export.
    assert sum(battery_grid_reexport_kwh([4.0, 0.0], [0.0, 0.0], [4.0, -3.6], 0.9)) == 0.0


def test_pv_charge_fed_back_is_not_exempt():
    # Charged from PV surplus (no grid import), later exported: was never taxed.
    assert sum(battery_grid_reexport_kwh([0.0, 0.0], [0.0, 3.6], [4.0, -3.6], 0.9)) == 0.0


def test_pv_fills_battery_before_grid_in_one_interval():
    # 3 kWh battery charge in a quarter-hour with 1 kWh PV surplus: 2 kWh came from the grid.
    exempt = battery_grid_reexport_kwh([2.0, 0.0], [0.0, 3.0], [3.0, -3.0], 1.0)
    assert sum(exempt) == pytest.approx(2.0)


def test_home_use_drains_grid_part_once_battery_runs_low():
    # 4 kWh from the grid, 3 kWh used at home, 1 kWh PV later stored, then 2 kWh exported:
    # only 1 kWh grid energy can still be in the battery (the stored total caps it).
    imp = [4.0, 0.0, 0.0, 0.0]
    exp = [0.0, 0.0, 0.0, 2.0]
    net = [4.0, -3.0, 1.0, -2.0]
    assert sum(battery_grid_reexport_kwh(imp, exp, net, 1.0)) == pytest.approx(1.0)


def test_pv_and_grid_energy_mix_proportionally():
    # 2 kWh from the grid and 2 kWh from PV in the battery, then 2 kWh exported:
    # half of it is grid energy, so only 1 kWh is exempt (not 2).
    imp = [2.0, 0.0, 0.0]
    exp = [0.0, 0.0, 2.0]
    net = [2.0, 2.0, -2.0]
    assert battery_grid_reexport_kwh(imp, exp, net, 1.0) == pytest.approx([0.0, 0.0, 1.0])


def test_home_use_takes_its_share_of_grid_energy():
    # 2 grid + 2 PV stored; 2 kWh used at home (half grid), then 2 kWh exported.
    imp = [2.0, 0.0, 0.0, 0.0]
    exp = [0.0, 0.0, 0.0, 2.0]
    net = [2.0, 2.0, -2.0, -2.0]
    assert sum(battery_grid_reexport_kwh(imp, exp, net, 1.0)) == pytest.approx(1.0)


def test_exempt_never_exceeds_grid_charge_or_export():
    rng = np.random.default_rng(0)
    net = rng.normal(0, 1, 500)
    imp = np.clip(rng.normal(0.5, 1, 500), 0, None)
    exp = np.clip(rng.normal(0.5, 1, 500), 0, None)
    exempt = np.array(battery_grid_reexport_kwh(imp, exp, net, 0.9))
    assert (exempt >= 0).all()
    assert (exempt <= np.minimum(exp, np.clip(-net, 0, None)) + 1e-12).all()
    assert exempt.sum() <= np.minimum(imp, np.clip(net, 0, None)).sum() * 0.9 + 1e-9


# ── Billing ───────────────────────────────────────────────────────────────────

def _result(imp, exp, net, price=0.1, rte=1.0):
    idx = pd.date_range("2027-01-04", periods=len(imp), freq="15min")
    df = pd.DataFrame({"adjusted_consumption": imp, "adjusted_production": exp,
                       "battery_net_kwh": net, "day_ahead_price": price,
                       "verbruik": 0.0, "teruglevering": 0.0}, index=idx)
    return SimulationResult(df=df, total_production_kwh=0, total_consumption_kwh=0,
                            total_adjusted_production_kwh=sum(exp), total_adjusted_consumption_kwh=sum(imp),
                            final_soc_pct=0, final_soc_kwh=0, delta_soc_kwh=0, round_trip_efficiency=rte)


def test_billing_lowers_energy_tax_only_when_enabled():
    result = _result([4.0, 1.0], [0.0, 3.6], [4.0, -3.6], rte=0.9)
    off = BillingEngine(_provider(False)).calculate_bill_breakdown(result)
    on = BillingEngine(_provider(True)).calculate_bill_breakdown(result)

    assert off["energiebelasting_kwh"] == pytest.approx(5.0)
    assert off["energiebelasting_vrijgesteld_kwh"] == 0.0
    assert on["energiebelasting_kwh"] == pytest.approx(5.0 - 3.6)
    assert on["energiebelasting_vrijgesteld_kwh"] == pytest.approx(3.6)
    saved = 3.6 * get_energy_tax_excl_vat() * (1 + VAT_RATE)
    assert off["total"] - on["total"] == pytest.approx(saved)
    # Only the tax changes: market price, mark-ups and feed-in revenue stay the same.
    for key in ("marktprijs_inkoop", "leveranciersopslag_inkoop", "leveranciersopslag_verkoop",
                "teruglevering_opbrengst"):
        assert on[key] == pytest.approx(off[key])


def test_baseline_without_battery_flows_is_unaffected():
    result = _result([4.0, 1.0], [0.0, 3.6], [0.0, 0.0])
    result.df = result.df.drop(columns="battery_net_kwh")
    on = BillingEngine(_provider(True)).calculate_bill_breakdown(result)
    off = BillingEngine(_provider(False)).calculate_bill_breakdown(result)
    assert on["total"] == off["total"]


def test_not_applied_with_net_metering_or_fixed_contract():
    result = _result([4.0, 1.0], [0.0, 3.6], [4.0, -3.6])
    nm = Provider(name="NM", subscription_cost=0, buying_fee=0, selling_fee=0, net_metering=True,
                  selling_fee_net_metering=True, battery_tax_exemption=True)
    assert nm.battery_exempt_kwh([4.0, 1.0], [0.0, 3.6], [4.0, -3.6]) == 0.0
    fixed = _provider(True, contract_type="fixed", normaal_tarief=0.3, dal_tarief=0.25, terugleververgoeding=0.05)
    fixed_off = _provider(False, contract_type="fixed", normaal_tarief=0.3, dal_tarief=0.25, terugleververgoeding=0.05)
    assert (BillingEngine(fixed).calculate_bill(result)
            == BillingEngine(fixed_off).calculate_bill(result))


def test_compare_providers_applies_each_providers_setting():
    result = _result([4.0, 1.0], [0.0, 3.6], [4.0, -3.6])
    baseline = _result([1.0, 1.0], [0.0, 0.0], [0.0, 0.0])
    comp = compare_providers([_provider(False), _provider(True)], baseline, [result])
    assert comp[1]["results"][0]["savings"] > comp[0]["results"][0]["savings"]
    assert comp[0]["cost_baseline"] == comp[1]["cost_baseline"]


# ── Simulator + MPC ───────────────────────────────────────────────────────────

def _arbitrage_day():
    """One synthetic day: no PV, small flat load, cheap night, expensive evening peak.
    The spread (0.12 €/kWh) is below the energy tax + fees, so without the
    correction grid charging for export doesn't pay; with it, it does."""
    idx = pd.date_range("2027-01-04", periods=96, freq="15min")
    price = np.full(96, 0.10)
    price[8:24] = 0.00    # 02:00–06:00
    price[72:84] = 0.12   # 18:00–21:00
    df = pd.DataFrame({"verbruik": 0.05, "teruglevering": 0.0, "day_ahead_price": price}, index=idx)
    df["timestamp"] = df.index
    return df


def _run_mpc(exemption):
    df = _arbitrage_day()
    battery = Battery(capacity_kwh=10, max_charge_kw=5, max_discharge_kw=5, efficiency=0.9, standby_power_w=0.0)
    provider = _provider(exemption)
    controller = Controller_MPC(battery, df, provider, horizon_hours=24.0, reoptimize_every_hours=12.0)
    result = Simulator(battery, controller).run(df)
    return provider, result


def test_simulator_records_battery_net_flow():
    _, result = _run_mpc(False)
    df = result.df
    # The battery column closes the grid balance: grid net = household net − battery net.
    grid_net = df["adjusted_production"] - df["adjusted_consumption"]
    np.testing.assert_allclose(grid_net, (df["teruglevering"] - df["verbruik"]) - df["battery_net_kwh"], atol=1e-9)
    assert result.round_trip_efficiency == pytest.approx(0.9)


def test_mpc_grid_charges_for_export_only_with_correction():
    provider_off, result_off = _run_mpc(False)
    provider_on, result_on = _run_mpc(True)

    # Without the correction the battery only shifts the home's own load: no export.
    assert result_off.df["adjusted_production"].sum() == pytest.approx(0.0, abs=1e-6)
    # With it, buying at night and selling in the evening peak pays off.
    assert result_on.df["adjusted_production"].sum() > 1.0

    bd_on = BillingEngine(provider_on).calculate_bill_breakdown(result_on)
    assert bd_on["energiebelasting_vrijgesteld_kwh"] == pytest.approx(
        result_on.df["adjusted_production"].sum(), rel=1e-6)
    # And it is cheaper than the dispatch that ignores the correction, billed the same way.
    assert bd_on["total"] < BillingEngine(provider_on).calculate_bill(result_off)


def test_mpc_default_follows_provider_flag():
    df = _arbitrage_day()
    battery = Battery(capacity_kwh=10, max_charge_kw=5, max_discharge_kw=5)
    assert Controller_MPC(battery, df, _provider(True)).battery_tax_exemption is True
    assert Controller_MPC(battery, df, _provider(False)).battery_tax_exemption is False
    assert Controller_MPC(battery, df, _provider(False), battery_tax_exemption=True).battery_tax_exemption is True
