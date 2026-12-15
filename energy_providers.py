import math

VAT_RATE = 0.21  # 21% btw

def get_energy_tax_excl_vat(year: int=2025) -> float:
    # energiebelasting elektriciteit per kWh, EXCL. btw
    if year == 2025:
        # 2025: €0.10154 for both brackets 0-2,900 and 2,901-10,000 kWh
        # (€0.1229 incl. btw, as on 2025 energy bills). Was 0.1088, the 2024 rate.
        return 0.10154
    else:
        raise ValueError("Energy tax for the specified year is not available.")

def get_energy_tax_incl_vat(year: int = 2025) -> float:
    """Energy tax per kWh including VAT, as it appears on a Dutch energy bill."""
    return get_energy_tax_excl_vat(year) * (1 + VAT_RATE)


def tariff_incl_energy_tax(tariff_incl_vat: float, year: int = 2025) -> float:
    """All-in fixed-contract tariff from one quoted EXCLUDING energy tax.

    Fixed-contract tariffs on `Provider` are all-in (incl. VAT and energy
    tax), but many suppliers (e.g. Vandebron) quote the delivery price incl.
    VAT and list the energy tax as a separate line. Only applies to
    consumption tariffs: no energy tax is levied on feed-in.
    """
    return tariff_incl_vat + get_energy_tax_incl_vat(year)


def get_tax_discount(year: int=2025) -> float:
    # tax discount for the whole year
    if year == 2025:
        return 635.19
    else:
        raise ValueError("Tax discount for the specified year is not available.")


# Grid operator (netbeheerder) used when none is given: the app has no DSO
# selector, so this decides the netbeheerskosten of every simulation (issue #47).
DEFAULT_DSO = 'Liander'


def get_grid_operator_fee(dso: str = DEFAULT_DSO) -> float:

    # 2025 tarrifs for the whole year
    if dso == 'Enexis':
        return 475.92
    elif dso == 'Liander':
        return 455.73
    elif dso == 'Stedin':
        return 473.76
    elif dso == 'Westland Infra':
        return 521.23
    elif dso == 'Coteq':
        return 407.64
    elif dso == 'RENDO':
        return 386.93
    

def get_tariff_period(dt) -> str:
    # Standard NL fixed-contract windows: dal = weekday nights (23:00-07:00) + entire weekend.
    if dt.weekday() >= 5:
        return "dal"
    if dt.hour >= 23 or dt.hour < 7:
        return "dal"
    return "normaal"


def battery_grid_reexport_kwh(consumption_kwh, feed_in_kwh, battery_net_kwh, round_trip_efficiency=1.0):
    """kWh per interval that was drawn from the grid, stored in the battery and
    fed back to the grid: the part that is exempt from energy tax from 2027
    when the supplier applies the battery correction (Besluit belastingen op
    milieugrondslag par. 4.11, Stcrt. 2026, 41157; see docs/cost-calculation.md).
    Solar power that passes through the battery is never exempt (it was never
    taxed on import) and never reduces the taxable import.

    Like the supplier, who reads both the smart meter and the battery, it
    works from per-interval flows: grid import (``consumption_kwh``), grid
    export (``feed_in_kwh``) and the battery system's net draw from the
    connection (``battery_net_kwh``: + charging, - discharging; recorded by
    ``Simulator``).

    Within an interval: own PV surplus goes into the battery before grid power
    does (``grid_to_battery = min(import, charge)``), and battery output that is
    exported counts as the battery's (``battery_to_grid = min(export, discharge)``).

    Across intervals the battery's content is tracked as two stocks: energy
    charged from the grid and energy charged from PV (after charge losses;
    losses split evenly over charging and discharging, like ``Battery``).
    They mix: every discharge, to the home or to the grid, takes from both in
    proportion to their share at that moment. Only the grid share of what is
    fed back to the grid is exempt; losses are never exempt.
    """
    leg = math.sqrt(round_trip_efficiency) if round_trip_efficiency > 0 else 1.0
    stored = 0.0        # kWh in the battery (after charge losses)
    grid_stored = 0.0   # part of `stored` that was charged from the grid
    exempt = []
    for imp, exp, net in zip(consumption_kwh, feed_in_kwh, battery_net_kwh):
        charge = max(net, 0.0)
        discharge = max(-net, 0.0)
        reexport = 0.0
        if charge > 0:
            stored += charge * leg
            grid_stored += min(imp, charge) * leg
        elif discharge > 0 and stored > 0:
            grid_share = min(1.0, grid_stored / stored)
            reexport = min(exp, discharge) * grid_share
            removed = min(discharge / leg, stored)
            stored -= removed
            grid_stored = max(0.0, grid_stored - removed * grid_share)
        exempt.append(reexport)
    return exempt


