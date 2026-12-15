# How costs are calculated

JortApp estimates a full-year electricity bill twice — once for the situation as measured
(no battery) and once for each simulated battery — and reports the difference as "savings."
Both bills are built from the same two ingredients:

- **Fixed annual costs**, independent of how much energy you use.
- **Flexible costs**, driven by every 15-minute interval's consumption, feed-in, and market price.

All formulas below live in [`energy_providers.py`](../energy_providers.py) (`Provider` class and
the tariff constant functions) and are orchestrated by [`billing.py`](../billing.py)'s
`BillingEngine`. `BillingEngine.calculate_bill_breakdown()` returns every line item shown in the
app's "Kostenopbouw" tables, so the code and the UI use exactly the same numbers.

## Fixed annual costs

| Component | Source | 2025 value |
|---|---|---|
| Abonnementskosten (subscription) | `Provider.subscription_cost` — user input | e.g. €75/year |
| Netbeheerskosten (grid operator fee) | `get_grid_operator_fee(dso)` | €455.73/year (Liander, the default) |
| Belastingvermindering (tax credit) | `get_tax_discount(year)` | −€635.19/year |

```
fixed_costs = abonnementskosten + netbeheerskosten − belastingvermindering
```

The tax credit (`belastingvermindering`) is the standard Dutch flat rebate every private
electricity connection receives, applied once regardless of consumption. The grid operator fee
is a flat annual amount set by your DSO (distribution system operator), not usage-based.

> **Important:** `BillingEngine.calculate_bill()` always uses the **full-year** value of these
> three components — it does not prorate them to the length of the data you uploaded. If you
> simulate three months instead of a full year, the fixed-cost portion of the bill will still
> reflect a full year, which will skew any total-bill comparison for partial-year datasets. The
> flexible costs below scale correctly with however much data you provide; the fixed costs do
> not. See [Assumptions & limitations](assumptions-and-limitations.md).

## Flexible costs (per interval)

Every 15-minute interval contributes to five running totals, each summed over the whole
dataset and computed by `Provider.calculate_flexible_costs_breakdown()`:

1. **Marktprijs inkoop** (wholesale purchase cost) — you pay the ENTSO-E day-ahead price for
   every kWh you draw from the grid, VAT included. ENTSO-E publishes prices in UTC (hourly until
   October 2025, per quarter-hour after); the app converts them to local time and gives each
   quarter-hour of your meter data the price of the hour or quarter-hour it falls in
   (`data_loader.prices_to_local_quarter_hours()`):
   ```
   marktprijs_inkoop = (1 + 21% VAT) * Σ(consumption_kwh[t] * day_ahead_price[t])
   ```
2. **Energiebelasting** (energy tax) — a flat €0.10154/kWh excl. VAT (2025, the same rate for
   brackets 0–2,900 and 2,901–10,000 kWh), so €0.1229/kWh incl. VAT as it appears on a 2025
   energy bill. VAT is added on top. **This is where net metering (salderingsregeling) changes the outcome** — see
   below.
3. **Leveranciersopslag inkoop** (supplier purchase mark-up) — `Provider.buying_fee` per kWh
   consumed. Entered in the app **VAT-inclusive**, so it's added as-is (unlike the wholesale
   price, which is VAT-excl. and gets `* 1.21` applied explicitly).
4. **Leveranciersopslag teruglevering** (supplier feed-in mark-up) — `Provider.selling_fee`
   per kWh exported, also VAT-inclusive, and also a *cost* (it reduces your feed-in revenue).
5. **Teruglevering opbrengst** (feed-in revenue) — you're paid the day-ahead price for every kWh
   exported, VAT included:
   ```
   teruglevering_opbrengst = (1 + 21% VAT) * Σ(feed_in_kwh[t] * day_ahead_price[t])
   ```

```
flexible_costs = marktprijs_inkoop + energiebelasting
                + leveranciersopslag_inkoop + leveranciersopslag_verkoop
                − teruglevering_opbrengst

total_bill = fixed_costs + flexible_costs
```

Day-ahead prices can be negative (common on windy, sunny days with low demand). Nothing in the
formulas clips negative prices, so in principle `marktprijs_inkoop` or
`teruglevering_opbrengst` can each go negative for an interval — this is a realistic feature of
dynamic contracts, not a bug.

### Net metering vs. gross accounting

