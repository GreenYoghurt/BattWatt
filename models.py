from dataclasses import dataclass
import pandas as pd

@dataclass
class SimulationResult:
    """
    Holds the output of a battery simulation.
    """
    df: pd.DataFrame
    total_production_kwh: float
    total_consumption_kwh: float
    total_adjusted_production_kwh: float
    total_adjusted_consumption_kwh: float
    final_soc_pct: float
    final_soc_kwh: float
    delta_soc_kwh: float
    total_cycles: float = 0.0
    # Round-trip efficiency of the simulated battery (1.0 = none/unknown);
    # billing needs it to follow grid-charged energy through the battery.
    round_trip_efficiency: float = 1.0
