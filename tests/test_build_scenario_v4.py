"""scripts/build_scenario_v4.py 의 순수 함수 (u_day·칸 나누기) + 저장된 확률표 검사."""

import importlib.util
import json
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "build_scenario_v4.py"
_SPEC = importlib.util.spec_from_file_location("build_scenario_v4", _PATH)
v4 = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(v4)

TABLE = Path(__file__).resolve().parents[1] / "config" / "scenario_v4.json"


def test_u_day_is_mean_error_over_margin() -> None:
    # 시간별 (실제 - 예측) / m = +1, -0.5 → 평균 +0.25
    assert v4.u_day([110.0, 95.0], [100.0, 100.0], [10.0, 10.0]) == pytest.approx(0.25)


def test_bin_bounds_open_ends_and_order() -> None:
    import math

    assert v4.bin_bounds([0.0]) == [(-math.inf, 0.0), (0.0, math.inf)]
    with pytest.raises(ValueError):
        v4.bin_bounds([0.5, 0.2])


def test_make_bins_mean_and_share_not_midpoint() -> None:
    days = {"d1": -0.9, "d2": -0.1, "d3": 0.1, "d4": 0.3, "d5": 0.0}
    bins = v4.make_bins(days, [0.0, 0.2])
    assert [b["n_days"] for b in bins] == [2, 2, 1]  # 0.0 은 위 칸 [0, 0.2) 에 든다
    assert bins[0]["u_s"] == pytest.approx(-0.5)  # 칸 가운데가 아니라 든 값의 평균
    assert bins[1]["u_s"] == pytest.approx(0.05) and bins[1]["days"] == ["d3", "d5"]
    assert [b["probability"] for b in bins] == pytest.approx([0.4, 0.4, 0.2])
    assert bins[0]["lower"] is None and bins[-1]["upper"] is None


def test_make_bins_stops_on_empty_bin() -> None:
    with pytest.raises(v4.EmptyBinError, match="빈 칸 1개"):
        v4.make_bins({"d1": -0.1, "d2": 0.1, "d3": 0.5}, [0.0, 0.2, 0.4])


def test_model_asof_by_config() -> None:
    """확률표용 예측 모델: backtest_monthly 면 그 날이 속한 달의 백테스트 모델,
    serving 이면 서빙 모델."""
    from datetime import date

    assert v4.model_asof(date(2026, 3, 1), "backtest_monthly") == "2026-03"
    assert v4.model_asof(date(2026, 3, 31), "backtest_monthly") == "2026-03"
    assert v4.model_asof(date(2026, 3, 1), "serving") is None
    with pytest.raises(ValueError):
        v4.model_asof(date(2026, 3, 1), "other")


def test_add_day_features_adds_temperature_and_predicted_peak() -> None:
    """예측은 다시 돌리지 않고 날마다 전날 기온 예보 일평균과 예측 피크만 더한다."""
    table = {"days": [{"day": "2026-01-01", "u_day": 0.3, "predicted_mw": [1.0, 5.0, 2.0]},
                      {"day": "2026-01-02", "u_day": -0.1, "predicted_mw": [4.0, 3.0, 1.0]}]}
    out = v4.add_day_features(table, lambda day: {"2026-01-01": -2.5, "2026-01-02": 3.0}[
        day.isoformat()])
    assert [d["temperature_c"] for d in out["days"]] == [-2.5, 3.0]
    assert [d["predicted_peak_mw"] for d in out["days"]] == [5.0, 4.0]
    assert [d["u_day"] for d in out["days"]] == [0.3, -0.1]


def test_saved_table_matches_config() -> None:
    """저장된 표가 지금 config 의 경계·기간으로 만든 것인지 (config 만 바꾸고 다시 안 만든 경우)."""
    import sys

    sys.path.insert(0, str(_PATH.parents[1] / "services" / "dispatch_api"))
    from units import cfg_value, read_stochastic_yaml

    raw = read_stochastic_yaml()["scenario_generator"]
    table = json.loads(TABLE.read_text(encoding="utf-8"))
    assert table["bin_edges"] == cfg_value(raw["v4_bin_edges"], "m_t 배")
    assert table["period"] == cfg_value(raw["v4_period"], "date")
    weather = cfg_value(read_stochastic_yaml()["forecast"]["weather_input"], "-")
    assert table["weather_input"] == weather  # 기상 조건을 바꾸고 표를 다시 안 만든 경우
    assert table["forecast_model"] == cfg_value(raw["v4_forecast_model"], "-")
    assert len(table["bins"]) == len(table["bin_edges"]) + 1
    assert sum(b["n_days"] for b in table["bins"]) == table["n_days"] == len(table["days"])
    assert sum(b["probability"] for b in table["bins"]) == pytest.approx(1.0)
    # 가중치 확률용 날별 값 (기온은 전날 예보 일평균, 피크는 실측이 아닌 예측)
    for d in table["days"]:
        assert isinstance(d["temperature_c"], float)
        assert d["predicted_peak_mw"] == max(d["predicted_mw"])
    # 칸 평균이 칸 안에 있다
    for b in table["bins"]:
        assert (b["lower"] is None or b["u_s"] >= b["lower"])
        assert (b["upper"] is None or b["u_s"] < b["upper"])
