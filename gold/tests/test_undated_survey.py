"""A survey is identified by upc + phase + cycle + detected_on: Silver rows without detected_on stop Gold."""
import pandas as pd
import pytest

from ris_kpi.common.silver import drop_undated


def test_undated_rows_stop_gold():
    df = pd.DataFrame({"upc": ["A", "B"], "zone": ["Z"] * 2, "phase": ["1"] * 2, "cycle": ["1"] * 2,
                       "detected_on": pd.array(["2026-12-05", None], dtype="string")})
    with pytest.raises(ValueError, match="without detected_on"):
        drop_undated(df, "master_roughness_parent")


def test_dated_rows_unchanged():
    df = pd.DataFrame({"upc": ["A"], "detected_on": pd.array(["2026-12-05"], dtype="string")})
    assert drop_undated(df, "t").equals(df)
