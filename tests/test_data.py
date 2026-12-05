import pytest
from src.data import validate, snapshot_hash

BAR = dict(date="2025-03-07", open=2, high=3, low=1, close=2, volume=0)

@pytest.mark.parametrize("change", [{"volume": -1}, {"volume": 2.5}, {"close": None},
                                    {"open": 4}, {"date": "2025-02-30"}, {"low": 0}])
def test_bad_bars(change):
    with pytest.raises(ValueError):
        validate([BAR | change])

def test_order_and_hash():
    later = BAR | {"date": "2025-03-10"}
    validate([BAR, later])
    assert snapshot_hash([later, BAR]) == snapshot_hash([BAR, later])
    with pytest.raises(ValueError):
        validate([BAR, BAR])
