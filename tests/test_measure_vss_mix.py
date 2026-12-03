"""발전원 조합별 VSS.

dispatch_api/vss_mix_compute.py 의 순수 함수 + scripts/measure_vss_mix.py 껍데기.
"""

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shared.schemas import ScenarioProfile, UnitHour

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "services" / "dispatch_api") not in sys.path:
    sys.path.insert(0, str(ROOT / "services" / "dispatch_api"))
import vss_mix_compute as vmc  # noqa: E402

_PATH = ROOT / "scripts" / "measure_vss_mix.py"
_SPEC = importlib.util.spec_from_file_location("measure_vss_mix", _PATH)
mix = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(mix)


def _base(demand=100.0, solar=10.0, wind=5.0, hours=24) -> ScenarioProfile:
    return ScenarioProfile(demand_mw=[demand] * hours, solar_mw=[solar] * hours,
                           wind_mw=[wind] * hours)


# ── vss_mix_compute (서버·스크립트 공용) ───────────────────────────────────────


def test_scenario_set_uses_api_default_generator() -> None:
    """구간(m_t)·계획일 있는 기준 예측이면 API 기본 생성기(v4, 가중치 확률). 경고가 없으면 아무것도
    남기지 않는다."""
    logs = []
    start = datetime(2026, 11, 4, tzinfo=mix.forecast_client.KST)
    gen = vmc.scenario_set(_base().model_copy(update={"demand_margin_mw": [10.0] * 24,
                                                      "start": start}), logs.append)
    assert gen.generator == "v4" and gen.generator_note is None
    assert gen.v4_probability == "weighted" and gen.n_eff >= 30
    assert len(gen.scenarios) == 10 and all(s.scenario_id.startswith("U") for s in gen.scenarios)
    assert sum(s.probability for s in gen.scenarios) == pytest.approx(1.0)
    assert logs == []


def test_scenario_set_logs_generator_note() -> None:
    """구간이 없어 v3 로 폴백하면 생성기 경고를 남긴다 (조용히 다른 시나리오로 계산하지 않게)."""
    logs = []
    gen = vmc.scenario_set(_base(), logs.append)
    assert gen.generator == "v3" and gen.scenarios[0].scenario_id == "D-10"
    assert len(logs) == 1 and "경고" in logs[0] and gen.generator_note in logs[0]


def test_measure_base_records_conditions(monkeypatch) -> None:
    start = datetime(2026, 11, 4, tzinfo=mix.forecast_client.KST)
    base = _base().model_copy(update={"weather_input": "forecast", "start": start,
                                      "renewable_model": "lightgbm"})
    monkeypatch.setattr(vmc.units, "load_units", lambda: [])
    result = vmc.measure_base(base, mix.solver_options(), n_combos=0, log=lambda s: None)
    assert result["generator"] == "v3" and "m_t" in result["generator_note"]
    assert result["plan_day"] == "2026-11-04" and result["renewable_model"] == "lightgbm"
    assert "v4_probability" in result and "n_eff" in result  # v3 폴백이라 둘 다 None
    assert result["v4_probability"] is None and result["n_eff"] is None
    assert result["rows"] == []


def test_combos_are_15_and_full_first() -> None:
    combos = vmc.combos()
    assert len(combos) == 15
    assert combos[0] == ("원자력", "석탄", "LNG", "수력")
    assert len(set(combos)) == 15


def test_unit_ids_maps_coal_group_to_both_coal_fuels() -> None:
    fuel_of = {"coal_1": "bituminous_coal", "anthracite_1": "anthracite", "lng_1": "lng"}
    assert vmc.unit_ids(("석탄",), fuel_of) == ["coal_1", "anthracite_1"]


def test_is_short() -> None:
    assert vmc.is_short(1_816.0, 60_000.0)
    assert not vmc.is_short(110_000.0, 60_000.0)


