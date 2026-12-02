import numpy as np
import pandas as pd
from pathlib import Path
from entsoe import EntsoePandasClient
from entsoe.exceptions import NoMatchingDataError
import requests
from abc import ABC, abstractmethod
from typing import Optional, Dict, Any, List, Type, Union
import json
import io
import re
import time


# Seconds to wait before each retry. The ENTSO-E client only retries connection
# errors itself, so 5xx responses (e.g. the platform's maintenance page) fail on
# the first attempt unless we retry them here. One retry only: during ENTSO-E
# maintenance a single request took ~25 s, and the user waits for every attempt.
# Timeouts are not retried: they already cost ENTSOE_TIMEOUT_SECONDS each.
ENTSOE_RETRY_DELAYS = (2,)
ENTSOE_RETRY_KINDS = {"unavailable", "connection"}
ENTSOE_TIMEOUT_SECONDS = 60


class EntsoeFetchError(RuntimeError):
    """Failure while fetching ENTSO-E day-ahead prices.

    ``kind`` classifies the cause ('auth', 'unavailable', 'rate_limit',
    'bad_request', 'no_data', 'timeout', 'connection' or 'unknown') so callers
    can show a targeted message instead of the raw HTTP error.
    """

    def __init__(self, message: str, kind: str = "unknown"):
        super().__init__(message)
        self.kind = kind


class UnexpectedValueError(ValueError):
    """A recognised meter-data column contains values that can't be parsed as numbers.

    Usually means the exporting app (e.g. HomeWizard) changed its CSV format.
    `examples` holds a few raw offending cell values, for showing to the user
    who uploaded the file. Never send them anywhere: use
    `error_reporting.mask_value()` first.
    """

    def __init__(self, column: str, examples: List[str], count: int):
        self.column = column
        self.examples = examples
        self.count = count
        shown = ", ".join(repr(v) for v in examples)
        super().__init__(
            f"Kolom '{column}' bevat {count} onverwachte waarde(n), bijvoorbeeld {shown}. "
            "Mogelijk is het exportformaat van je meter-app gewijzigd."
        )


def _redact_security_token(message: str) -> str:
    """Strip ENTSO-E securityToken values (they appear in request-URL text embedded in errors raised by the underlying HTTP client)."""
    return re.sub(r"(securityToken=)[^&\s]+", r"\1***REDACTED***", message)


def _classify_entsoe_error(exc: Exception) -> str:
    """Map an exception from the ENTSO-E client onto an `EntsoeFetchError.kind`."""
    if isinstance(exc, NoMatchingDataError):
        return "no_data"
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        status = exc.response.status_code
        if status in (401, 403):
            return "auth"
        if status == 429:
            return "rate_limit"
        if status == 400:
            return "bad_request"
        if status >= 500:
            return "unavailable"
    if isinstance(exc, requests.Timeout):
        return "timeout"
    if isinstance(exc, requests.ConnectionError):
        return "connection"
    return "unknown"


