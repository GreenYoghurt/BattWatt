"""Tests for price_cache.PriceCache (issue #54): only unseen days go to ENTSO-E."""
from datetime import date, timedelta

import numpy as np
import pandas as pd
import pytest

import data_loader
import price_cache
from data_loader import EntsoeFetchError
from price_cache import PriceCache, is_complete_day

TZ = "Europe/Amsterdam"
QUARTER_HOURLY_FROM = pd.Timestamp("2025-10-01", tz=TZ)  # NL day-ahead MTU switched to 15 min


class FakeEntsoe:
    """Mimics fetch_entsoe_prices: points t with start <= t <= end (local),
    hourly before Oct 2025 and quarter-hourly after, tz-naive UTC output.
    Prices depend only on the timestamp, so any two requests agree."""

    def __init__(self, drop_from=None):
        self.calls = []
        self.drop_from = drop_from  # simulate unpublished data from this local time on

    def __call__(self, start, end):
        # Naive input is local time, as fetch_entsoe_prices treats it.
        start, end = (pd.Timestamp(t).tz_localize(TZ) if pd.Timestamp(t).tz is None
                      else pd.Timestamp(t).tz_convert(TZ) for t in (start, end))
        self.calls.append((start, end))
        # The market's own grid (whole hours, then quarter-hours), cut to
        # start <= t <= end like entsoe-py does.
        lo, hi = start.floor("D") - pd.Timedelta(hours=2), end.ceil("D") + pd.Timedelta(hours=2)
        hourly = pd.date_range(lo, QUARTER_HOURLY_FROM, freq="h", inclusive="left") if lo < QUARTER_HOURLY_FROM else pd.DatetimeIndex([], tz=TZ)
        quarter = pd.date_range(QUARTER_HOURLY_FROM, hi, freq="15min") if hi >= QUARTER_HOURLY_FROM else pd.DatetimeIndex([], tz=TZ)
        ts = hourly.append(quarter)
        ts = ts[(ts >= start) & (ts <= end)]
        if self.drop_from is not None:
            ts = ts[ts < self.drop_from]
        utc = ts.tz_convert("UTC").tz_localize(None).as_unit("us")  # as the real fetch returns
        price = 80 + 40 * np.sin(utc.asi8 / 1e9 / 3600 / 24 * 2 * np.pi)
        return pd.DataFrame({"timestamp": utc, "day_ahead_price": price})


def _local(s):
    return pd.Timestamp(s, tz=TZ)


def test_second_identical_request_makes_no_call():
    fake, cache = FakeEntsoe(), PriceCache()
    first = cache.get(fake, _local("2025-01-01"), _local("2025-01-05"))
    second = cache.get(fake, _local("2025-01-01"), _local("2025-01-05"))
    assert len(fake.calls) == 1
    pd.testing.assert_frame_equal(first, second)


def test_overlapping_period_only_fetches_unseen_days():
    fake, cache = FakeEntsoe(), PriceCache()
    cache.get(fake, _local("2025-01-01"), _local("2025-01-05 23:00"))
    cache.get(fake, _local("2025-01-03"), _local("2025-01-08 23:00"))
    assert fake.calls[1] == (_local("2025-01-06"), _local("2025-01-09"))


def test_gaps_are_fetched_as_contiguous_ranges():
    fake, cache = FakeEntsoe(), PriceCache()
    cache.get(fake, _local("2025-02-03"), _local("2025-02-03 23:00"))
    cache.get(fake, _local("2025-02-06"), _local("2025-02-06 23:00"))
    fake.calls.clear()
    cache.get(fake, _local("2025-02-01"), _local("2025-02-08 23:00"))
    assert fake.calls == [
        (_local("2025-02-01"), _local("2025-02-03")),
        (_local("2025-02-04"), _local("2025-02-06")),
        (_local("2025-02-07"), _local("2025-02-09")),
    ]


@pytest.mark.parametrize("start, end", [
    ("2025-01-01", "2025-01-05"),                  # whole days, inclusive end point
    ("2025-03-29 10:15", "2025-04-01 07:30"),      # odd start/end, spring DST change
    ("2025-09-29", "2025-10-03 12:00"),            # hourly -> quarter-hourly switch
    ("2025-10-25 06:00", "2025-10-27 18:45"),      # autumn DST (25-hour day)
])
def test_result_equals_a_direct_fetch(start, end):
    cache = PriceCache()
    cached = cache.get(FakeEntsoe(), _local(start), _local(end))
    direct = FakeEntsoe()(_local(start), _local(end)).reset_index(drop=True)
    pd.testing.assert_frame_equal(cached, direct)
    # And a second, fully cached request gives the same.
    pd.testing.assert_frame_equal(cache.get(FakeEntsoe(), _local(start), _local(end)), direct)


