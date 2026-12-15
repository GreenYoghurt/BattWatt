# How the battery is controlled

Every strategy — PV self-consumption, price-quantile, or MPC — is a `Controller` that gets
called once per 15-minute interval and returns two numbers: how much energy it *wants* to send
to the battery (`to_battery`) and how much it *wants* to pull out (`from_battery`). Controllers
never touch the battery directly. `Simulator.run()` (the only place grid flow is computed —
see `CLAUDE.md`) passes those intentions to `Battery.step()`, which enforces the real physical
limits (capacity, charge/discharge power, round-trip efficiency) and reports back what actually
happened. The simulator then derives that interval's grid import/export from the fixed formula:

```
net_grid_energy = (production − consumption) − (to_battery − from_battery) + (to_grid − from_grid)
```

So a controller can ask for more than the battery can physically deliver — the shortfall simply
spills to the grid, exactly as it would with a real inverter. This split (strategy layer vs.
physics layer) is why every controller below can be described purely in terms of *decisions*,
without worrying about capacity or power limits — those are enforced identically underneath
regardless of which controller is active.

## PV self-consumption (`Controller_PV`)

The default, simplest strategy. Exposed in the web app as "PV Prioriteit."

1. Whatever consumption and production overlap in the same interval nets out directly (this
   happens regardless of the battery, and always happens first).
2. Leftover PV production (`net_energy > 0`) charges the battery, up to whichever is smaller:
   the remaining capacity (accounting for charge efficiency) or the max charge power.
3. A leftover deficit (`net_energy < 0`) discharges the battery, up to whichever is smaller: the
   stored energy (accounting for discharge efficiency) or the max discharge power.

It never charges from the grid and never discharges to the grid — it has no notion of price, so
it can't do arbitrage. It simply maximizes how much of your own solar you use yourself.

## Price-quantile rule-based (`Controller_price`)

Available at the simulation-engine/CLI level (`example.py`, the test suite) but **not currently
exposed in the web app's strategy selector**.

Each day is split into thresholds using the 20th and 80th percentile of that day's day-ahead
prices (`threshold_low`, `threshold_high`). Per interval:

- **Price ≤ daily 20th percentile:** charge as much as possible — first from any excess PV,
  then from the grid.
- **Price ≥ daily 80th percentile:** discharge as much as possible — first to cover home
  consumption (avoiding an expensive import), then export the rest to the grid.
- **Otherwise ("mid-price"):** fall back to pure self-consumption, identical to
  `Controller_PV` — buffer excess PV in, or cover a deficit from what's stored, but never trade
  with the grid.

Because the thresholds are computed per calendar day, this strategy only ever compares a moment
to *that day's own* price spread — it has no sense of "today is cheap relative to yesterday."

## Model Predictive Control (`Controller_MPC`)

Exposed in the web app as "Kosten Optimaal (MPC)." Builds and solves a linear program with
[Pyomo](https://www.pyomo.org/) + the [HiGHS](https://highs.dev/) solver (`appsi_highs`, via the
`highspy` package) over a rolling look-ahead window, re-solving periodically rather than every
step for performance.

### Decision variables (per timestep `t` in the horizon)

| Variable | Meaning | Bounds |
|---|---|---|
| `to_battery[t]` | energy sent to the battery | `0 … max_charge_kw * duration_hours` |
| `from_battery[t]` | energy drawn from the battery | `0 … max_discharge_kw * duration_hours` |
| `soc[t]` | state of charge | `0 … capacity_kwh` |
| `grid_import[t]` | energy bought from the grid | `≥ 0` |
| `grid_export[t]` | energy sold to the grid | `≥ 0` |

### Constraints

- **Energy balance**, every interval:
  `production + grid_import + from_battery == consumption + grid_export + to_battery`
- **State of charge**, carried forward with the same efficiency convention as the physical
  battery:
  `soc[t] = soc[t-1] + to_battery[t-1] * eta_charge − from_battery[t-1] / eta_discharge`

  This is a linear re-implementation of the same math as `Battery._charge()`/`_discharge()` —
  necessary to keep the model a linear program — not a call into the `Battery` class itself. In
  practice the two stay consistent because both apply `eta_charge` on the way in and divide by
  `eta_discharge` on the way out.

### Objective

Minimize total cost over the horizon:

```
buy_price[t]  = (day_ahead_price[t] + buying_fee + energy_tax) * (1 + 21% VAT)
sell_price[t] = (day_ahead_price[t] − selling_fee) * (1 + 21% VAT)

cost = Σ [ grid_import[t] * buy_price[t] − grid_export[t] * sell_price[t]
         + (to_battery[t] + from_battery[t]) * degradation_cost ]
```

The `degradation_cost` term (default `0.001` €/kWh of throughput) is a soft penalty that
discourages the optimizer from cycling the battery for negligible arbitrage gains — it is a
tunable heuristic, not a calibrated battery-wear or warranty model.

