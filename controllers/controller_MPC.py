import threading

import pandas as pd
import pyomo.environ as pyo
from pyomo.opt import SolverFactory
from .controller_PV import BaseController
from energy_providers import get_energy_tax_excl_vat, VAT_RATE

# One solve at a time per process. Pyomo's HiGHS interface redirects the
# process-wide stdout/stderr file descriptors around every solve
# (pyomo.common.tee.capture_output). Two solves overlapping in different
# threads - e.g. two Streamlit sessions running MPC at once - cross those
# pipes, and one thread then blocks forever closing a pipe while holding
# Pyomo's global capture lock, which stalls every later solve in the process.
# A solve takes milliseconds, so serialising them costs next to nothing.
_SOLVE_LOCK = threading.Lock()

class Controller_MPC(BaseController):
    """
    Model Predictive Control (MPC) strategy.
    Optimizes battery behavior over a future horizon using perfect forecasts from the simulation data.
    """
    def __init__(self, Battery, full_df: pd.DataFrame, provider, 
                 horizon_hours: float = 24.0, 
                 reoptimize_every_hours: float = 0.25,
                 degradation_cost: float = 0.001,
                 solver_name: str = "appsi_highs",
                 battery_tax_exemption: bool = None):
        self.Battery = Battery
        self.full_df = full_df
        self.provider = provider
        self.horizon_hours = horizon_hours
        self.reoptimize_every_hours = reoptimize_every_hours
        self.degradation_cost = degradation_cost
        self.solver_name = solver_name
        self.energy_tax = get_energy_tax_excl_vat(2025)
        # 2027 battery correction: grid power stored and fed back is not taxed.
        # Defaults to the provider's setting; billing settles it with
        # energy_providers.battery_grid_reexport_kwh. Not with net metering.
        if battery_tax_exemption is None:
            battery_tax_exemption = getattr(provider, 'battery_tax_exemption', False)
        self.battery_tax_exemption = bool(battery_tax_exemption) and not getattr(provider, 'net_metering', False)
        # Grid-charged energy still in the battery (kWh stored), carried from
        # one solve to the next via the plan.
        self._grid_stored_plan = {}
        
        # Plan caching for performance optimization
        self.plan_cache = {}
        self.last_optimization_time = None

    def step(self, production, consumption, datetime_index, duration_hours=0.25):
        # 1. Check if we can reuse a cached plan
        if self.last_optimization_time is not None:
            elapsed_hours = (datetime_index - self.last_optimization_time).total_seconds() / 3600
            # Reuse plan if within the 'reoptimize_every_hours' cushion AND we actually have a plan for this step
            if elapsed_hours < self.reoptimize_every_hours and datetime_index in self.plan_cache:
                plan = self.plan_cache[datetime_index]
                return plan['to_battery'], plan['from_battery']

        # 2. Define Horizon for a new optimization
        horizon_steps = int(self.horizon_hours / duration_hours)
        start_idx = self.full_df.index.get_loc(datetime_index)
        end_idx = min(start_idx + horizon_steps, len(self.full_df))
        
        horizon_df = self.full_df.iloc[start_idx:end_idx]
        
        if len(horizon_df) <= 1:
            return production, consumption

        # 3. Build & Solve Optimization Model
        model = self._build_model(horizon_df, duration_hours)
        solver = SolverFactory(self.solver_name)
        try:
            with _SOLVE_LOCK:
                results = solver.solve(model, load_solutions=True, tee=False)
        except Exception as e:
            print(f"MPC Solver failed at {datetime_index}: {e}. Falling back to default.")
            return production, consumption

        # 4. Cache the results for the entire horizon
        self.plan_cache = {}
        for t in model.T:
            self.plan_cache[t] = {
                'to_battery': pyo.value(model.to_battery[t]),
                'from_battery': pyo.value(model.from_battery[t])
            }
        if self.battery_tax_exemption:
            self._grid_stored_plan = {t: pyo.value(model.grid_soc[t]) for t in model.T}
        self.last_optimization_time = datetime_index

        # 5. Return current decision
        plan = self.plan_cache[datetime_index]
        return plan['to_battery'], plan['from_battery']

    def _build_model(self, horizon_df, duration_hours):
        m = pyo.ConcreteModel()
        m.T = pyo.Set(initialize=list(horizon_df.index), ordered=True)
        
        # Parameters
        consumption_dict = horizon_df['verbruik'].to_dict()
        production_dict = horizon_df['teruglevering'].to_dict()
        price_dict = horizon_df['day_ahead_price'].to_dict()
        
        m.consumption_profile = pyo.Param(m.T, initialize=consumption_dict)
        m.production_profile = pyo.Param(m.T, initialize=production_dict)
        m.price = pyo.Param(m.T, initialize=price_dict)

        # Battery Parameters
        m.Vmax = pyo.Param(initialize=self.Battery.capacity_kwh)
        m.eta_charge = pyo.Param(initialize=self.Battery.efficiency_charging)
        m.eta_discharge = pyo.Param(initialize=self.Battery.efficiency_discharging)
        m.max_charge_energy = pyo.Param(initialize=self.Battery.max_charge_kw * duration_hours)
        m.max_discharge_energy = pyo.Param(initialize=self.Battery.max_discharge_kw * duration_hours)
        m.initial_soc = pyo.Param(initialize=self.Battery.get_soc_kwh())

        # Variables
        m.to_battery = pyo.Var(m.T, within=pyo.NonNegativeReals, bounds=(0, m.max_charge_energy))
        m.from_battery = pyo.Var(m.T, within=pyo.NonNegativeReals, bounds=(0, m.max_discharge_energy))
        m.soc = pyo.Var(m.T, within=pyo.NonNegativeReals, bounds=(0, m.Vmax))
        m.grid_import = pyo.Var(m.T, within=pyo.NonNegativeReals)
        m.grid_export = pyo.Var(m.T, within=pyo.NonNegativeReals)

        # Constraints
        def energy_balance_rule(m, t):
            return m.production_profile[t] + m.grid_import[t] + m.from_battery[t] == m.consumption_profile[t] + m.grid_export[t] + m.to_battery[t]
        m.energy_balance = pyo.Constraint(m.T, rule=energy_balance_rule)

        def soc_update_rule(m, t):
            if t == m.T.first():
                return m.soc[t] == m.initial_soc
            prev_t = m.T.prev(t)
            return m.soc[t] == m.soc[prev_t] + (m.to_battery[prev_t] * m.eta_charge) - (m.from_battery[prev_t] / m.eta_discharge)
        m.soc_update = pyo.Constraint(m.T, rule=soc_update_rule)

        if self.battery_tax_exemption:
            self._add_battery_tax_exemption(m)

        # Objective: Minimize cost (including VAT, Energy Tax, and Degradation)
        def obj_rule(m):
            total_cost = 0
            for t in m.T:
                # Calculate prices INCLUDING VAT and Tax for the optimizer
                # buy_price = (Market Price + Buying Fee + Energy Tax) * (1 + VAT)
                buy_price = (m.price[t] + self.provider.buying_fee + self.energy_tax) * (1 + VAT_RATE)
                # sell_price = (Market Price - Selling Fee) * (1 + VAT)
                sell_price = (m.price[t] - self.provider.selling_fee) * (1 + VAT_RATE)
                
                # Grid costs
                grid_cost = (m.grid_import[t] * buy_price) - (m.grid_export[t] * sell_price)
                
                # Degradation penalty (€/kWh throughput) to avoid unnecessary cycling
                deg_cost = (m.to_battery[t] + m.from_battery[t]) * self.degradation_cost
                
                total_cost += grid_cost + deg_cost
                if self.battery_tax_exemption:
                    # No energy tax (and no VAT on it) on grid power that is
                    # fed back from the battery: refund it in the objective.
                    total_cost -= m.reexport[t] * self.energy_tax * (1 + VAT_RATE)
            return total_cost
        
        m.obj = pyo.Objective(rule=obj_rule, sense=pyo.minimize)
        
        return m

    def _add_battery_tax_exemption(self, m):
        """Tracks grid-charged energy in the battery and lets the battery's
        exports of it earn back the energy tax; PV-charged energy earns
        nothing. Billing mixes the two stocks proportionally
        (energy_providers.battery_grid_reexport_kwh), which is bilinear and
        can't be expressed in this LP. Here the optimiser may instead choose
        which stock a discharge comes from, so it slightly overvalues the
        correction when PV and grid energy share the battery; the bill always
        uses the proportional rule. See docs/optimization-and-control.md."""
        m.grid_to_battery = pyo.Var(m.T, within=pyo.NonNegativeReals)
        m.reexport = pyo.Var(m.T, within=pyo.NonNegativeReals)
        m.grid_soc = pyo.Var(m.T, within=pyo.NonNegativeReals)

        first = m.T.first()
        planned = self._grid_stored_plan.get(first, 0.0) or 0.0
        initial_grid_soc = min(max(planned, 0.0), pyo.value(m.initial_soc))

        m.g2b_import = pyo.Constraint(m.T, rule=lambda m, t: m.grid_to_battery[t] <= m.grid_import[t])
        m.g2b_charge = pyo.Constraint(m.T, rule=lambda m, t: m.grid_to_battery[t] <= m.to_battery[t])
        m.reexport_export = pyo.Constraint(m.T, rule=lambda m, t: m.reexport[t] <= m.grid_export[t])
        m.reexport_discharge = pyo.Constraint(m.T, rule=lambda m, t: m.reexport[t] <= m.from_battery[t])
        m.grid_soc_cap = pyo.Constraint(m.T, rule=lambda m, t: m.grid_soc[t] <= m.soc[t])

        def grid_soc_rule(m, t):
            if t == first:
                return m.grid_soc[t] == initial_grid_soc
            prev_t = m.T.prev(t)
            # '<=': grid-charged energy may also leave the battery to the home
            # (then it was consumed and stays taxed); grid_soc_cap enforces that.
            return m.grid_soc[t] <= (m.grid_soc[prev_t] + m.grid_to_battery[prev_t] * m.eta_charge
                                     - m.reexport[prev_t] / m.eta_discharge)
        m.grid_soc_update = pyo.Constraint(m.T, rule=grid_soc_rule)

        # Only grid-charged energy already in the battery can be fed back
        # (also bounds the last step, whose successor is outside the horizon).
        m.reexport_stock = pyo.Constraint(
            m.T, rule=lambda m, t: m.reexport[t] / m.eta_discharge <= m.grid_soc[t])