def fetch_entsoe_prices(api_key: str, start_date: pd.Timestamp, end_date: pd.Timestamp, country_code: str = 'NL') -> pd.DataFrame:
    """
    Fetch day-ahead electricity prices from ENTSO-E API.

    Transient failures (5xx, timeouts, connection errors) are retried with a
    short backoff; anything else fails immediately. Raises `EntsoeFetchError`,
    whose `kind` says what went wrong.
    """
    client = EntsoePandasClient(api_key=api_key, timeout=ENTSOE_TIMEOUT_SECONDS)

    if start_date.tz is None:
        start_date = start_date.tz_localize('Europe/Amsterdam')
    if end_date.tz is None:
        end_date = end_date.tz_localize('Europe/Amsterdam')

    attempts = len(ENTSOE_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            prices_series = client.query_day_ahead_prices(country_code, start=start_date, end=end_date)
            break
        except Exception as e:
            kind = _classify_entsoe_error(e)
            if attempt == attempts - 1 or kind not in ENTSOE_RETRY_KINDS:
                detail = _redact_security_token(str(e)) or type(e).__name__
                raise EntsoeFetchError(f"Error fetching data from ENTSO-E: {detail}", kind=kind) from e
            time.sleep(ENTSOE_RETRY_DELAYS[attempt])

    df = prices_series.reset_index()
    df.columns = ['timestamp', 'day_ahead_price']
    df['timestamp'] = df['timestamp'].dt.tz_convert(None)

    return df


PRICE_TZ = "Europe/Amsterdam"


def prices_to_local_quarter_hours(price_df: pd.DataFrame) -> pd.DataFrame:
    """Align ENTSO-E prices with meter data: local time, one row per quarter-hour.

    `fetch_entsoe_prices` returns tz-naive **UTC** timestamps, at **hourly**
    resolution before October 2025 and quarter-hourly after. Meter data is in
    tz-naive **local** time (Europe/Amsterdam) per quarter-hour. Merging the two
    as-is shifted every price by 1-2 hours, and with hourly prices dropped the
    :30 quarter-hours and gave :45 the next hour's price (merge_data only
    matches within 15 minutes). So:

    - each hourly price is spread over its four quarter-hours (a 15-minute
      price stays one row), and
    - timestamps are converted from UTC to local time and made tz-naive.

    On the autumn DST day the repeated local hour appears twice, like it does
    in meter exports. Columns: `timestamp`, `day_ahead_price` (EUR/MWh).
    """
    if price_df.empty:
        return price_df.copy()
    df = price_df[["timestamp", "day_ahead_price"]].sort_values("timestamp").reset_index(drop=True)
    quarter = pd.Timedelta(minutes=15)
    step = df["timestamp"].diff().shift(-1)
    step.iloc[-1] = step.iloc[-2] if len(df) > 1 else quarter
    # Hourly rows (or the last row before a gap in hourly data) cover 4
    # quarter-hours; quarter-hourly rows cover 1.
    n = np.where(step >= pd.Timedelta(hours=1), 4, 1)
    start = df["timestamp"].to_numpy().repeat(n)
    offset = np.concatenate([np.arange(k) for k in n]) * quarter.to_timedelta64()
    utc = pd.DatetimeIndex(start + offset).tz_localize("UTC")
    return pd.DataFrame({
        "timestamp": utc.tz_convert(PRICE_TZ).tz_localize(None),
        "day_ahead_price": df["day_ahead_price"].to_numpy().repeat(n),
    })

def fetch_entsoe_prices_cached(api_key: str, start_date: pd.Timestamp, end_date: pd.Timestamp,
                               cache=None) -> pd.DataFrame:
    """Like `fetch_entsoe_prices`, but only asks ENTSO-E for days not cached yet.

    Same result format and errors (`EntsoeFetchError`). Uses the process-wide
    `price_cache.default_cache()` unless a cache is given. Looks up
    `fetch_entsoe_prices` at call time, so tests can patch it.
    """
    import price_cache

    cache = cache if cache is not None else price_cache.default_cache()
    return cache.get(lambda s, e: fetch_entsoe_prices(api_key, s, e), start_date, end_date)


def load_price_data(path: Union[str, Path, Any]) -> pd.DataFrame:
    """
    Laad en verwerk de day-ahead prijsdata (ENTSO-E Excel export format).
    """
    df = pd.read_excel(path)

    time_col = "MTU (CET/CEST)"
    price_col = "Day-ahead Price (EUR/MWh)"
    if time_col not in df.columns or price_col not in df.columns:
        raise ValueError(
            f"Verwachte kolommen '{time_col}' en '{price_col}' niet gevonden in prijsbestand."
        )

    time_str = df[time_col].astype(str)
    start_str = time_str.str.split(" - ").str[0]
    start_str = (
        start_str.str.replace(" (CET)", "", regex=False)
        .str.replace(" (CEST)", "", regex=False)
    )

    df["timestamp"] = pd.to_datetime(start_str, errors="coerce", dayfirst=True)
    df = df.dropna(subset=["timestamp"]).copy()
    df["day_ahead_price"] = df[price_col].astype(float)

    return df[["timestamp", "day_ahead_price"]].sort_values("timestamp")

# --- New Modular Data Loading System ---

class MeterDataLoader(ABC):
    """Base class for meter data loaders."""

    @abstractmethod
    def can_handle(self, path: Any) -> bool:
        """Check if this loader can handle the given file."""
        pass

    @abstractmethod
    def load(self, path: Any) -> pd.DataFrame:
        """Load and process the data."""
        pass

    def get_raw_df(self, path: Any) -> Optional[pd.DataFrame]:
        """Return the intermediate DataFrame before column stripping, for data quality checks.
        Override in loaders that carry extra columns (e.g. L1/L2/L3 power)."""
        return None

    def _get_name(self, path: Any) -> str:
        if isinstance(path, (str, Path)):
            return str(path)
        return getattr(path, 'name', '')

    def validate(self, df: pd.DataFrame) -> pd.DataFrame:
        """Standardize and validate the output DataFrame."""
        required = ["timestamp", "verbruik", "teruglevering"]
        missing = [c for c in required if c not in df.columns]
        if missing:
            raise ValueError(f"Loader failed to produce required columns: {missing}")
        
        df = df.dropna(subset=["timestamp"]).copy()
        df["timestamp"] = pd.to_datetime(df["timestamp"])
        df = df.sort_values("timestamp")

        # Check for duplicates/overlaps
        if df["timestamp"].duplicated().any():
            # Sum duplicates at the same timestamp
            df = df.groupby("timestamp")[["verbruik", "teruglevering"]].sum().reset_index()
        
        # Check for gaps
        if len(df) > 1:
            diffs = df["timestamp"].diff().dropna()
            mode_diff = diffs.mode()[0]
            gaps = diffs > mode_diff * 1.5
            if gaps.any():
                num_gaps = gaps.sum()
                max_gap = diffs.max()
                # We log/print a warning for now, could be a logger in the future
                print(f"Warning: Detected {num_gaps} gaps in data. Largest gap: {max_gap}")
        
        # Ensure numeric
        df["verbruik"] = pd.to_numeric(df["verbruik"], errors="coerce").fillna(0)
        df["teruglevering"] = pd.to_numeric(df["teruglevering"], errors="coerce").fillna(0)
        
        # Physical check
        neg_verbruik = (df["verbruik"] < 0).sum()
        neg_teruglevering = (df["teruglevering"] < 0).sum()
        if neg_verbruik or neg_teruglevering:
            print(
                f"Warning: Clipping negative values to 0 (verbruik: {neg_verbruik}, "
                f"teruglevering: {neg_teruglevering}). If this loses real data, the "
                "loader may need to take the absolute value of a signed source column."
            )
            df.loc[df["verbruik"] < 0, "verbruik"] = 0
            df.loc[df["teruglevering"] < 0, "teruglevering"] = 0
            
        return df[["timestamp", "verbruik", "teruglevering"]].sort_values("timestamp")

class HomeWizardLoader(MeterDataLoader):
    """Loader for HomeWizard CSV exports."""

    def can_handle(self, path: Any) -> bool:
        name = self._get_name(path)
        if not name.lower().endswith(".csv"):
            return False
        try:
            if hasattr(path, 'seek'): path.seek(0)
            df_head = pd.read_csv(path, nrows=1)
            return "Import T1 kWh" in df_head.columns or "time" in df_head.columns
        except:
            return False

    def _read_raw(self, path: Any) -> pd.DataFrame:
        """Read the CSV and compute interval columns, keeping all original columns intact."""
        if hasattr(path, 'seek'): path.seek(0)
        df = pd.read_csv(path)
        df["timestamp"] = pd.to_datetime(df["time"], errors="coerce")

        # HomeWizard exports negative values (e.g. per-phase solar export in
        # "L1 max W") with a leading apostrophe ("'-30") to stop spreadsheets
        # from interpreting them as formulas. Strip it and coerce to numbers.
        for col in df.columns.drop(["time", "timestamp"]):
            if not pd.api.types.is_numeric_dtype(df[col]):
                original = df[col]
                df[col] = pd.to_numeric(
                    original.astype(str).str.strip().str.lstrip("'"), errors="coerce"
                )
                # Anything that still isn't a number means the export format
                # changed in a way we don't know yet: fail loudly instead of
                # silently turning values into NaN.
                bad = original[original.notna() & df[col].isna()]
                if not bad.empty:
                    raise UnexpectedValueError(col, bad.astype(str).unique()[:3].tolist(), len(bad))

        t1_imp = df.get("Import T1 kWh", 0)
        t2_imp = df.get("Import T2 kWh", 0)
        t1_exp = df.get("Export T1 kWh", 0)
        t2_exp = df.get("Export T2 kWh", 0)

        total_import = t1_imp + t2_imp
        total_export = t1_exp + t2_exp

        df["verbruik"] = total_import.diff().fillna(0)
        df["teruglevering"] = total_export.diff().fillna(0)

        return df

    def load(self, path: Any) -> pd.DataFrame:
        return self.validate(self._read_raw(path))

    def get_raw_df(self, path: Any) -> pd.DataFrame:
        return self._read_raw(path)

class StandardExcelLoader(MeterDataLoader):
    """Loader for the 'standard' Excel format (e.g. from some DSOs)."""
    
    def can_handle(self, path: Any) -> bool:
        name = self._get_name(path)
        if not (name.lower().endswith(".xlsx") or name.lower().endswith(".xls")):
            return False
        try:
            if hasattr(path, 'seek'): path.seek(0)
            df_head = pd.read_excel(path, nrows=5)
            return "levering_normaal" in df_head.columns or "Van" in df_head.columns
        except:
            return False

    def load(self, path: Any) -> pd.DataFrame:
        if hasattr(path, 'seek'): path.seek(0)
        df = pd.read_excel(path)
        
        # Try to find timestamp column
        if "datum_tijd" in df.columns:
            dt_str = df["datum_tijd"].astype(str)
            dt_no_tz = dt_str.str.extract(r"(^\d{2}-\d{2}-\d{4} \d{2}:\d{2}:\d{2})")[0]
            df["timestamp"] = pd.to_datetime(dt_no_tz, format="%d-%m-%Y %H:%M:%S", errors="coerce")
        elif "Van" in df.columns:
            df["timestamp"] = pd.to_datetime(df["Van"], errors="coerce")

        num_cols = ["levering_normaal", "levering_laag", "teruglevering_normaal", "teruglevering_laag", "Verbruik (kWh)", "Teruglevering (kWh)"]
        for col in num_cols:
            if col in df.columns:
                if not pd.api.types.is_numeric_dtype(df[col]):
                    df[col] = df[col].astype(str).str.replace(",", ".", regex=False)
                    df[col] = pd.to_numeric(df[col], errors="coerce")

        if "levering_normaal" in df.columns:
            df["verbruik"] = df["levering_normaal"].fillna(0) + df["levering_laag"].fillna(0)
            df["teruglevering"] = df["teruglevering_normaal"].fillna(0) + df["teruglevering_laag"].fillna(0)
        elif "Verbruik (kWh)" in df.columns:
            df["verbruik"] = df["Verbruik (kWh)"].fillna(0)
            df["teruglevering"] = df["Teruglevering (kWh)"].fillna(0)
        
        return self.validate(df)

class SlimmeMeterPortalLoader(MeterDataLoader):
    """Loader for 'Slimme Meter Portal' Excel exports."""

    TIME_COL = "Tijdstip"
    NUM_COLS = [
        "levering normaaltarief [kWh]",
        "levering laagtarief [kWh]",
        "teruglevering normaaltarief [kWh]",
        "teruglevering laagtarief [kWh]",
    ]

    def can_handle(self, path: Any) -> bool:
        name = self._get_name(path)
        if not (name.lower().endswith(".xlsx") or name.lower().endswith(".xls")):
            return False
        try:
            if hasattr(path, 'seek'): path.seek(0)
            df_head = pd.read_excel(path, nrows=5)
            return self.TIME_COL in df_head.columns and "levering normaaltarief [kWh]" in df_head.columns
        except:
            return False

    def load(self, path: Any) -> pd.DataFrame:
        if hasattr(path, 'seek'): path.seek(0)
        df = pd.read_excel(path)

        df["timestamp"] = pd.to_datetime(df[self.TIME_COL], errors="coerce")

        for col in self.NUM_COLS:
            if col in df.columns and not pd.api.types.is_numeric_dtype(df[col]):
                df[col] = df[col].astype(str).str.replace(",", ".", regex=False)
                df[col] = pd.to_numeric(df[col], errors="coerce")

        df["verbruik"] = df["levering normaaltarief [kWh]"].fillna(0) + df["levering laagtarief [kWh]"].fillna(0)
        # This export stores feed-in as a negative value, unlike the other Excel formats.
        df["teruglevering"] = df["teruglevering normaaltarief [kWh]"].fillna(0).abs() + df["teruglevering laagtarief [kWh]"].fillna(0).abs()

        return self.validate(df)

class SlimmeMeterPortalAPILoader(MeterDataLoader):
    """Transforms usage records from the Slimme Meter Portal UserAPI (live API,
    not a file export) into the standard verbruik/teruglevering DataFrame.

    Not part of SmartLoader's file-based auto-detection: data arrives as
    already-parsed JSON from `SlimmeMeterPortalClient`, not a file path.
    """

    def can_handle(self, path: Any) -> bool:
        return False

    def load(self, path: Any) -> pd.DataFrame:
        raise NotImplementedError("Use load_usages() with parsed API usage records instead.")

    def load_usages(self, usages: List[Dict[str, Any]]) -> pd.DataFrame:
        if not usages:
            raise ValueError("No usage records to load.")

        df = pd.DataFrame(usages)
        # The API returns "dd-mm-YYYY HH:MM:SS +ZZZZ" (confirmed against the
        # live API; the OpenAPI spec only declares `type: string`). The
        # offset already reflects Europe/Amsterdam's DST state, so converting
        # to that zone and dropping the offset yields consistent local wall
        # time, matching the naive timestamps the rest of the pipeline uses.
        timestamps = pd.to_datetime(df["time"], format="%d-%m-%Y %H:%M:%S %z", errors="coerce", utc=True)
        df["timestamp"] = timestamps.dt.tz_convert("Europe/Amsterdam").dt.tz_localize(None)

        def numeric(col: str) -> pd.Series:
            if col not in df.columns:
                return pd.Series(0.0, index=df.index)
            # Values use Dutch decimal-comma formatting (e.g. "0,04").
            series = df[col].astype(str).str.replace(",", ".", regex=False)
            return pd.to_numeric(series, errors="coerce").fillna(0)

        # Dual-tariff meters report delivery_high/delivery_low; single-tariff
        # meters only populate the combined 'delivery' field.
        if "delivery_high" in df.columns or "delivery_low" in df.columns:
            df["verbruik"] = numeric("delivery_high") + numeric("delivery_low")
        else:
            df["verbruik"] = numeric("delivery")

        # The API has no combined 'returned_delivery' field; high/low always cover it.
        df["teruglevering"] = numeric("returned_delivery_high") + numeric("returned_delivery_low")

        return self.validate(df)

class SingleColumnLoader(MeterDataLoader):
    """Loader for Kwartierdata exports with a single signed net-power column
    (positive = consumption, negative = production)."""

    TIME_COL = "Datum Tijd"

    def can_handle(self, path: Any) -> bool:
        name = self._get_name(path)
        if not (name.lower().endswith(".xlsx") or name.lower().endswith(".xls")):
            return False
        try:
            if hasattr(path, 'seek'): path.seek(0)
            df_head = pd.read_excel(path, nrows=5)
            if len(df_head.columns) != 2:
                return False
            first_col = str(df_head.columns[0]).strip().lower()
            second_col = df_head.columns[1]
            return first_col == self.TIME_COL.lower() and (pd.isna(second_col) or str(second_col).startswith("Unnamed"))
        except:
            return False

    def load(self, path: Any) -> pd.DataFrame:
        if hasattr(path, 'seek'): path.seek(0)
        df = pd.read_excel(path)

        time_col, value_col = df.columns[0], df.columns[1]
        df["timestamp"] = pd.to_datetime(df[time_col], errors="coerce")

        value = pd.to_numeric(df[value_col], errors="coerce").fillna(0)
        df["verbruik"] = value.clip(lower=0)
        df["teruglevering"] = (-value).clip(lower=0)

        return self.validate(df)

class GenericMappedLoader(MeterDataLoader):
    """Loader that uses a mapping dictionary for arbitrary formats."""
    
    def __init__(self, config: Dict[str, Any]):
        self.config = config

    def can_handle(self, path: Any) -> bool:
        return True

    def load(self, path: Any) -> pd.DataFrame:
        if hasattr(path, 'seek'): path.seek(0)
        fmt = self.config.get("format", "csv")
        sep = self.config.get("delimiter", ",")
        dec = self.config.get("decimal", ".")
        cols = self.config.get("columns", {})
        is_cumulative = self.config.get("is_cumulative", False)

        if fmt == "csv":
            df = pd.read_csv(path, sep=sep, decimal=dec)
        else:
            df = pd.read_excel(path)

        name = self._get_name(path)
        # Better error handling for missing columns
        for col_key, col_name in cols.items():
            if isinstance(col_name, list):
                missing = [c for c in col_name if c not in df.columns]
                if missing:
                    raise ValueError(f"Column(s) {missing} (from mapping '{col_key}') not found in {name}. Available columns: {df.columns.tolist()}")
            elif col_name not in df.columns:
                raise ValueError(f"Column '{col_name}' (from mapping '{col_key}') not found in {name}. Available columns: {df.columns.tolist()}")

        df["timestamp"] = pd.to_datetime(df[cols["timestamp"]], errors="coerce")

        value_col = cols.get("value")
        if value_col is not None:
            # Single signed column: positive = consumption, negative = production
            value = pd.to_numeric(df[value_col], errors="coerce")
            if is_cumulative:
                value = value.diff()
            df["verbruik"] = value.clip(lower=0)
            df["teruglevering"] = (-value).clip(lower=0)
        else:
            imp_col = cols.get("import")
            exp_col = cols.get("export")

            # Support list of columns to sum
            if isinstance(imp_col, list):
                df["verbruik"] = df[imp_col].sum(axis=1)
            else:
                df["verbruik"] = df[imp_col]

            if isinstance(exp_col, list):
                df["teruglevering"] = df[exp_col].sum(axis=1)
            else:
                df["teruglevering"] = df[exp_col]

            if is_cumulative:
                df["verbruik"] = df["verbruik"].diff().fillna(0)
                df["teruglevering"] = df["teruglevering"].diff().fillna(0)

        if is_cumulative:
            return self.validate(df.iloc[1:])

        return self.validate(df)

class SmartLoader:
    """Main entry point for loading meter data with auto-detection."""

    _loaders: List[Type[MeterDataLoader]] = [HomeWizardLoader, SlimmeMeterPortalLoader, SingleColumnLoader, StandardExcelLoader]

    @classmethod
    def load(cls, path: Any, config: Optional[Union[Dict[str, Any], str, Path]] = None) -> pd.DataFrame:
        # 1. Handle config (dict or file path)
        if config:
            if isinstance(config, (str, Path)):
                config_path = Path(config)
                with open(config_path, 'r') as f:
                    config = json.load(f)
            return GenericMappedLoader(config).load(path)

        # 2. Try predefined loaders
        for loader_cls in cls._loaders:
            loader = loader_cls()
            if loader.can_handle(path):
                return loader.load(path)

        # 3. Last resort: Try to read headers and provide a helpful error
        name = getattr(path, 'name', str(path))
        try:
            if hasattr(path, 'seek'): path.seek(0)
            if name.lower().endswith(".csv"):
                headers = pd.read_csv(path, nrows=0).columns.tolist()
            else:
                headers = pd.read_excel(path, nrows=0).columns.tolist()

            raise ValueError(
                f"Could not automatically detect the format of '{name}'.\n"
                f"Available headers: {headers}\n"
                "Please provide a mapping configuration or use a supported format."
            )
        except Exception as e:
            if isinstance(e, ValueError): raise e
            raise ValueError(f"Could not read or detect format for file: {name}. Error: {e}")

    @classmethod
    def load_with_checks(
        cls,
        path: Any,
        config: Optional[Union[Dict[str, Any], str, Path]] = None,
    ) -> "tuple[pd.DataFrame, list]":
        """Load meter data and run data quality checks.

        Returns (validated_df, check_results). check_results is empty when no
        checks are applicable (e.g. custom-mapped formats without phase columns).
        """
        from data_checks import run_checks

        if config:
            if isinstance(config, (str, Path)):
                with open(config, 'r') as f:
                    config = json.load(f)
            return GenericMappedLoader(config).load(path), []

        for loader_cls in cls._loaders:
            loader = loader_cls()
            if loader.can_handle(path):
                raw_df = loader.get_raw_df(path)
                if raw_df is not None:
                    validated_df = loader.validate(raw_df)
                    checks = run_checks(raw_df)
                else:
                    validated_df = loader.load(path)
                    checks = []
                return validated_df, checks

        # Fall through to the standard error path
        return cls.load(path), []

# --- Backward Compatibility Wrappers ---

def load_meter_data_HomeWizzard(path: Any) -> pd.DataFrame:
    return HomeWizardLoader().load(path)

def load_meter_data2(path: Any) -> pd.DataFrame:
    return StandardExcelLoader().load(path)

def merge_data(
    meter_df: pd.DataFrame,
    price_df: pd.DataFrame,
    tolerance: str = "15min",
) -> pd.DataFrame:
    """
    Merge meter-data met prijsdata op dichtstbijzijnde timestamp.
    """
    # merge_asof needs both keys at the same datetime precision; prices can
    # come from ENTSO-E, the price cache or a file, each with its own unit.
    if price_df["timestamp"].dtype != meter_df["timestamp"].dtype:
        price_df = price_df.assign(timestamp=price_df["timestamp"].astype(meter_df["timestamp"].dtype))
    merged = pd.merge_asof(
        meter_df.sort_values("timestamp"),
        price_df.sort_values("timestamp"),
        on="timestamp",
        direction="nearest",
        tolerance=pd.Timedelta(tolerance),
    )
    merged = merged.dropna(subset=["day_ahead_price"]).copy()
    return merged