`Provider.net_metering` controls how `energiebelasting` is computed — the single most
financially significant switch in the codebase:

- **`net_metering=True`** (salderingsregeling): tax is levied on **net annual consumption**,
  i.e. `max(0, total_consumption − total_feed_in)`. Feed-in can fully cancel out consumption for
  tax purposes, exactly like the current Dutch net-metering scheme.
- **`net_metering=False`** (dynamic contract, the scheme phasing in from 2027): tax is levied on
  **gross consumption** — every kWh you import is taxed, even if you exported just as much
  somewhere else in the year.

The purchase price, supplier mark-ups, and feed-in revenue are calculated identically either
way; only the tax base changes.

**The web app always builds its `Provider` with `net_metering=False`** (`app.py`) — it only ever
models the post-salderingsregeling world described in the landing page text (for both dynamic
and fixed contracts),
even though `Provider` itself supports both regimes. There's currently no UI toggle to evaluate
the net-metering scenario. `Provider` also accepts a `selling_fee_net_metering` flag, but it is
not read anywhere in the cost formulas yet — it's reserved for a possible future
net-metering-specific selling-fee rule.

### No double energy tax on battery power (from 2027, optional)

When the salderingsregeling ends on 1 January 2027, a home battery that charges from the grid and
later feeds that energy back would pay energy tax on the import while the energy is never used in
the home. A beleidsbesluit of 7 December 2026 (Stcrt. 2026, 41157, adding §4.11 to the Besluit
belastingen op milieugrondslag, in force 1 January 2027) lets the energy supplier leave that energy
out of the tax base. Sources:
[news item](https://www.rijksoverheid.nl/actueel/nieuws/2026/12/07/dubbele-belasting-thuisbatterijen-te-voorkomen-vanaf-2027),
[Kamerbrief](https://open.overheid.nl/documenten/1370e6d1-ac14-4d65-a67c-0d9d442c7270/file),
[besluit](https://zoek.officielebekendmakingen.nl/stcrt-2026-41157.html). What the rule says:

- Only electricity **taken from the grid, stored in the home battery and fed back to the grid** via
  the same connection is exempt. Grid power that is stored and later used in the home stays taxed.
  Solar power that passes through the battery is not exempt from anything: it was never taxed on
  import, so it must not reduce the taxable import either.
- How it works in practice: the supplier (who pays the tax) reads **both the smart meter and the
  battery**, works out from those readings which energy went from the grid into the battery and back
  to the grid, and simply doesn't charge energy tax on that. There is no refund procedure and the
  grid operator plays no part.
- Conditions: a smart meter, adequate measurement of what goes into and out of the battery, settled
  per interval of at most a quarter-hour, and anomaly/fraud detection by the supplier.
- It is **optional for suppliers** and there is no prescribed method; some may apply it from
  1 January 2027, others later.

In the code this is `Provider.battery_tax_exemption` (default `False`). When it is on, the contract
is dynamic and `net_metering=False`, `calculate_flexible_costs_breakdown()` taxes

```
energiebelasting_kwh = total_consumption − exempt_kwh
energiebelasting     = (1 + 21% VAT) * energiebelasting_kwh * energy_tax
```

where `exempt_kwh` comes from `energy_providers.battery_grid_reexport_kwh()`. Like the supplier, it
works from the meter and battery flows per quarter-hour: `Simulator.run()` records `battery_net_kwh`
(what the battery system took from (+) or gave to (−) the connection) and
`SimulationResult.round_trip_efficiency`, and `BillingEngine` passes both on. The baseline has no
battery, so it is never affected. The breakdown reports the exempt volume as
`energiebelasting_vrijgesteld_kwh`; in the Kostenopbouw the energiebelasting row simply shows fewer
kWh.

The rule gives no formula, so this is how the app follows the energy:

- **Within a quarter-hour:** own PV surplus goes into the battery before grid power does
  (`grid_to_battery = min(import, battery charge)`), and battery output that is exported counts as
  the battery's export (`battery_to_grid = min(export, battery discharge)`).
- **Across quarter-hours:** the battery's content is kept as two stocks, energy charged from the grid
  and energy charged from PV (losses split evenly over charging and discharging, like `Battery`).
  They mix: every discharge, to the home or to the grid, takes from both **in proportion to their
  share** at that moment. Only the grid share of what is fed back is exempt. Example: 2 kWh from the
  grid plus 2 kWh from PV in the battery, then 2 kWh fed back → 1 kWh exempt.
- **Losses stay taxed:** only energy that actually reaches the grid is exempt.
- **Not for fixed contracts:** their tariffs have the tax baked in, so the option has no effect
  there; nor with `net_metering=True`, where saldering already avoids the double tax.
- The 2025 energy tax rate is still used (the 2027 rate isn't in the app), and the small standby
  draw of an empty battery is treated like charging from the grid.

In the app the option is a checkbox under "🎛️ Aansturing" that only appears with "Kosten Optimaal
(MPC)" (off by default; PV Prioriteit never feeds battery energy to the grid, so it can't gain). It
is set on every provider in the comparison. The MPC also takes it into account, see
[Optimization & control](optimization-and-control.md#no-double-energy-tax-on-battery-power-optional).

## Vast contract (fixed contract)

`Provider.contract_type` can be `"dynamic"` (everything above) or `"fixed"`. Under a fixed
contract the flexible costs are computed by `Provider.calculate_fixed_costs_breakdown()` instead
of `calculate_flexible_costs_breakdown()` — `Provider.calculate_costs_breakdown()` /
`calculate_costs_total()` dispatch to the right one based on `contract_type`, so `billing.py`
never branches on it itself.

- **Normaaltarief / daltarief** — every 15-minute interval of consumption is priced at
  `Provider.normaal_tarief` or `Provider.dal_tarief` depending on when it falls, via
  `get_tariff_period(dt)`:
  - **Dal**: weekdays 23:00–07:00, plus the entire weekend (Saturday and Sunday, all day).
  - **Normaal**: weekdays 07:00–23:00.
- **Terugleververgoeding** — every exported kWh is paid at a single flat
  `Provider.terugleververgoeding` rate, regardless of when it was exported. There is **no net
  metering (saldering)** for fixed contracts in this tool — feed-in never offsets the
  normaal/dal consumption total, it's only ever paid out separately.
- **Tariffs are all-in**: `normaal_tarief`, `dal_tarief`, and `terugleververgoeding` are entered
  VAT-inclusive and already include energiebelasting. Unlike the dynamic contract, there is no
  separate `energiebelasting` line in the fixed-contract cost breakdown — it's baked into the two
  per-kWh rates.
- **Required: incl. or excl. energiebelasting.** Many suppliers (e.g. Vandebron) quote the
  normaal/dal delivery price incl. VAT but list energiebelasting as a separate line, so entering
  those prices directly would leave out ~€0.13/kWh. The app therefore requires the user to state,
  per fixed contract, whether the entered normaal/dal tariffs include energiebelasting (no
  default; "Start Simulatie" stays disabled until chosen). For "exclusief",
  `energy_providers.tariff_incl_energy_tax()` adds `get_energy_tax_incl_vat()` to the normaal and
  dal tariffs before they reach `Provider`. The terugleververgoeding is never adjusted: no
  energiebelasting is levied on feed-in.

```
flexible_costs = normaal_kwh * normaal_tarief + dal_kwh * dal_tarief
                − total_feed_in_kwh * terugleververgoeding

total_bill = fixed_costs + flexible_costs
```

Fixed annual costs (abonnementskosten, netbeheerskosten, belastingvermindering) are computed
identically for both contract types — `Provider.get_fixed_costs()` is contract-type-agnostic.

Because "Kosten Optimaal (MPC)" optimizes battery charge/discharge against the dynamic day-ahead
price, that price signal no longer reflects what the customer actually pays under a fixed
contract. `app.py` therefore only offers "PV Prioriteit" as a strategy when "Vast contract" is
selected.

## How "savings" are computed

The baseline bill uses the meter data exactly as recorded (no battery): `adjusted_consumption`
and `adjusted_production` are derived directly from `teruglevering − verbruik`, with no battery
in the loop. Each simulated bill uses the same formulas but with the battery-adjusted
`adjusted_consumption`/`adjusted_production` columns that `Simulator.run()` produces (see
[Optimization & control](optimization-and-control.md)). Savings are simply
`baseline_bill − simulated_bill`.

With the **Handelen** strategy no battery is simulated. The bill without battery is computed as
above; the bill "with battery" is that bill minus an estimate of the trading benefit from published
figures, scaled to the data period (see
[Optimization & control](optimization-and-control.md#handelen-an-estimate-from-published-figures-trading_estimatepy)).
With several providers, every contract gets the same estimated benefit.

## No-battery mode (current costs only)

The third "Batterijconfiguratie" choice in the sidebar, **Geen batterij (alleen huidige kosten)**,
skips the battery simulation altogether. The app still fetches the day-ahead prices and builds
the same baseline as above (`teruglevering − verbruik` netted per interval), and bills it with the
same `BillingEngine`. The results show the yearly cost of the current situation, its Kostenopbouw
and the grid import/export volumes; savings, battery cycles, SoC charts and the strategy selector
are hidden because they don't apply. With several providers, `compare_providers()` is called with
an empty list of battery results, so the comparison shows only each contract's cost without
battery (no savings). The CSV downloads and the PDF report work in this mode too.

## Comparing energy providers

In the sidebar's "💶 Energieleverancier" section you can add more than one contract
("➕ Leverancier toevoegen"), each with its own name, contract type (dynamic or fixed), fixed
delivery costs per year, and either the supplier mark-ups (dynamic) or the normaal-/daltarief and
terugleververgoeding (fixed). Every provider is billed with exactly the formulas above.

**The battery is simulated once, not once per provider.** The baseline and every battery
simulation produce one `SimulationResult` each; `billing.compare_providers()` then bills those same
results under every provider (a `BillingEngine` per provider). What the battery does therefore
does not depend on which provider you look at:

- **PV Prioriteit** never looks at prices or fees, so its dispatch is the same for every contract
  anyway.
- **Kosten Optimaal (MPC)** does use the provider: `Controller_MPC` adds `buying_fee`,
  `selling_fee` and the energy tax to the day-ahead price in its objective. With several
  providers, **Leverancier 1 (the first one in the list) drives the MPC dispatch**, and the other
  providers are billed on that same dispatch. For a provider with different mark-ups an
  optimizer tuned to that provider could do slightly better, so the comparison slightly favours
  Leverancier 1 under MPC. Leverancier 1 also decides which strategies are offered: if it is a
  fixed contract, only PV Prioriteit is available.

Per provider, `compare_providers()` returns the bill without battery, the bill with each battery,
and `savings = bill_without_battery − bill_with_battery` **within that provider**. All amounts
come both including and excluding the fixed annual costs; the savings are the same either way,
because one provider's fixed costs are identical with and without a battery.

In the app, Leverancier 1 is still the one shown in the existing overview and Kostenopbouw (so
with a single provider nothing changes). With two or more providers an extra "Vergelijking
energieleveranciers" section appears:

- **Handmatige batterijen:** grouped bar charts of yearly cost (without battery and with each
  battery) and of savings per provider, plus a table with the same numbers (CSV download).
- **Batterijgrootte vergelijking:** the existing size charts stay for Leverancier 1; the comparison
  section adds one line per provider for yearly cost (0 kWh = no battery) and savings versus
  battery size at 90% efficiency, plus a table with every provider × size × efficiency
  combination (CSV download).

Both also name the cheapest provider/battery combination. The "Vaste kosten meenemen" toggle
applies to the comparison too.

Below the summary table, **Kostenopbouw per leverancier** shows the itemised bill of every provider
side by side (fixed costs, market price, energy tax and mark-ups for a dynamic contract;
normaal-/daltarief and terugleververgoeding for a fixed one; then the total), taken from the
breakdowns `compare_providers()` returns. There is one column per provider without a battery and
with each battery; in the size sweep only the 90%-efficiency sizes are included, to keep it
readable. Because the two contract types have different cost items, the table holds the union of
both, with "—" where an item doesn't belong to that contract (empty cells in the CSV download).
The feed-in rows share one line ("Teruglevering opbrengst / Terugleververgoeding"). The PDF report
contains the same table, split into one table per provider when it would be too wide for a page.
In the no-battery mode it has one column per provider.

## Where the constants live

`energy_providers.py` hardcodes 2025 tariffs and a small set of DSOs (Enexis, Liander, Stedin,
Westland Infra, Coteq, RENDO). `get_energy_tax_excl_vat()` and `get_tax_discount()` raise a
`ValueError` for any year other than 2025 — there's no multi-year tariff table yet. The web app
never lets the user pick a DSO, so the default `DEFAULT_DSO = 'Liander'` (used by
`BillingEngine` and `Provider.get_fixed_costs()`) is what every simulation actually uses. To add a new year or DSO, extend the constant-returning functions in
`energy_providers.py`.
