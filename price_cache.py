"""Per-day cache for ENTSO-E day-ahead prices (issue #54).

Day-ahead prices for a market day never change once published, so the app
only needs to ask ENTSO-E for days it hasn't seen yet. A *market day* runs
from 00:00 to 00:00 Europe/Amsterdam.

- Complete days are kept in memory and, if a cache directory is configured,
  as one small CSV per day, so they survive across sessions and reruns.
- Missing days are fetched as contiguous ranges (one request per gap, not
  one per day).
- Incomplete days (today/tomorrow not yet published, or a gap in ENTSO-E's
  response) are used for the current request but not stored, so they're
  fetched again next time.
- The result has exactly the format of `data_loader.fetch_entsoe_prices`:
  columns `timestamp` (tz-naive UTC) and `day_ahead_price` (EUR/MWh), with
  every point t where start <= t <= end (local), as a fresh fetch would give.
- Mixed resolutions (hourly before Oct 2025, quarter-hourly after) are fine:
  each day keeps its own resolution.

Market prices are public data, not user data, so caching them doesn't
conflict with the app's promise not to store user data.

On Streamlit Community Cloud the filesystem is ephemeral: the disk cache
lasts until the app restarts or goes to sleep. That's still a large saving
for repeated runs; see issue #54 for options to persist longer.
"""

from __future__ import annotations

import os
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional

import pandas as pd

TZ = "Europe/Amsterdam"
COLUMNS = ["timestamp", "day_ahead_price"]
TIMESTAMP_DTYPE = "datetime64[us]"  # what fetch_entsoe_prices returns with pandas 3

# Default on-disk location; set JORTAPP_PRICE_CACHE_DIR to override, or to an
# empty string to keep the cache in memory only.
_DEFAULT_DIR = Path(__file__).resolve().parent / ".cache" / "prices"

Fetch = Callable[[pd.Timestamp, pd.Timestamp], pd.DataFrame]


def _localize(ts: pd.Timestamp) -> pd.Timestamp:
    ts = pd.Timestamp(ts)
    return ts.tz_localize(TZ) if ts.tz is None else ts.tz_convert(TZ)


def _day_start(day: date) -> pd.Timestamp:
    return pd.Timestamp(day).tz_localize(TZ)


def _local_dates(df: pd.DataFrame) -> pd.Series:
    """Market day (Amsterdam date) of each tz-naive UTC timestamp."""
    return df["timestamp"].dt.tz_localize("UTC").dt.tz_convert(TZ).dt.date


def is_complete_day(day: date, day_df: pd.DataFrame) -> bool:
    """True if `day_df` has every interval of the market day, at one resolution.

    Accounts for DST (23 or 25 hours) and for hourly or quarter-hourly data.
    """
    if day_df.empty:
        return False
    ts = day_df["timestamp"].sort_values()
    if ts.duplicated().any():
        return False
    hours = (_day_start(day + timedelta(days=1)) - _day_start(day)).total_seconds() / 3600
    if len(ts) == 1:
        return False
    step = ts.diff().dropna()
    if step.nunique() != 1:
        return False
    minutes = step.iloc[0].total_seconds() / 60
    if minutes not in (15, 60):
        return False
    expected = int(round(hours * 60 / minutes))
    first_local = ts.iloc[0].tz_localize("UTC").tz_convert(TZ)
    return len(ts) == expected and first_local == _day_start(day)