class Provider:
    def __init__(self, name: str, subscription_cost: float, buying_fee: float, selling_fee: float, net_metering: bool, selling_fee_net_metering: bool,
                 contract_type: str = "dynamic", normaal_tarief: float = None, dal_tarief: float = None, terugleververgoeding: float = None,
                 battery_tax_exemption: bool = False):
        self.name = name
        self.subscription_cost = subscription_cost  # yearly fixed cost in euros
        self.buying_fee = buying_fee          # cost per kWh bought for the client in euros
        self.selling_fee = selling_fee        # revenue per kWh sold back to the provider in euros
        self.net_metering = net_metering  # whether net metering applies
        self.selling_fee_net_metering = selling_fee_net_metering  # whether the provider allows to net meter the selling fee

        if contract_type not in ("dynamic", "fixed"):
            raise ValueError("contract_type must be 'dynamic' or 'fixed'.")
        if contract_type == "fixed" and (normaal_tarief is None or dal_tarief is None or terugleververgoeding is None):
            raise ValueError("Fixed contracts require normaal_tarief, dal_tarief and terugleververgoeding.")

        self.contract_type = contract_type  # 'dynamic' or 'fixed'
        self.normaal_tarief = normaal_tarief              # €/kWh incl. BTW and energiebelasting
        self.dal_tarief = dal_tarief                      # €/kWh incl. BTW and energiebelasting
        self.terugleververgoeding = terugleververgoeding  # €/kWh incl. BTW, paid for every kWh fed in
        # From 2027 a supplier MAY leave grid power that was stored in a home
        # battery and fed back out of the energy tax (no double taxation).
        # Optional per supplier, so off by default. Only affects dynamic
        # contracts without net metering; see battery_grid_reexport_kwh().
        self.battery_tax_exemption = battery_tax_exemption


    def get_fixed_costs(self, year: int=2025, time_interfal = 'yearly') -> float:

        # if year is a leap year, consider 366 days
        if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0):
            minutes_per_year = 366 * 24 * 60        
        else:
            minutes_per_year = 365 * 24 * 60

        # if time_interfal is a string:
        if isinstance(time_interfal, str):
            if time_interfal == 'yearly':
                time_interfal = minutes_per_year
            else:
                raise ValueError("time_interfal string value not recognized. Use 'yearly' or provide time interval in minutes as integer.")
        elif not isinstance(time_interfal, int):
            raise ValueError("time_interfal must be either a string ('yearly') or an integer representing minutes.")

        tax_discount = get_tax_discount(year) / minutes_per_year * time_interfal # tax discount per time interval in minutes
        grid_operator_fee = get_grid_operator_fee() / minutes_per_year * time_interfal # grid operator fee per time interval in minutes
        subscription_cost = self.subscription_cost / minutes_per_year * time_interfal # subscription cost per time interval in minutes

        total_fixed_cost = subscription_cost + grid_operator_fee - tax_discount

        return total_fixed_cost


    def battery_exempt_kwh(self, consumption_kwh, feed_in_kwh, battery_net_kwh=None, round_trip_efficiency=1.0) -> float:
        """kWh exempt from energy tax under the battery correction (0 when it
        doesn't apply: option off, net metering, or no battery flows given)."""
        if not self.battery_tax_exemption or self.net_metering or battery_net_kwh is None:
            return 0.0
        return float(sum(battery_grid_reexport_kwh(
            consumption_kwh, feed_in_kwh, battery_net_kwh, round_trip_efficiency)))

    def calculate_flexible_costs_breakdown(self, consumption_kwh, feed_in_kwh, prices_eur_per_kwh_excl_vat,
                                           battery_net_kwh=None, round_trip_efficiency=1.0) -> dict:
        total_consumption = float(sum(consumption_kwh))
        total_feed_in = float(sum(feed_in_kwh))
        exempt_kwh = self.battery_exempt_kwh(consumption_kwh, feed_in_kwh, battery_net_kwh, round_trip_efficiency)

        if self.net_metering:
            marktprijs_inkoop = (1 + VAT_RATE) * sum(
                c * p for c, p in zip(consumption_kwh, prices_eur_per_kwh_excl_vat)
            )
            net_consumption = max(0.0, total_consumption - total_feed_in)
            energiebelasting = (1 + VAT_RATE) * net_consumption * get_energy_tax_excl_vat()
            energiebelasting_kwh = net_consumption
        else:
            marktprijs_inkoop = (1 + VAT_RATE) * sum(
                c * p for c, p in zip(consumption_kwh, prices_eur_per_kwh_excl_vat)
            )
            # Gross import per interval, minus grid power that only passed
            # through the battery back to the grid (0 unless the option is on).
            energiebelasting_kwh = total_consumption - exempt_kwh if exempt_kwh else total_consumption
            energiebelasting = (1 + VAT_RATE) * energiebelasting_kwh * get_energy_tax_excl_vat()

        leveranciersopslag_inkoop = total_consumption * self.buying_fee
        leveranciersopslag_verkoop = total_feed_in * self.selling_fee

        teruglevering_opbrengst = (1 + VAT_RATE) * sum(
            f * p for f, p in zip(feed_in_kwh, prices_eur_per_kwh_excl_vat)
        )

        total_flexible = (
            marktprijs_inkoop
            + energiebelasting
            + leveranciersopslag_inkoop
            + leveranciersopslag_verkoop
            - teruglevering_opbrengst
        )

        return {
            "marktprijs_inkoop": marktprijs_inkoop,
            "energiebelasting": energiebelasting,
            "leveranciersopslag_inkoop": leveranciersopslag_inkoop,
            "leveranciersopslag_verkoop": leveranciersopslag_verkoop,
            "teruglevering_opbrengst": teruglevering_opbrengst,
            "total_flexible": total_flexible,
            "total_consumption_kwh": total_consumption,
            "total_feed_in_kwh": total_feed_in,
            "energiebelasting_kwh": energiebelasting_kwh,
            "energiebelasting_vrijgesteld_kwh": exempt_kwh,
        }

    def calculate_flexible_costs(self, consumption_kwh, feed_in_kwh, prices_eur_per_kwh_excl_vat) -> float:
        bd = self.calculate_flexible_costs_breakdown(consumption_kwh, feed_in_kwh, prices_eur_per_kwh_excl_vat)

        print(f"total_consumption: {bd['total_consumption_kwh']} kWh")
        print(f"total_feed_in: {bd['total_feed_in_kwh']} kWh")
        print(f"stroom_inkoop: {bd['marktprijs_inkoop'] + bd['energiebelasting']}")
        print(f"kosten_stroom_inkoop: {bd['leveranciersopslag_inkoop']}")
        print(f"stroom_terugleveren_niet_te_salderen: {bd['teruglevering_opbrengst']}")
        print(f"total flexible cost {bd['total_flexible']}")

        return bd["total_flexible"]

    def calculate_fixed_costs_breakdown(self, consumption_kwh, feed_in_kwh, datetime_index) -> dict:
        normaal_kwh = 0.0
        dal_kwh = 0.0
        for c, dt in zip(consumption_kwh, datetime_index):
            if get_tariff_period(dt) == "dal":
                dal_kwh += c
            else:
                normaal_kwh += c

        total_feed_in = float(sum(feed_in_kwh))

        normaal_kosten = normaal_kwh * self.normaal_tarief
        dal_kosten = dal_kwh * self.dal_tarief
        teruglevering_opbrengst = total_feed_in * self.terugleververgoeding

        total_flexible = normaal_kosten + dal_kosten - teruglevering_opbrengst

        return {
            "normaal_kosten": normaal_kosten,
            "dal_kosten": dal_kosten,
            "teruglevering_opbrengst": teruglevering_opbrengst,
            "total_flexible": total_flexible,
            "total_consumption_kwh": normaal_kwh + dal_kwh,
            "total_feed_in_kwh": total_feed_in,
            "normaal_kwh": normaal_kwh,
            "dal_kwh": dal_kwh,
        }

    def calculate_costs_breakdown(self, consumption_kwh, feed_in_kwh, datetime_index, prices_eur_per_kwh_excl_vat=None,
                                  battery_net_kwh=None, round_trip_efficiency=1.0) -> dict:
        # Fixed contracts: the energy tax is baked into the all-in tariffs, so
        # the battery correction is not modelled for them (see the docs).
        if self.contract_type == "fixed":
            return self.calculate_fixed_costs_breakdown(consumption_kwh, feed_in_kwh, datetime_index)
        return self.calculate_flexible_costs_breakdown(consumption_kwh, feed_in_kwh, prices_eur_per_kwh_excl_vat,
                                                       battery_net_kwh, round_trip_efficiency)

    def calculate_costs_total(self, consumption_kwh, feed_in_kwh, datetime_index, prices_eur_per_kwh_excl_vat=None,
                              battery_net_kwh=None, round_trip_efficiency=1.0) -> float:
        return self.calculate_costs_breakdown(consumption_kwh, feed_in_kwh, datetime_index, prices_eur_per_kwh_excl_vat,
                                              battery_net_kwh, round_trip_efficiency)["total_flexible"]

    def calculate_dynamic_bill(self, consumption_kwh, feed_in_kwh, prices_eur_per_kwh_excl_vat, dso: str = DEFAULT_DSO) -> float:
        netbeheerskosten = get_grid_operator_fee(dso)
        abonnementskosten = self.subscription_cost
        vermindering_belasting = get_tax_discount(year=2025)

        print("=== DYNAMIC BILL CALCULATION ===")
        print(f"netbeheerskosten: {netbeheerskosten}")
        print(f"abonnementskosten: {abonnementskosten}")
        print(f"vermindering_belasting: {vermindering_belasting}")

        total_cost = (
            netbeheerskosten
            +abonnementskosten
            -vermindering_belasting
            +self.calculate_flexible_costs(consumption_kwh, feed_in_kwh, prices_eur_per_kwh_excl_vat)
        )
        print(f"TOTAL COST FOR THE YEAR: {total_cost} EUR")
        return total_cost


def get_providers():
    providers = {}
    Zonneplan = Provider(
        name="Zonneplan",
        subscription_cost=75,  # yearly fixed cost in euros
        buying_fee=0.0199892,  # cost per kWh bought for the client in euros incl btw
        selling_fee=0.0199892,      # cost per kWh sold for the client in euros incl btw
        net_metering=False,     # whether net metering applies
        selling_fee_net_metering=True  # whether the provider allows to net meter the selling fee
    )
    providers["Zonneplan"] = Zonneplan

    return providers


if __name__ == "__main__":
    providers = get_providers()
    zonneplan = providers["Zonneplan"]
    
    zonneplan.calculate_dynamic_bill(
        consumption_kwh=[2500, 0],
        feed_in_kwh=[0.0, 500],
        prices_eur_per_kwh_excl_vat=[0.0851, 0.0641]
    )
