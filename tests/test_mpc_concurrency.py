"""Two MPC simulations at once in one process, like two Streamlit sessions.

Pyomo's HiGHS interface redirects the process-wide stdout/stderr around every
solve. Overlapping solves in different threads used to deadlock: one thread
blocked forever closing a pipe while holding Pyomo's global capture lock, and
every later solve in the process waited 200 s for that lock (the server looked
stuck). Controller_MPC now serialises its solves.
"""
import threading

import numpy as np
import pandas as pd

from battery import get_battery
from controllers import Controller_MPC
from energy_providers import Provider
from simulator import Simulator

THREADS = 3
TIMEOUT_S = 120


def _data():
    idx = pd.date_range("2025-03-01", periods=96 * 2, freq="15min")
    rng = np.random.default_rng(1)
    return pd.DataFrame({
        "verbruik": rng.uniform(0, 0.4, len(idx)),
        "teruglevering": rng.uniform(0, 0.4, len(idx)),
        "day_ahead_price": rng.uniform(-0.05, 0.3, len(idx)),
    }, index=idx)


def test_parallel_mpc_runs_finish():
    df = _data()
    results, errors = {}, []

    def run(name):
        try:
            battery = get_battery("Bliq_10kwh")
            provider = Provider("x", 60, 0.02, 0.02, False, False)
            # Re-optimise every step: many solves, so overlapping is near certain.
            controller = Controller_MPC(battery, df, provider,
                                        horizon_hours=24, reoptimize_every_hours=0.25)
            results[name] = Simulator(battery, controller).run(
                df.copy(), progress_callback=lambda i, n: None)
        except Exception as e:  # pragma: no cover - reported below
            errors.append(f"{name}: {e!r}")

    # Daemon threads: if they deadlock, the test fails instead of hanging CI.
    threads = [threading.Thread(target=run, args=(f"t{i}",), daemon=True) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(TIMEOUT_S)

    assert not [t for t in threads if t.is_alive()], "parallel MPC runs deadlocked"
    assert not errors, errors
    assert len(results) == THREADS
    # Same input, same deterministic optimisation: identical outcomes.
    costs = {round(r.df["adjusted_consumption"].sum(), 6) for r in results.values()}
    assert len(costs) == 1