class PriceCache:
    def __init__(self, cache_dir: Optional[os.PathLike] = None):
        self._mem: Dict[date, pd.DataFrame] = {}
        self._dir = Path(cache_dir) if cache_dir else None
        self._lock = threading.Lock()

    # ── storage ──────────────────────────────────────────────────────────────

    def _path(self, day: date) -> Optional[Path]:
        return self._dir / f"{day.isoformat()}.csv" if self._dir else None

    def _lookup(self, day: date) -> Optional[pd.DataFrame]:
        if day in self._mem:
            return self._mem[day]
        path = self._path(day)
        if path is not None and path.exists():
            try:
                df = pd.read_csv(path, parse_dates=["timestamp"])[COLUMNS]
            except Exception:
                return None  # unreadable file: treat as missing and refetch
            if is_complete_day(day, df):
                self._mem[day] = df
                return df
        return None

    def _store(self, day: date, df: pd.DataFrame) -> None:
        self._mem[day] = df
        path = self._path(day)
        if path is not None:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(".tmp")
                df.to_csv(tmp, index=False)
                tmp.replace(path)
            except Exception:
                pass  # disk cache is best effort; memory still has it

    def cached_days(self) -> List[date]:
        return sorted(self._mem)

    def clear(self) -> None:
        with self._lock:
            self._mem.clear()

    # ── main entry point ─────────────────────────────────────────────────────

    def get(self, fetch: Fetch, start_date, end_date) -> pd.DataFrame:
        """Prices for start_date..end_date, fetching only days not cached yet.

        `fetch(start, end)` must behave like `fetch_entsoe_prices` for one
        contiguous range (tz-aware local start/end); its errors propagate.
        """
        start, end = _localize(start_date), _localize(end_date)
        # Plain calendar dates: a tz-aware daily range steps 24 h and can skip
        # or repeat a date around DST changes.
        days = list(pd.date_range(start.date(), end.date(), freq="D").date)

        with self._lock:
            found = {d: df for d in days if (df := self._lookup(d)) is not None}
        missing = [d for d in days if d not in found]

        fetched: Dict[date, pd.DataFrame] = {}
        for run in _contiguous_runs(missing):
            # tz-naive local boundaries, as app.py always passed them;
            # fetch_entsoe_prices localizes naive input to Europe/Amsterdam.
            raw = fetch(_day_start(run[0]).tz_localize(None),
                        _day_start(run[-1] + timedelta(days=1)).tz_localize(None))
            raw = raw[COLUMNS].copy()
            raw["timestamp"] = pd.to_datetime(raw["timestamp"])
            if raw.empty:
                continue
            for day, day_df in raw.groupby(_local_dates(raw)):
                if day not in run:
                    continue  # e.g. the next day's 00:00 point
                day_df = day_df.sort_values("timestamp").reset_index(drop=True)
                fetched[day] = day_df
                if is_complete_day(day, day_df):
                    with self._lock:
                        self._store(day, day_df)

        parts = [found.get(d, fetched.get(d)) for d in days]
        parts = [p for p in parts if p is not None]
        if not parts:
            return pd.DataFrame({"timestamp": pd.Series(dtype=TIMESTAMP_DTYPE),
                                 "day_ahead_price": pd.Series(dtype=float)})
        out = pd.concat(parts, ignore_index=True)
        # One precision, the same as fetch_entsoe_prices gives, whether the
        # days came from memory, disk (CSV) or a fresh fetch.
        out["timestamp"] = out["timestamp"].astype(TIMESTAMP_DTYPE)
        out = out.sort_values("timestamp")
        # Same window a direct fetch returns: start <= t <= end (local).
        lo = start.tz_convert("UTC").tz_localize(None)
        hi = end.tz_convert("UTC").tz_localize(None)
        out = out[(out["timestamp"] >= lo) & (out["timestamp"] <= hi)]
        return out.drop_duplicates("timestamp").reset_index(drop=True)


def _contiguous_runs(days: List[date]) -> List[List[date]]:
    runs: List[List[date]] = []
    for d in sorted(days):
        if runs and d - runs[-1][-1] == timedelta(days=1):
            runs[-1].append(d)
        else:
            runs.append([d])
    return runs


_default: Optional[PriceCache] = None
_default_lock = threading.Lock()


def default_cache() -> PriceCache:
    """Process-wide cache shared by all sessions of the app."""
    global _default
    with _default_lock:
        if _default is None:
            env = os.environ.get("JORTAPP_PRICE_CACHE_DIR")
            cache_dir = _DEFAULT_DIR if env is None else (env or None)
            _default = PriceCache(cache_dir)
        return _default


def set_default_cache(cache: Optional[PriceCache]) -> None:
    """Replace the process-wide cache (used by tests for isolation)."""
    global _default
    with _default_lock:
        _default = cache