**The optimizer's internal price model always taxes gross grid import** — it does not thread
`Provider.net_metering` through `buy_price`/`sell_price` at all. Since the app always builds its
`Provider` with `net_metering=False` anyway (see
[Cost calculation](cost-calculation.md#net-metering-vs-gross-accounting)), this is consistent
with what the app actually bills today, but a net-metering-enabled `Provider` passed to
`Controller_MPC` from a script would still optimize as if taxed on gross import while
`BillingEngine` bills it on net import — the two would disagree. The optional 2027 battery
correction below is the only exception to "always taxes gross import".

### No double energy tax on battery power (optional)

With `battery_tax_exemption` on (by default taken from `provider.battery_tax_exemption`, which the
app sets from the "Geen dubbele energiebelasting op batterijstroom" checkbox; never with net
metering), grid power that the battery feeds back is not taxed (see
[Cost calculation](cost-calculation.md#no-double-energy-tax-on-battery-power-from-2027-optional)).
That makes charging from the grid to sell later much more attractive, so the LP gets three extra
variables per step:

| Variable | Meaning |
|---|---|
| `grid_to_battery[t]` | battery charge that came from the grid: `≤ grid_import[t]`, `≤ to_battery[t]` |
| `reexport[t]` | grid-charged battery energy fed back: `≤ grid_export[t]`, `≤ from_battery[t]` |
| `grid_soc[t]` | grid-charged energy in the battery: `≤ soc[t]` |

```
grid_soc[t] ≤ grid_soc[t-1] + grid_to_battery[t-1] * eta_charge − reexport[t-1] / eta_discharge
reexport[t] / eta_discharge ≤ grid_soc[t]

cost = (as above) − Σ reexport[t] * energy_tax * (1 + 21% VAT)
```

`≤` in the first line lets grid-charged energy also go to the home (then it stays taxed); the cap
`grid_soc ≤ soc` makes that happen once the battery runs low. PV-charged energy never earns the
refund. Each solve starts from the `grid_soc` the previous plan had for that moment (capped by the
actual SoC). With the option off none of this is added, so the default model and its results are
unchanged.

**The LP is an approximation of the billing rule.** Billing mixes grid and PV energy in the battery
proportionally (see [Cost calculation](cost-calculation.md#no-double-energy-tax-on-battery-power-from-2027-optional)).
That is a product of two decision variables (share × discharge), which a linear program can't
express, so the LP may instead choose which stock a discharge comes from. When PV and grid energy
share the battery, it slightly overvalues the correction; the bill always uses the proportional rule,
so reported costs and savings are not overstated. On the test year (`tests/test_mpc_e2e.py` setup)
the MPC planned with 2,135 kWh of re-exported grid energy and the bill exempted 1,776 kWh. Switching
the option on raised the cycles from about 212 to 364 and lowered the variable cost from €85.57 to
−€4.97 (about €91), because the battery now also trades with the grid.

### Horizon, re-optimization, and plan caching

The app calls `Controller_MPC` with `horizon_hours=24.0` and `reoptimize_every_hours=12.0`: each
solve looks 24 hours ahead, and a fresh solve is only triggered once every 12 hours. Between
solves, decisions for every remaining step in the current plan are served from an in-memory
`plan_cache` keyed by timestamp, computed once at solve time — the LP is not re-solved at every
15-minute step. This is purely a performance optimization; it does not change what a full
step-by-step re-solve would decide, since the plan for the full horizon was already computed.

If the solver fails, or fewer than two steps remain in the data, the controller falls back to a
pass-through (`return production, consumption`) — no battery use for that step.

When several energy providers are configured in the app, the battery is still simulated only once:
`Controller_MPC` receives the **first** provider (Leverancier 1), and the other providers are billed
on that same dispatch (see [Comparing energy providers](cost-calculation.md#comparing-energy-providers)).

### Perfect foresight

`Controller_MPC` builds its horizon directly from `self.full_df` — the actual historical
consumption, production, and price data for the upcoming window, not a forecast. In other
words, it optimizes as if it had a perfect crystal ball for the next 24 hours, every 12 hours.
Real-world forecast error (weather, load, and price-forecast uncertainty) is not modeled at all.
This is why the app shows a **"Realistische Besparing (80%)"** figure alongside the raw MPC
savings estimate: a flat 20% derating applied in `app.py`, not derived from any forecast-error
model — just a rule-of-thumb caution that a real deployed controller would capture less than the
theoretical optimum. See [Assumptions & limitations](assumptions-and-limitations.md).

## Handelen: an estimate from published figures (`trading_estimate.py`)

Exposed in the web app as "Handelen (schatting)", only with a dynamic
contract (trading services require one). **It is not a controller and nothing is simulated.**
Trading services such as Zonneplan, Frank Energie and Tibber steer the battery across several
markets at once (day-ahead, intraday, and TenneT's balancing markets: imbalance, aFRR, FCR), may add
grid-congestion payments, and settle the proceeds on the energy bill, usually keeping part as a fee.
The app has no imbalance or reserve prices and no view of their algorithms or fees, so it can't
simulate this. Instead it applies what these services and independent testers publish:

| Source | Published | € per kWh capacity per year | Kind |
|---|---|---|---|
| [Zonneplan](https://www.zonneplan.nl/thuisbatterij/opbrengst) | avg. €300 / €475 / €606 over 6 months for 10 / 15 / 20 kWh (page May 2026) | 60–63 | provider average |
| [Frank Energie](https://www.frankenergie.nl/nl/thuisbatterij/vergelijken) | 2025 results per battery model; [€1,298/yr estimate for 20 kWh](https://www.frankenergie.nl/nl/slimme-diensten/slim-handelen) | 22–53 (results), 65 (estimate) | provider average / claim |
| [Tibber](https://solarmagazine.nl/nieuws-zonne-energie/i44608/) | ~€1,020 price optimisation + ~€550 Grid Rewards per year, 15–20 kWh (Aug 2026) | 79–105 | claim |
| [Eneco + Sessy trial](https://solarmagazine.nl/nieuws-zonne-energie/i43577/) | avg. €195/yr paid out, ~100 homes, 5 kWh | 39 | measured |
| [Vereniging Eigen Huis test](https://radar.avrotros.nl/artikel/hoeveel-levert-een-thuisbatterij-nu-echt-op-62333) | up to €900/yr with 20 kWh (Feb 2026) | ≤45 | measured (best case) |

Frank's results are given "per kW"; they were read as per kW of inverter power (dividing by kWh
contradicts Frank's own yearly estimate). Fees and revenue shares are not published (Frank's
2024–2025 payouts are after its service fee; Tibber says profits are shared).

From these, `estimate_trading(battery, period_days)` uses a **range of €25 (low), €50 (central) and
€75 (high) per kWh capacity per year** (2025–2026 conditions, incl. VAT):

- central: where the measured averages of Zonneplan and Frank cluster;
- high: good years and high-power batteries (Tibber's claim is not used as the central value);
- low: power-limited batteries and partial control.

```
power_factor = min(1, (min(max_charge_kw, max_discharge_kw) / capacity_kwh) / 0.25)
benefit_year = capacity_kwh * power_factor * {25, 50, 75}
benefit      = benefit_year * period_days / 365      # the data period, like the bill's flexible costs
cost_with_battery = cost_without_battery − benefit
```

The power factor reflects that published results come from batteries of about 0.25–0.5 kW per kWh;
a slower battery trades less per kWh. Efficiency and standby draw are ignored, since the published
figures don't break results down by them. The benefit is **not added to** a PV Prioriteit
simulation: the published figures usually already include some own-use of solar power, so that
would count it twice.

**No automatic update, and why.** Checked December 2026:

- Frank Energie's public GraphQL API (`graphql.frankenergie.nl`) serves market prices without login, but
  its battery results (`smartBatteries`, `smartBatterySummary`, …) need a logged-in user.
- Tibber's API needs a token for everything.
- Zonneplan only shows a static average on its website.
- The crowd-sourced overview mijnbatterij.nl has monthly results per provider, but through undocumented
  endpoints whose `robots.txt` disallows automated access.

So the figures are maintained by hand (`PUBLISHED_FIGURES`, with `FIGURES_CHECKED_ON` shown in the UI).
The results page and the PDF link to the live overviews (`LIVE_OVERVIEWS`) and to mijnbatterij.nl's
monthly results for **each month the meter data covers** (`month_overview_links()`), so users can check
the same period themselves.

**Same period as the other simulations.** The bill without battery, and every PV/MPC run, covers exactly
the meter-data period. The trading estimate does too: `benefit = benefit_year × period_days / 365`,
using the number of quarter-hours in the data. No open source publishes monthly figures, so this is a
**yearly average spread evenly over the period**: seasons are not reflected. `period_note()` says so in
the UI and the PDF, and warns when the data covers less than about 11 months, because trading revenue
is clearly seasonal (summer and autumn usually higher than winter). If mijnbatterij.nl ever agrees to
API use, its monthly medians per provider would allow a per-month estimate for the actual period.

**How it differs from the other strategies.** PV Prioriteit and MPC are simulations with the user's
own consumption, PV and quarter-hourly day-ahead prices. MPC trades with the grid, but only on the
day-ahead market and with perfect foresight. Handelen uses the meter data only for the bill without a
battery; the battery's benefit comes from published figures and does not depend on the user's
consumption or solar panels.

**In the app.**

- **Handmatige batterijen:** one estimate per configured battery.
- **Batterijgrootte vergelijking:** one estimate per sweep size (5, 10, 15 and 20 kWh with the standard
  Bliq power ratings) and a chart of the range against size. Efficiency is not varied, because
  the figures don't depend on it, so the 12-combination grid would only repeat itself.
- **Several providers:** each contract's cost without a battery minus the same estimate.
- **The results page:** an explanation in Dutch (how trading works, the method, the
  differences, the uncertainty and the source table), the CSV download and the PDF report
  (`report.py`) all mark it as an estimate, not a simulation.
- The "geen dubbele energiebelasting" option is MPC-only and is not offered here.