def test_group_plan_counts_units_and_sums_output_per_hour() -> None:
    t0 = datetime(2026, 10, 28)
    fuel_of = {"coal_1": "bituminous_coal", "anthracite_1": "anthracite", "lng_1": "lng"}
    fs = [UnitHour(timestamp=t0 + timedelta(hours=h), unit_id=uid, on=on, p_mw=mw)
          for h in range(2)
          for uid, on, mw in (("coal_1", True, 100.0), ("anthracite_1", h == 1, 10.0 * h),
                              ("lng_1", False, 0.0))]
    plan = vmc.group_plan(fs, fuel_of, 2)
    assert plan["석탄"] == {"units": 2, "on": [1, 2], "mw": [100.0, 110.0]}
    assert plan["LNG"] == {"units": 1, "on": [0, 0], "mw": [0.0, 0.0]}
    assert plan["원자력"]["units"] == 0


def _row(combo, status="optimal", vss=None, short=False) -> dict:
    return {"combo": combo, "status": status, "vss_pct": vss, "bound_pct": None,
            "shed_mwh": 0.0, "short": short}


def test_extremes_rank_by_vss_among_normal_combos() -> None:
    """대시보드 결과 요약과 같다: 공급 정상 조합 중 VSS 최고·최저 (기준 포함)."""
    full = vmc.combos()[0]
    rows = [_row(full, vss=3.0), _row(("A",), vss=5.0), _row(("B",), vss=1.0),
            _row(("C",), vss=9.0, short=True), _row(("D",), status="failed")]
    high, low, excluded = vmc.extremes(rows)
    assert high["combo"] == ("A",) and low["combo"] == ("B",)
    assert [r["combo"] for r in excluded] == [("C",), ("D",)]
    assert vmc.extremes([_row(full, status="failed")])[:2] == (None, None)


def test_summarize_adds_delta_to_baseline() -> None:
    full = vmc.combos()[0]
    out = vmc.summarize([_row(list(full), vss=3.0), _row(("A",), vss=5.0)])  # JSON 이면 list
    assert out[1]["delta"] == pytest.approx(2.0)


def test_group_capacity_sums_units_per_group_and_adds_renewables() -> None:
    class U:
        def __init__(self, fuel: str, p_max_mw: float) -> None:
            self.fuel, self.p_max_mw = fuel, p_max_mw

    caps = vmc.group_capacity([U("bituminous_coal", 100.0), U("anthracite", 10.0),
                               U("lng", 50.0)], {"태양광": 12_000.0, "풍력": 8_000.0})
    assert caps["석탄"] == 110.0 and caps["LNG"] == 50.0 and caps["원자력"] == 0
    assert caps["태양광"] == 12_000.0


# ── scripts/measure_vss_mix.py ───────────────────────────────────────────────


def test_solver_options_come_from_config() -> None:
    # 허용오차가 크면 평균 계획(EV)이 최적이 아니어서 EEV·VSS 가 크게 흔들렸다
    # (석탄+LNG+수력: 0.5% → VSS 8.28%, 0.001% → 19.43%). 조합 비교는 거의 최적 해로 한다
    opts = mix.solver_options()
    assert opts.mip_gap <= 1e-4 and opts.time_limit_s == 120


def test_latest_plan_day_unavailable_stops_with_message(monkeypatch) -> None:
    def down(now=None):
        raise mix.forecast_client.ForecastUnavailableError("forecast_api 호출 실패: 연결 거부")

    monkeypatch.setattr(mix.forecast_client, "latest_base", down)
    with pytest.raises(SystemExit, match="forecast_api"):
        mix.base_forecast(None)


def test_require_weather_stops_on_fallback() -> None:
    """예보를 못 받아 관측 기상으로 폴백한 기준 예측이면 멈춘다."""
    mix.require_weather(_base().model_copy(update={"weather_input": "forecast"}), "forecast")
    with pytest.raises(SystemExit):
        mix.require_weather(_base().model_copy(update={"weather_input": "observed"}), "forecast")
