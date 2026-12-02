import pytest

import price_cache


@pytest.fixture(autouse=True)
def _fresh_price_cache():
    """Each test gets an empty, memory-only price cache, so tests never share
    (fake) prices through the process-wide cache or write to .cache/."""
    price_cache.set_default_cache(price_cache.PriceCache(cache_dir=None))
    yield
    price_cache.set_default_cache(None)