def test_dst_and_resolution_days_count_as_complete():
    fake = FakeEntsoe()
    for day, n in [(date(2025, 3, 30), 23), (date(2025, 10, 26), 100), (date(2025, 6, 1), 24),
                   (date(2025, 12, 1), 96)]:
        # Next local midnight (not +24 h, which is wrong on 23/25-hour days).
        df = fake(pd.Timestamp(day, tz=TZ), pd.Timestamp(day + timedelta(days=1), tz=TZ))
        local_day = df["timestamp"].dt.tz_localize("UTC").dt.tz_convert(TZ).dt.date == day
        assert local_day.sum() == n
        assert is_complete_day(day, df[local_day])
        assert not is_complete_day(day, df[local_day].iloc[:-1])


def test_incomplete_days_are_not_stored():
    # ENTSO-E hasn't published beyond 2025-06-10 12:00: that day is partial.
    fake, cache = FakeEntsoe(drop_from=_local("2025-06-10 12:00")), PriceCache()
    out = cache.get(fake, _local("2025-06-08"), _local("2025-06-10 23:00"))
    assert out["timestamp"].max() < pd.Timestamp("2025-06-10 10:00")  # 12:00 local = 10:00 UTC
    assert cache.cached_days() == [date(2025, 6, 8), date(2025, 6, 9)]
    fake.calls.clear()
    cache.get(fake, _local("2025-06-08"), _local("2025-06-10 23:00"))
    assert fake.calls == [(_local("2025-06-10"), _local("2025-06-11"))]


def test_disk_cache_survives_a_new_instance(tmp_path):
    fake = FakeEntsoe()
    first = PriceCache(tmp_path).get(fake, _local("2025-05-01"), _local("2025-05-03"))
    assert sorted(p.name for p in tmp_path.iterdir())[:3] == ["2025-05-01.csv", "2025-05-02.csv", "2025-05-03.csv"]
    fake.calls.clear()
    again = PriceCache(tmp_path).get(fake, _local("2025-05-01"), _local("2025-05-02 23:00"))
    assert fake.calls == []
    pd.testing.assert_frame_equal(again, first[first["timestamp"] < pd.Timestamp("2025-05-02 22:00")].reset_index(drop=True))


def test_corrupt_disk_file_is_refetched(tmp_path):
    PriceCache(tmp_path).get(FakeEntsoe(), _local("2025-05-01"), _local("2025-05-01 23:00"))
    (tmp_path / "2025-05-01.csv").write_text("not,a\nprice,file\n")
    fake = FakeEntsoe()
    PriceCache(tmp_path).get(fake, _local("2025-05-01"), _local("2025-05-01 23:00"))
    assert len(fake.calls) == 1


def test_errors_propagate_but_cached_days_need_no_call():
    cache = PriceCache()
    cache.get(FakeEntsoe(), _local("2025-07-01"), _local("2025-07-02 23:00"))

    def down(start, end):
        raise EntsoeFetchError("ENTSO-E down", kind="unavailable")

    # Fully cached: works even though ENTSO-E is down.
    assert len(cache.get(down, _local("2025-07-01"), _local("2025-07-02 23:00"))) == 48
    # A missing day: the error reaches the caller (the app shows its message).
    with pytest.raises(EntsoeFetchError):
        cache.get(down, _local("2025-07-01"), _local("2025-07-03 23:00"))


def test_cached_wrapper_uses_patched_fetch_and_default_cache(monkeypatch):
    calls = []

    def fake_fetch(api_key, start, end, country_code="NL"):
        calls.append(api_key)
        return FakeEntsoe()(start, end)

    monkeypatch.setattr(data_loader, "fetch_entsoe_prices", fake_fetch)
    a = data_loader.fetch_entsoe_prices_cached("key", pd.Timestamp("2025-08-01"), pd.Timestamp("2025-08-02"))
    b = data_loader.fetch_entsoe_prices_cached("key", pd.Timestamp("2025-08-01"), pd.Timestamp("2025-08-02"))
    assert calls == ["key"]  # second call served from price_cache.default_cache()
    pd.testing.assert_frame_equal(a, b)
    assert price_cache.default_cache().cached_days()[:2] == [date(2025, 8, 1), date(2025, 8, 2)]
