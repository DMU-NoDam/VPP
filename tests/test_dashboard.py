"""대시보드 로직(logic.py) 단위 테스트 + 화면(app.py) 스모크 테스트.

서비스끼리는 import하지 않으므로, test_health 처럼 파일 경로로 직접 로드한다.
"""

import importlib.util
import json
import math
import re
import sys
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import requests

DASHBOARD_DIR = Path(__file__).resolve().parents[1] / "services" / "dashboard"
CONFIG = Path(__file__).resolve().parents[1] / "config" / "dashboard.yaml"


def _load_logic():
    spec = importlib.util.spec_from_file_location("logic", DASHBOARD_DIR / "logic.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["logic"] = module  # app.py 가 `import logic` 으로 같은 모듈을 쓰게
    spec.loader.exec_module(module)
    return module


logic = _load_logic()


@pytest.fixture(scope="module")
def settings():
    return logic.load_settings(CONFIG)


@pytest.fixture(scope="module")
def df(settings):
    return logic.sample_timeseries(settings)


# ── 설정·판정 ────────────────────────────────────────────────────────────────


def test_load_settings_reads_targets_and_fleet(settings) -> None:
    assert settings.reserve_warning_pct == 7.0
    assert settings.reserve_critical_pct == 5.0
    assert set(logic.HIGHER_IS_BETTER) == set(settings.targets)
    assert [f.code for f in settings.fleet][:2] == ["nuclear", "hydro"]
    assert len(settings.crisis) >= 3


def test_load_settings_finds_repo_config() -> None:
    assert logic.load_settings().targets == logic.load_settings(CONFIG).targets


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("vss_pct", 3.0, True),
        ("vss_pct", 2.9, False),
        ("mape_24h_pct", 4.0, True),
        ("mape_24h_pct", 4.1, False),
        ("milp_latency_s", 9.9, True),
    ],
)
def test_meets(settings, key: str, value: float, expected: bool) -> None:
    assert logic.meets(settings, key, value) is expected


def test_meets_ignores_float_noise(settings) -> None:
    # dispatch_api 피크 감소율이 4.999999999999973 처럼 기준과 같은 값을 부동소수 오차로 줄 때
    assert logic.meets(settings, "ess_peak_cut_pct", 4.999999999999973)
    assert not logic.meets(settings, "ess_peak_cut_pct", 4.99)


def test_target_text(settings) -> None:
    assert logic.target_text(settings, "milp_saving_pct") == "≥ 10%"
    assert logic.target_text(settings, "milp_latency_s") == "≤ 10초"


@pytest.mark.parametrize(
    ("reserve", "label"), [(4.9, "Critical"), (5.0, "Warning"), (6.9, "Warning"), (7.0, "Normal")]
)
def test_reserve_status(settings, reserve: float, label: str) -> None:
    assert logic.reserve_status(settings, reserve)[0] == label


# ── 목업·계산 ────────────────────────────────────────────────────────────────


def test_sample_timeseries_balances_supply(settings, df) -> None:
    assert len(df) == 24
    supply = sum(df[f"{f.code}_mw"] for f in settings.fleet) + df.shed_mw
    assert (supply - df.net_load_mw).abs().max() < 1e-6


def test_plan_ess_respects_limits(settings, df) -> None:
    ess = settings.ess
    assert df.ess_charge_mw.max() <= ess.power_mw + 1e-6
    assert df.ess_discharge_mw.max() <= ess.power_mw + 1e-6
    assert df.ess_soc_pct.min() >= -1e-6
    assert df.ess_soc_pct.max() <= 100 + 1e-6
    # 충전 에너지 x 효율 = 방전 에너지
    stored = df.ess_charge_mw.sum() * ess.round_trip_efficiency
    assert stored == pytest.approx(df.ess_discharge_mw.sum(), rel=1e-6)


def test_plan_ess_zero_capacity_does_nothing() -> None:
    charge, discharge, soc = logic.plan_ess([1.0, 2.0], logic.EssSpec(0, 0, 0.85))
    assert charge == discharge == soc == [0.0, 0.0]


def test_plan_ess_shortage_reduces_budget() -> None:
    # 첫 방전 전 충전 시간이 1시간뿐이라 에너지가 모자라면 예산을 줄여 다시 푼다.
    demand = [10.0, 100.0, 100.0]
    charge, discharge, _ = logic.plan_ess(demand, logic.EssSpec(20, 100, 0.5))
    assert sum(charge) * 0.5 == pytest.approx(sum(discharge))
    assert max(charge) <= 20


def test_peak_reduction_meets_target_with_ess(settings, df) -> None:
    before, after, pct = logic.peak_reduction(df)
    assert after < before
    assert pct == pytest.approx((before - after) / before * 100)
    assert logic.meets(settings, "ess_peak_cut_pct", pct)


def test_apply_scenario(settings, df) -> None:
    row = df.iloc[12]
    heat, drop, ramp = settings.crisis
    assert logic.apply_scenario(row, heat)[0] == pytest.approx(row.demand_mw * 1.15)
    assert logic.apply_scenario(row, drop)[1] == pytest.approx(row.available_capacity_mw - 1400)
    assert logic.apply_scenario(row, ramp)[1] == pytest.approx(
        row.available_capacity_mw - row.solar_mw * 0.5
    )


def test_crisis_table_has_row_per_scenario(settings, df) -> None:
    table = logic.crisis_table(df, settings)
    assert list(table["시나리오"]) == [sc.name for sc in settings.crisis]
    assert table["5% 유지"].dtype == bool


def test_carbon_by_fuel_matches_timeseries(settings, df) -> None:
    table = logic.carbon_by_fuel(df, settings)
    assert table["배출량(tCO2)"].sum() == pytest.approx(df.carbon_ton.sum(), abs=len(table))


def test_forecast_metrics(settings) -> None:
    fc = logic.sample_forecast(settings)
    m = logic.forecast_metrics(fc, settings)
    assert len(fc) == 168
    assert set(m) == {k for k in settings.targets if k.startswith(("mape", "pi_", "nmae"))}
    assert 0 <= m["pi_coverage_pct"] <= 100


def test_forecast_metrics_perfect_forecast(settings) -> None:
    fc = pd.DataFrame({
        "demand_actual_mw": [100.0, 200.0], "demand_fc_mw": [100.0, 200.0],
        "demand_lo_mw": [90.0, 190.0], "demand_hi_mw": [110.0, 210.0],
        "solar_actual_mw": [0.0, 5.0], "solar_fc_mw": [0.0, 5.0],
        "wind_actual_mw": [1.0, 1.0], "wind_fc_mw": [1.0, 1.0],
    })
    m = logic.forecast_metrics(fc, settings)
    assert m["mape_24h_pct"] == 0 and m["nmae_wind_pct"] == 0
    assert m["pi_coverage_pct"] == 100


def _forecast_response() -> dict:
    """forecast_api ForecastResponse 모양 (services/forecast_api/schemas.py)."""
    def target(start: str, pred: float, metrics: dict) -> dict:
        ts = pd.date_range(start, periods=3, freq="h")
        return {
            "model_used": "lightgbm", "pi_method": "conformal", "metrics": metrics,
            "points": [
                {"datetime": t.isoformat(), "predicted": pred + i,
                 "lower_bound": pred + i - 10, "upper_bound": pred + i + 10}
                for i, t in enumerate(ts)
            ],
        }

    return {
        "result_code": "00", "result_msg": "OK", "generated_at": "2026-10-23T10:00:00",
        "horizon_hours": 3,
        "forecasts": {
            "demand": target("2026-10-17 10:00", 60000.0,
                             {"mape": 0.9, "nmae": 0.88, "coverage": 90.0}),
            "solar": target("2026-09-19 00:00", 0.0, {"mape": 1800.0, "nmae": 7.2}),
            "wind": target("2026-09-19 00:00", 500.0, {"mape": 78.0, "nmae": 11.0}),
        },
    }


def test_parse_forecast() -> None:
    fc, m = logic.parse_forecast(_forecast_response())
    assert list(fc.hour) == [0, 1, 2]
    assert fc.ts.iloc[0] == pd.Timestamp("2026-10-17 10:00")
    assert (fc.demand_lo_mw < fc.demand_fc_mw).all() and (fc.demand_fc_mw < fc.demand_hi_mw).all()
    assert "demand_actual_mw" not in fc
    assert m["mape_horizon"] == "24h"  # horizon_hours 3 <= 24 이면 24h 성적
    assert m["mape_24h_pct"] == 0.9 and m["pi_coverage_pct"] == 90.0
    assert m["nmae_solar_pct"] == 7.2 and m["nmae_wind_pct"] == 11.0
    assert m["solar_start"] == pd.Timestamp("2026-09-19")


def test_parse_forecast_168h_metric() -> None:
    data = _forecast_response()
    data["horizon_hours"] = 168
    _, m = logic.parse_forecast(data)
    assert m["mape_horizon"] == "168h" and m["mape_168h_pct"] == 0.9
    assert "mape_24h_pct" not in m


def test_parse_forecast_demand_only() -> None:
    data = _forecast_response()
    data["forecasts"] = {"demand": data["forecasts"]["demand"]}
    _, m = logic.parse_forecast(data)
    assert "nmae_solar_pct" not in m and "solar_start" not in m


def test_parse_forecast_rejects_missing_demand() -> None:
    data = _forecast_response()
    del data["forecasts"]["demand"]
    with pytest.raises(KeyError):
        logic.parse_forecast(data)


def test_sample_dispatch_summary(settings, df) -> None:
    s = logic.sample_dispatch_summary(df, settings)
    assert s["saving_pct"] == pytest.approx(12.4)
    assert s["milp_cost_won"] == pytest.approx(df.fuel_cost_won.sum())


def test_parse_stochastic_sample_matches_schema_sample() -> None:
    data = logic.parse_stochastic(logic.sample_stochastic())
    assert data["vss_won"] == pytest.approx(data["eev_won"] - data["rp_won"])
    assert data["vss_pct"] == pytest.approx(3.51, abs=0.01)


def _milp_response(status: str = "optimal", hours: int = 24, carbon: float = 744_000.0) -> dict:
    """MilpResponse(shared/schemas.py) 에서 대시보드가 읽는 필드만 채운 응답."""
    return {
        "status": status,
        "horizon_h": hours,
        "timestamps": [f"2026-09-17T{h:02d}:00:00+09:00" for h in range(hours)],
        "model_size": {"n_variables": 2880, "n_binaries": 696, "n_constraints": 4589,
                       "build_time_s": 0.2, "solve_time_s": 1.4, "total_time_s": 1.6},
        "cost": {"fuel_won": 7.8e10, "startup_won": 3.3e8, "recourse_won": 0.0,
                 "shed_won": 0.0, "total_won": 7.86e10},
        "baseline": {"total_cost_won": 8.16e10, "cost_reduction_pct": 3.7,
                     "carbon_total_ton": 716_000.0},
        "carbon": {"total_ton": carbon, "hourly_ton": [carbon / hours] * hours,
                   "by_fuel_ton": {"bituminous_coal": carbon - 4000.0, "lng": 4000.0},
                   "intensity_ton_per_mwh": 0.5},
        "constraints": [{"name": "수급 균형", "ok": True, "detail": ""},
                        {"name": "예비율", "ok": False, "detail": "t=3"}],
        "ess": {
            "charge_mw": [100.0] * hours, "discharge_mw": [0.0] * hours,
            "soc_pct": [50.0] * hours, "peak_before_mw": 71930.0, "peak_after_mw": 68334.0,
            "peak_reduction_pct": 5.0, "target_met": True,
        },
        "carbon_reduction": {
            "target_pct": 5.0, "cap_ton": carbon * 0.95, "status": "optimal",
            "valid": True, "optimal": True, "achieved": True,
            "accounting_basis": "configured_generator_factors", "factor_unit": "tCO2/MWh",
            "reference_ton": carbon, "plan_ton": carbon * 0.95, "reduction_pct": 5.0,
            "max_reduction_pct": None,
            "reference_cost_won": 7.86e10, "plan_cost_won": 8.3e10,
            "cost_increase_pct": 5.6, "cost_reduction_pct": 1.8,
            "abatement_cost_krw_per_ton": 118_000.0,
            "hourly_ton": [carbon * 0.95 / hours] * hours,
            "by_fuel_ton": {"bituminous_coal": carbon * 0.95 - 9000.0, "lng": 9000.0},
            "by_fuel_delta_mwh": {"bituminous_coal": -11_000.0, "lng": 11_000.0},
            "by_fuel_delta_ton": {"bituminous_coal": -42_200.0, "lng": 5_000.0},
            "unit_changes": [
                {"unit_id": "coal_1", "fuel": "bituminous_coal", "energy_mwh": 9_000.0,
                 "energy_delta_mwh": -11_000.0, "on_hours": 24, "on_hours_delta": 0,
                 "startups": 0, "startups_delta": 0},
                {"unit_id": "lng_9", "fuel": "lng", "energy_mwh": 11_000.0,
                 "energy_delta_mwh": 11_000.0, "on_hours": 24, "on_hours_delta": 6,
                 "startups": 1, "startups_delta": 1},
            ],
            "ess": None,
            "checks": [{"name": "수급 균형", "ok": True, "detail": ""},
                       {"name": "탄소 상한", "ok": True, "detail": ""}],
            "elapsed_s": 0.9, "notes": ["기준은 비용 최소 MILP 계획"],
        },
        "notes": ["mode=cost"],
        "merit_order": [{"rank": 2, "fuel": "lng"}, {"rank": 1, "fuel": "nuclear"}],
        # 0시 충전 500 MW, 1시 방전 300 MW, 나머지 0 → Σp + ESS = 순수요
        "hours": [{"demand_mw": 50_000.0, "ess_mw": {0: -500.0, 1: 300.0}.get(h, 0.0)}
                  for h in range(hours)],
        "units": [
            {"timestamp": f"2026-09-17T{h:02d}:00:00+09:00", "unit_id": uid, "on": True,
             "p_mw": mw + {0: 500.0, 1: -300.0}.get(h, 0.0) * (uid == "lng_1")}
            for h in range(hours)
            for uid, mw in (("nuclear_1", 30_000.0), ("lng_1", 20_000.0))
        ],
    }


def test_parse_milp_reads_baseline_and_constraints() -> None:
    data = logic.parse_milp(_milp_response(), latency_s=2.9)
    assert data["day"] == date(2026, 9, 17)
    assert data["milp_cost_won"] == pytest.approx(7.86e10)
    assert data["rule_cost_won"] == pytest.approx(8.16e10)
    assert data["saving_pct"] == pytest.approx(3.7)
    assert data["latency_s"] == pytest.approx(2.9)
    assert data["solve_s"] == pytest.approx(1.4)
    assert data["constraints"] == {"수급 균형": True, "예비율": False}
    # 목업과 키가 같아야 화면 코드가 둘을 바꿔 쓸 수 있다
    assert set(logic.sample_dispatch_summary(
        pd.DataFrame({"fuel_cost_won": [1.0]}), logic.load_settings(CONFIG))) - {
        "n_scenarios"} <= set(data)


def test_parse_milp_reads_carbon_reduction() -> None:
    red = logic.parse_milp(_milp_response())["carbon_reduction"]
    assert red["valid"] and red["achieved"]
    assert red["reduction_pct"] == pytest.approx(5.0)
    assert red["cost_increase_pct"] == pytest.approx(5.6)
    assert red["cost_reduction_pct"] == pytest.approx(1.8)
    assert red["checks"] == {"수급 균형": True, "탄소 상한": True}


def test_parse_milp_without_carbon_reduction_is_none_block() -> None:
    """감축 분석을 생략한 응답도 그대로 읽힌다 (블록만 None)."""
    data = _milp_response()
    data["carbon_reduction"] = None
    assert logic.parse_milp(data)["carbon_reduction"] is None


def test_carbon_reduction_invalid_plan_keeps_no_numbers() -> None:
    """목표를 못 맞춘 계획은 감축률·비용을 0 으로 채우지 않는다."""
    data = _milp_response()
    data["carbon_reduction"].update({
        "valid": False, "optimal": False, "achieved": False, "status": "infeasible",
        "plan_ton": None, "reduction_pct": None, "plan_cost_won": None,
        "cost_increase_pct": None, "cost_reduction_pct": None,
        "abatement_cost_krw_per_ton": None, "max_reduction_pct": 3.2,
    })
    red = logic.parse_milp(data)["carbon_reduction"]
    assert not red["valid"] and "reduction_pct" not in red
    assert red["max_reduction_pct"] == pytest.approx(3.2)


def test_carbon_reduction_tables_show_fuel_switch() -> None:
    red = logic.parse_milp(_milp_response())["carbon_reduction"]
    fuels = logic.carbon_reduction_by_fuel(red, {"bituminous_coal": "유연탄", "lng": "가스"})
    coal = fuels.set_index("발전원").loc["유연탄"]
    assert coal["발전량 변화(MWh)"] == -11_000
    assert coal["배출량 변화(tCO2)"] == -42_200
    units = logic.carbon_reduction_units(red, {"lng": "가스"})
    assert list(units["발전기"]) == ["coal_1", "lng_9"]  # 변화량 큰 순
    assert units.set_index("발전기").loc["lng_9", "기동 횟수 변화"] == 1


def test_parse_milp_latency_falls_back_to_server_time() -> None:
    assert logic.parse_milp(_milp_response())["latency_s"] == pytest.approx(1.6)


@pytest.mark.parametrize(("source", "text"), [
    ("forecast", "예측 수요"),
    ("data", "실측 수요 (예측 대신)"),
    ("request", "지정 수요"),
])
def test_parse_milp_reads_demand_source(source: str, text: str) -> None:
    data = _milp_response()
    data["demand_source"] = source
    milp = logic.parse_milp(data)
    assert milp["demand_source"] == source
    assert logic.demand_source_text(milp) == text


def test_parse_milp_demand_source_defaults_to_data() -> None:
    # demand_source 가 없던 dispatch_api (2026-11-20 이전) 는 수집 실측으로 풀었다
    assert logic.parse_milp(_milp_response())["demand_source"] == "data"


@pytest.mark.parametrize("status", ["infeasible", "error"])
def test_parse_milp_without_solution_is_none(status: str) -> None:
    assert logic.parse_milp(_milp_response(status)) is None


def test_parse_milp_without_baseline_is_none() -> None:
    data = _milp_response()
    data["baseline"] = None
    assert logic.parse_milp(data) is None


def test_parse_milp_reads_hourly_plan_fields() -> None:
    data = _milp_response()
    for h in data["hours"]:
        h.update(supply_mw=55_000.0, reserve_pct=10.0, co2_t=31_000.0)
    data["merit_order"] = [
        {"rank": 2, "fuel": "lng", "fuel_cost_krw_per_mwh": 150_000.0, "capacity_mw": 20_000.0},
        {"rank": 1, "fuel": "nuclear", "fuel_cost_krw_per_mwh": 6_500.0, "capacity_mw": 26_050.0},
    ]
    milp = logic.parse_milp(data)
    assert milp["reserve_pct"] == [10.0] * 24 and milp["supply_mw"][0] == 55_000.0
    assert [m["fuel"] for m in milp["merit"]] == ["nuclear", "lng"]
    assert milp["ess_soc_pct"] == [50.0] * 24


def test_parse_milp_without_hourly_plan_fields_uses_nan() -> None:
    milp = logic.parse_milp(_milp_response())
    assert all(math.isnan(v) for v in milp["reserve_pct"])


def test_load_unit_specs_reads_repo_generators() -> None:
    specs = logic.load_unit_specs()
    assert specs["nuclear_1"] == ("nuclear", 5210.0)
    assert sum(1 for f, _ in specs.values() if f in ("bituminous_coal", "anthracite")) == 7


def test_parse_base_renewables_uses_plan_hours() -> None:
    """dispatch_api 기준 예측 (MILP 와 같은 계획일) → 시각별 태양광·풍력. ts 는 시간대 없이."""
    frame = logic.parse_base_renewables({"start": "2026-12-04T00:00:00+09:00",
                                         "demand_mw": [1.0, 1.0], "solar_mw": [0.0, 50.0],
                                         "wind_mw": [7.0, 8.0]})
    assert list(frame.ts) == [pd.Timestamp("2026-12-04 00:00"), pd.Timestamp("2026-12-04 01:00")]
    assert list(frame.solar_mw) == [0.0, 50.0] and list(frame.wind_mw) == [7.0, 8.0]


def test_fetch_milp_does_not_cache_failure(monkeypatch) -> None:
    """MILP 가 대기 시간을 넘겨 실패하면 캐시하지 않는다.

    서버가 풀리면 다음 새로고침에 바로 뜬다.
    """
    import streamlit as st

    sys.path.insert(0, str(DASHBOARD_DIR))
    import app

    st.cache_data.clear()
    replies = iter([logic.ApiResult(error="ReadTimeout"), logic.ApiResult(data={"status": "ok"})])
    monkeypatch.setattr(app.logic, "call_api", lambda *a, **k: next(replies))
    assert not app.fetch_milp("http://x", None, 1.0).ok
    assert app.fetch_milp("http://x", None, 1.0).ok
    assert app.fetch_milp("http://x", None, 1.0).ok  # 성공은 캐시 (더 부르지 않는다)
    st.cache_data.clear()


def test_parse_base_renewables_without_start_is_empty() -> None:
    assert logic.parse_base_renewables({"solar_mw": [1.0], "wind_mw": [1.0]}).empty


def test_carbon_tradeoff_compares_like_with_like() -> None:
    with_ess = logic.parse_milp(_milp_response(carbon=750_000.0))
    no_ess = logic.parse_milp(_milp_response(carbon=744_000.0))
    t = logic.carbon_tradeoff(with_ess, no_ess)
    assert t["ess_pct"] == pytest.approx((750_000 - 744_000) / 744_000 * 100)
    # Rule-based(ESS 없음) 는 ESS 없는 MILP 와 비교한다
    assert t["rule_pct"] == pytest.approx((744_000 - 716_000) / 716_000 * 100)
    assert t["rule_ton"] == pytest.approx(716_000)


def test_carbon_plan_table() -> None:
    with_ess = logic.parse_milp(_milp_response(carbon=750_000.0))
    no_ess = logic.parse_milp(_milp_response(carbon=744_000.0))
    table = logic.carbon_plan_table(with_ess, no_ess)
    assert list(table["계획"]) == ["Rule-based (ESS 없음)", "MILP (ESS 없음)", "MILP + ESS"]
    assert table["Rule-based 대비 배출"].iloc[0] == 0
    assert table["Rule-based 대비 배출"].iloc[1] == pytest.approx(3.91, abs=0.01)
    assert table["Rule-based 대비 비용"].iloc[2] == pytest.approx(-3.68, abs=0.01)
    assert pd.isna(table["배출집약도(tCO2/MWh)"].iloc[0])


def test_milp_carbon_by_fuel() -> None:
    with_ess = logic.parse_milp(_milp_response(carbon=750_000.0))
    no_ess = logic.parse_milp(_milp_response(carbon=744_000.0))
    table = logic.milp_carbon_by_fuel(with_ess, no_ess, {"lng": "가스"})
    assert list(table["발전원"]) == ["bituminous_coal", "가스"]
    assert table["차이(tCO2)"].sum() == 6000


def test_load_unit_fuels_reads_repo_config() -> None:
    fuels = logic.load_unit_fuels(CONFIG.parent / "generators.yaml")
    assert fuels["nuclear_1"] == "nuclear"
    assert set(fuels.values()) <= {"nuclear", "bituminous_coal", "anthracite", "lng", "oil",
                                   "hydro"}


def test_milp_fuel_stack_balances_net_demand() -> None:
    milp = logic.parse_milp(_milp_response())
    stack = logic.milp_fuel_stack(milp, {"nuclear_1": "nuclear", "lng_1": "lng"})
    # merit order 순 (rank 1 원자력 먼저), ESS 는 뒤에
    assert list(dict.fromkeys(stack.fuel)) == ["nuclear", "lng", "ess_discharge", "ess_charge"]
    # 시간마다 발전 + (방전 − 충전) = 순수요
    by_hour = stack.groupby("hour")["mw"].sum()
    assert by_hour.tolist() == pytest.approx(milp["demand_mw"])
    assert stack.loc[stack.fuel == "ess_charge", "mw"].tolist() == [-500.0]


def test_milp_fuel_stack_unknown_unit_and_no_units() -> None:
    milp = logic.parse_milp(_milp_response())
    assert "unknown" in set(logic.milp_fuel_stack(milp, {"nuclear_1": "nuclear"}).fuel)
    milp["units"] = []
    assert logic.milp_fuel_stack(milp, {}).empty


def test_milp_ess_frame() -> None:
    frame = logic.milp_ess_frame(_milp_response(hours=24)["ess"])
    assert list(frame.columns) == ["hour", "ess_charge_mw", "ess_discharge_mw", "ess_soc_pct"]
    assert len(frame) == 24 and frame.hour.iloc[-1] == 23


# ── REST ─────────────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, status: int, body=None, bad_json: bool = False) -> None:
        self.status_code = status
        self._body = body
        self._bad_json = bad_json

    def json(self):
        if self._bad_json:
            raise ValueError("not json")
        return self._body


def test_call_api_ok(monkeypatch) -> None:
    monkeypatch.setattr(logic.requests, "request", lambda *a, **k: _FakeResponse(200, {"x": 1}))
    res = logic.call_api("GET", "http://svc/health", timeout=1.0)
    assert res.ok and res.data == {"x": 1} and res.latency_s is not None


def test_call_api_http_error(monkeypatch) -> None:
    monkeypatch.setattr(logic.requests, "request", lambda *a, **k: _FakeResponse(404))
    res = logic.call_api("POST", "http://svc/x", timeout=1.0)
    assert not res.ok and res.error == "HTTP 404"


def test_call_api_bad_json(monkeypatch) -> None:
    bad = _FakeResponse(200, bad_json=True)
    monkeypatch.setattr(logic.requests, "request", lambda *a, **k: bad)
    assert logic.call_api("GET", "http://svc/x", timeout=1.0).error == "JSON 아님"


def test_call_api_connection_error(monkeypatch) -> None:
    def boom(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", boom)
    res = logic.call_api("GET", "http://svc/x", timeout=1.0)
    assert not res.ok and res.error == "ConnectionError"


def test_service_urls_from_env(monkeypatch) -> None:
    monkeypatch.setenv("DISPATCH_URL", "http://dispatch_api:8002")
    assert logic.service_urls()["dispatch_api"] == "http://dispatch_api:8002"


def test_latest_row_and_mix() -> None:
    rows = [{"ts": "a", "demand_mw": 1}, {"ts": "b", "demand_mw": 2}]
    demand = logic.ApiResult(data={"rows": rows})
    assert logic.latest_row(demand)["demand_mw"] == 2
    assert logic.latest_row(logic.ApiResult(error="down")) is None

    mix = logic.ApiResult(data={"rows": [
        {"ts": "a", "fuel": "lng", "capacity_mw": 9.0, "trade_mwh": 5.0},
        {"ts": "b", "fuel": "lng", "capacity_mw": 9.0, "trade_mwh": 7.0},
        {"ts": "b", "fuel": "solar", "capacity_mw": 9.0, "trade_mwh": None},
        {"ts": "b", "fuel": "wind", "capacity_mw": 9.0, "trade_mwh": "None"},
    ]})
    assert logic.latest_mix(mix) == {"lng": 7.0}
    assert logic.latest_mix(logic.ApiResult(data={"rows": []})) == {}


# ── 조정·표시 ────────────────────────────────────────────────────────────────


def test_adjust_default_equals_base(settings, df) -> None:
    pd.testing.assert_frame_equal(logic.sample_timeseries(settings, adjust=logic.Adjust()), df)


def test_adjust_demand_and_outage(settings, df) -> None:
    adj = logic.sample_timeseries(settings, adjust=logic.Adjust(demand_pct=110, outage_mw=1400))
    assert adj.demand_mw.sum() == pytest.approx(df.demand_mw.sum() * 1.1)
    assert (df.available_capacity_mw - adj.available_capacity_mw).round(6).eq(1400).all()
    assert adj.coal_mw.sum() + adj.lng_mw.sum() > df.coal_mw.sum() + df.lng_mw.sum()


def test_adjust_ess_spec_override(settings) -> None:
    spec = logic.Adjust(ess_power_mw=0).ess_spec(settings.ess)
    assert spec.power_mw == 0 and spec.energy_mwh == settings.ess.energy_mwh
    no_ess = logic.sample_timeseries(settings, adjust=logic.Adjust(ess_power_mw=0))
    assert logic.peak_reduction(no_ess)[2] == 0


@pytest.mark.parametrize(
    ("func", "value", "compact", "expected"),
    [
        ("fmt_power", 84780, True, "84.8 GW"),
        ("fmt_power", 84780, False, "84,780 MW"),
        ("fmt_power", 950, True, "950 MW"),
        ("fmt_energy", 8100, True, "8.1 GWh"),
        ("fmt_won", 1.593e10, True, "159.3억원"),
        ("fmt_won", 2.5e12, True, "2.5조원"),
        ("fmt_won", -3.2e5, True, "-32.0만원"),
        ("fmt_won", 999, True, "999원"),
        ("fmt_won", 1.5e8, False, "150,000,000원"),
        ("fmt_ton", 747029, True, "747.0천 tCO2"),
        ("fmt_ton", 500, True, "500 tCO2"),
    ],
)
def test_formatters(func: str, value: float, compact: bool, expected: str) -> None:
    assert getattr(logic, func)(value, compact) == expected


def test_compare_table_flags_shortage(settings, df) -> None:
    adj = logic.sample_timeseries(settings, adjust=logic.Adjust(demand_pct=115, outage_mw=1400))
    table = logic.compare_table(settings, df, adj).set_index("지표")
    assert table.loc["하루 최저 예비율", "판정"] == "✗ 미달"
    assert table.loc["공급 부족량", "기본"] == "0 MWh"
    assert table.loc["공급 부족량", "변화"].startswith("+")
    assert table.loc["원 수요 피크", "변화"] == "+15.0%"


def test_compare_table_same_input_has_no_change(settings, df) -> None:
    table = logic.compare_table(settings, df, df, compact=False)
    assert set(table["변화"]) <= {"+0.0%", "+0.0%p", "—"}


def test_hourly_table(settings, df) -> None:
    table = logic.hourly_table(settings, df)
    assert len(table) == 24 and table["시각"].iloc[0] == "00:00"
    assert "원자력(MW)" in table.columns and "예비율(%)" in table.columns


# ── 분석 기간 (탄소·ESS) ─────────────────────────────────────────────────────


def test_sample_day_is_deterministic_and_weekday_aware(settings) -> None:
    from datetime import date

    thu, sun = date(2026, 10, 1), date(2026, 10, 4)
    a, b = logic.sample_day(settings, thu), logic.sample_day(settings, thu)
    pd.testing.assert_frame_equal(a, b)
    assert len(a) == 24 and (a["date"] == thu).all()
    assert a.ts.iloc[19] == pd.Timestamp("2026-10-01 19:00")
    # 일요일 계수(0.85)가 목요일(1.01)보다 작다
    assert logic.sample_day(settings, sun).demand_mw.sum() < a.demand_mw.sum()


def test_clamp_period_orders_and_limits() -> None:
    from datetime import date, timedelta

    d = date(2026, 10, 1)
    assert logic.clamp_period(d, d - timedelta(days=2)) == (d - timedelta(days=2), d)
    start, end = logic.clamp_period(d - timedelta(days=100), d)
    assert end == d and (end - start).days + 1 == logic.MAX_PERIOD_DAYS


def test_sample_period_and_daily_summary(settings) -> None:
    from datetime import date

    df = logic.sample_period(settings, date(2026, 9, 25), date(2026, 10, 1))
    assert len(df) == 7 * 24
    assert df.ts.is_monotonic_increasing

    daily = logic.daily_summary(df)
    assert len(daily) == 7
    assert daily["배출(tCO2)"].sum() == pytest.approx(df.carbon_ton.sum(), rel=1e-3)
    # ESS 는 하루 단위 피크 셰이빙이라 날마다 피크가 줄어든다
    assert (daily["피크 감소율(%)"] > 0).all()


# ── 화면 스모크 ──────────────────────────────────────────────────────────────


# 메뉴에서 빠진 예전 통합 관제(2D) 화면. 코드는 남아 있어 단독으로 띄워 검사한다
_OVERVIEW_SCRIPT = """
import streamlit as st
import app
st.session_state["vpp_overview"] = True
st.session_state["vpp_ctx"] = app.build_context()
app.page_overview()
"""


def _overview_app():
    from streamlit.testing.v1 import AppTest
    return AppTest.from_string(_OVERVIEW_SCRIPT, default_timeout=60)


def test_nav_control_tab_is_3d_view() -> None:
    """통합 관제 탭 = 3D 화면(첫 화면). 예전 2D 통합 관제·한눈에 보기 이름은 메뉴에 없다."""
    src = (DASHBOARD_DIR / "app.py").read_text(encoding="utf-8")
    nav = src[src.index("st.navigation(["):src.index("])", src.index("st.navigation(["))]
    assert re.search(r'st\.Page\(page_vpp_view, title="통합 관제",[^)]*default=True', nav)
    assert "page_overview" not in nav and "한눈에 보기" not in nav
    scene = (DASHBOARD_DIR / "vpp_scene.html").read_text(encoding="utf-8")
    assert "한눈에 보기" not in scene


def test_app_renders_without_services(monkeypatch) -> None:
    """모든 서비스가 꺼져 있어도 첫 화면(3D 통합 관제)이 끝까지 그려진다."""
    from streamlit.testing.v1 import AppTest

    def down(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", down)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = AppTest.from_file(str(DASHBOARD_DIR / "app.py"), default_timeout=60).run()
    assert not at.exception


def test_overview_renders_without_services(monkeypatch) -> None:
    """모든 서비스가 꺼져 있어도 예전 통합 관제 화면이 목업으로 끝까지 그려진다."""
    def down(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", down)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = _overview_app().run()
    assert not at.exception
    assert at.selectbox(key="crisis_scenario").options[0] == "없음"

    at.selectbox(key="crisis_scenario").select(at.selectbox(key="crisis_scenario").options[1]).run()
    at.slider(key="overview_hour").set_value(3).run()  # 관측 시각 (위기 시나리오 카드 안)
    assert not at.exception


@pytest.fixture
def fresh_cache():
    """st.cache_data 는 프로세스 단위라 AppTest 끼리 공유된다. 앞뒤 테스트에 결과가 새지 않게
    시작과 끝에 비운다."""
    import streamlit as st
    st.cache_data.clear()
    yield
    st.cache_data.clear()


def test_app_renders_with_milp(monkeypatch, fresh_cache) -> None:
    """dispatch_api 만 살아 있으면 최적화 결과·ESS·탄소 패널이 MILP 응답으로 그려진다."""
    calls: list[dict] = []

    def fake(method, url, json=None, params=None, timeout=None):
        if url.endswith(":8002/health"):
            return _FakeResponse(200, {"status": "ok"})
        if url.endswith("/dispatch/milp"):
            calls.append(json)
            return _FakeResponse(200, _milp_response())
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", fake)
    monkeypatch.delenv("DISPATCH_URL", raising=False)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = _overview_app().run()
    assert not at.exception
    page = "".join(m.value for m in at.markdown)
    assert "급전 계획 09/17 하루 (MILP)" in page  # 제목 줄의 계획 날짜
    assert ">MILP</span>" in page             # 최적화 결과 (cost 모드)
    assert ">MILP·peak</span>" in page        # ESS (peak_shaving 모드)
    assert "Rule-based 대비" in page          # 탄소 (ESS 연계 / ESS 없음)
    assert "아래부터 연료비 순" in page        # Merit Order 계획 스택
    assert "탄소 감축" in page
    # 기본 계획만 유닛 출력을 받는다
    # 탄소 감축 계획(solve 1회 추가)과 유닛 출력은 기본 계획에서만 받는다
    assert {(c.get("ess_mode"), c.get("use_ess", True), c["include_units"],
             c["include_carbon_reduction"]) for c in calls} == {
        (None, True, True, True), ("peak_shaving", True, False, False),
        (None, False, False, False)}


def test_app_adjust_controls(monkeypatch) -> None:
    """조정 슬라이더 → 비교표 표시, 단위 토글, 되돌리기가 동작한다."""
    def down(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", down)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = _overview_app().run()
    tables_before = len(at.dataframe)

    at.slider(key="adj_demand").set_value(115).run()
    at.slider(key="adj_outage").set_value(1400).run()
    assert not at.exception
    assert len(at.dataframe) == tables_before + 1  # 비교표가 나타난다

    at.toggle(key="compact_units").set_value(False).run()
    assert not at.exception

    reset = next(b for b in at.button if "되돌리기" in b.label)
    reset.click().run()
    assert at.slider(key="adj_demand").value == 100
    assert len(at.dataframe) == tables_before


def test_app_period_input(monkeypatch) -> None:
    """분석 기간을 7일로 바꿔도 한 화면이 오류 없이 그려진다."""
    from datetime import date, timedelta

    def down(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", down)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = _overview_app().run()
    today = date.today()
    at.date_input(key="period").set_value((today - timedelta(days=6), today)).run()
    assert not at.exception
    assert any("7일" in m.value for m in at.markdown)


@pytest.mark.parametrize("page", ["page_analysis", "page_data"])
def test_detail_pages_render(monkeypatch, page) -> None:
    """분석 상세·시간대 데이터 페이지가 7일 기간으로도 끝까지 그려진다."""
    from streamlit.testing.v1 import AppTest

    def down(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", down)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    script = f"""
from datetime import date, timedelta
import streamlit as st
import app
st.session_state.setdefault("period", (date.today() - timedelta(days=6), date.today()))
st.session_state["vpp_ctx"] = app.build_context()
app.{page}()
"""
    at = AppTest.from_string(script, default_timeout=60).run()
    assert not at.exception
    assert len(at.dataframe) >= 1


# ── Two-Stage · VSS 페이지 (발전원 조합 3D) ──────────────────────────────────


def _mix_data() -> dict:
    """scripts/measure_vss_mix.py 결과 모양의 작은 가짜 데이터 (24시간, 조합 3개)."""
    hours = 24
    solar = [500.0 if 7 <= h < 19 else 0.0 for h in range(hours)]

    def plan(**mw):
        return {g: {"units": 2 if g in mw else 0, "on": [2 if g in mw else 0] * hours,
                    "mw": [mw.get(g, 0.0)] * hours} for g in ("원자력", "석탄", "LNG", "수력")}

    def row(combo, vss, rp, short=False, shed=0.0, **mw):
        return {"combo": list(combo), "capacity_mw": 60_000.0, "short": short,
                "status": "optimal", "vss_pct": vss, "bound_pct": vss + 1, "shed_mwh": shed,
                "rp_won": rp, "eev_won": rp * 1.05, "ws_won": rp * 0.99, "plan": plan(**mw),
                "scenarios": [{"id": "D-02", "probability": 0.5, "total_won": rp, "shed_mwh": 0.0},
                              {"id": "D+02", "probability": 0.5, "total_won": rp,
                               "shed_mwh": shed}]}

    return {
        "plan_day": "2026-10-28", "start": "2026-10-28T00:00:00+09:00",
        "base_issued_at": "2026-10-27T11:00:00+09:00",
        "base": {"demand_mw": [50_000.0] * hours, "solar_mw": solar, "wind_mw": [300.0] * hours},
        "scenarios": [{"id": "D-02", "probability": 0.5, "demand_mw": [49_000.0] * hours},
                      {"id": "D+02", "probability": 0.5, "demand_mw": [51_000.0] * hours}],
        "rows": [
            row(("원자력", "석탄", "LNG", "수력"), 5.0, 1.0e11, 원자력=20_000.0, LNG=29_000.0),
            row(("원자력", "LNG"), 8.0, 1.1e11, 원자력=20_000.0, LNG=29_000.0),
            row(("석탄", "LNG"), 4.0, 1.2e11, 석탄=20_000.0, LNG=29_000.0),
            row(("수력",), 90.0, 9.9e11, short=True, shed=1e5, 수력=1_800.0),
        ],
    }


def _vss_mix():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import vss_mix

    return vss_mix


def test_vss_mix_rows_and_scenario_options() -> None:
    mix = _vss_mix()
    data = _mix_data()
    assert mix.baseline(data)["vss_pct"] == 5.0
    assert mix.find_row(data, ["LNG", "원자력"])["vss_pct"] == 8.0
    assert mix.find_row(data, []) is None
    assert mix.scenario_options(data) == ["-2%", "예측", "+2%"]
    assert mix.scenario_demand(data, "예측")[0] == 50_000.0
    assert mix.scenario_demand(data, "+2%")[0] == 51_000.0


def test_vss_mix_block_supply_day_and_night() -> None:
    mix = _vss_mix()
    data = _mix_data()
    row = mix.baseline(data)
    day, night = mix.block_supply(data, row, mix.DAY), mix.block_supply(data, row, mix.NIGHT)
    assert day["태양광"] == pytest.approx(500.0) and night["태양광"] == 0.0
    assert day["원자력"] == pytest.approx(20_000.0) and day["석탄"] == 0.0
    assert len(mix.hours(mix.DAY)) + len(mix.hours(mix.NIGHT)) == 24


def test_vss_mix_view_model_orders_combos_and_packs_supply() -> None:
    mix = _vss_mix()
    vm = mix.view_model(_mix_data())
    # 정상 조합은 VSS 큰 순, 공급 부족은 뒤로
    assert [c["key"] for c in vm["combos"]] == [
        "원자력 + LNG", "원자력 + 석탄 + LNG + 수력", "석탄 + LNG", "수력"]
    nuc_lng = vm["combos"][0]
    assert nuc_lng["delta"] == pytest.approx(3.0)
    assert nuc_lng["cost_delta_eok"] == pytest.approx(100.0)
    night = nuc_lng["supply"][mix.NIGHT]
    assert night["원자력"] == {"mw": pytest.approx(20_000.0), "on": 2, "units": 2}
    assert night["석탄"]["on"] == 0 and night["태양광"]["on"] == 0  # 밤에는 해가 없다
    assert nuc_lng["supply"][mix.DAY]["태양광"]["on"] == 1
    assert vm["combos"][-1]["status"] == "공급 부족"
    assert vm["combos"][-1]["scen"]["+2%"]["shed_mwh"] == pytest.approx(1e5)
    assert vm["scenarios"] == ["-2%", "예측", "+2%"]
    assert vm["demand"][mix.DAY]["+2%"] == pytest.approx(51_000.0)
    # 최대 순수요 = 높은 수요 시나리오 - 밤(태양광 0)의 풍력
    assert vm["peak_net_mw"] == pytest.approx(51_000.0 - 300.0)
    # 3D 물결선: 시나리오마다 24시간 수요 곡선
    assert len(vm["hourly"]["demand"]["+2%"]) == 24
    assert vm["hourly"]["demand"]["예측"][0] == pytest.approx(50_000.0)
    assert vm["capacity_mw"] == {}  # 설비용량이 없는 옛 결과 파일
    data = dict(_mix_data(), group_capacity_mw={"원자력": 20_840.0, "태양광": 12_000.0})
    assert mix.view_model(data)["capacity_mw"]["태양광"] == pytest.approx(12_000.0)


def test_vss_mix_reads_v4_scenarios() -> None:
    """v4 시나리오: 이름은 u 배수, 확률이 서로 다르다. 0 에 가까운 음수도 "예측" 아래쪽."""
    mix = _vss_mix()
    data = _mix_data()
    data["scenarios"] = [{"id": "U-0.03", "probability": 0.3, "demand_mw": [49_900.0] * 24},
                         {"id": "U+1.27", "probability": 0.7, "demand_mw": [52_000.0] * 24}]
    for r in data["rows"]:
        r["scenarios"] = [dict(s, id=i) for s, i in zip(r["scenarios"], ("U-0.03", "U+1.27"))]
    data["generator"], data["weather_input"] = "v4", "forecast"
    assert mix.scenario_label("U+1.27") == "+1.27배" and mix.scenario_label("D+06") == "+6%"
    assert mix.scenario_options(data) == ["-0.03배", "예측", "+1.27배"]
    vm = mix.view_model(data)
    assert vm["probability"] == {"-0.03배": 0.3, "+1.27배": 0.7}
    assert (vm["generator"], vm["weather_input"]) == ("v4", "forecast")
    assert set(vm["combos"][0]["scen"]) == {"-0.03배", "+1.27배"}


def test_vss_mix_scenario_caption_follows_generator() -> None:
    mix = _vss_mix()
    data = _mix_data()
    assert "확률 각 0.5" in mix.scenario_caption(data)  # 옛 v3 파일: 균등 확률
    data["generator"], data["weather_input"] = "v4", "forecast"
    data["scenarios"] = [{"id": "U-0.03", "probability": 0.3, "demand_mw": [1.0] * 24},
                         {"id": "U+1.27", "probability": 0.7, "demand_mw": [1.0] * 24}]
    text = mix.scenario_caption(data)
    assert "90% 구간" in text and "30.0~70.0%" in text and "전날 기상 예보" in text


def test_vss_mix_old_file_defaults() -> None:
    """생성기·기상 키가 없는 옛 (v3) 결과 파일도 읽는다."""
    vm = _vss_mix().view_model(_mix_data())
    assert vm["generator"] == "v3" and vm["weather_input"] is None
    assert vm["probability"] == {"-2%": 0.5, "+2%": 0.5}


def test_vss_mix_comparison_and_extremes() -> None:
    mix = _vss_mix()
    frame = mix.comparison_frame(_mix_data())
    assert list(frame["상태"]) == ["정상", "정상", "정상", "공급 부족"]
    assert frame.loc[1, "기준 대비(%p)"] == pytest.approx(3.0)
    assert frame.loc[2, "비용 차이(억원)"] == pytest.approx(200.0)
    high, low = mix.extremes(frame)
    # 공급 정상 조합 중 VSS 절댓값 최고·최저. 공급 부족(수력, 90%)은 빠진다
    assert high["조합"] == "원자력 + LNG" and low["조합"] == "석탄 + LNG"
    # 기준(전체 켬)도 후보다: 기준이 가장 높으면 기준이 최고
    data = _mix_data()
    data["rows"][0]["vss_pct"] = 9.0
    high, low = mix.extremes(mix.comparison_frame(data))
    assert high["조합"] == "원자력 + 석탄 + LNG + 수력" and low["조합"] == "석탄 + LNG"


def _two_stage_page_script() -> None:
    """AppTest 가 실행할 스크립트: Two-Stage 페이지만 단독으로 띄운다."""
    import page_stochastic_test
    import ui

    ui.inject_custom_css()
    page_stochastic_test.render()


def _page():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import page_stochastic_test

    return page_stochastic_test


def _no_live(monkeypatch, live=None) -> None:
    """dispatch_api 를 부르지 않게 서버 결과 조회를 바꿔 끼운다."""
    monkeypatch.setattr(_page(), "fetch_live", lambda: live)


def test_vss_mix_pick_source_prefers_server_result() -> None:
    mix = _vss_mix()
    snap = {"plan_day": "2026-11-04"}
    live = {"state": "done", "computed_at": "2026-12-03T11:05:00+09:00",
            "result": {"plan_day": "2026-12-04"}}
    data, src = mix.pick_source(live, snap)
    assert data["plan_day"] == "2026-12-04" and src["kind"] == "live" and src["state"] == "done"
    # 서버가 새 계획일을 계산 중이어도 이전 결과가 있으면 그걸 보여 주고 상태를 알린다
    data, src = mix.pick_source({**live, "state": "running"}, snap)
    assert data["plan_day"] == "2026-12-04" and src["state"] == "running"
    # 서버 결과가 없거나 (계산 전, 꺼짐) 응답이 없으면 저장소 스냅샷
    for no in (None, {"state": "pending", "result": None}):
        data, src = mix.pick_source(no, snap)
        assert data is snap and src["kind"] == "snapshot"
    assert mix.pick_source(None, None) == (None, {"kind": "snapshot"})


def test_two_stage_page_shows_server_result(monkeypatch) -> None:
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    mix = _vss_mix()
    st.cache_data.clear()
    monkeypatch.setattr(mix, "load", lambda path=None: None)  # 스냅샷이 없어도
    live = {"state": "done", "computed_at": "2026-12-03T11:05:00+09:00", "result": _mix_data()}
    _no_live(monkeypatch, live)
    at = AppTest.from_function(_two_stage_page_script, default_timeout=30).run()
    assert not at.exception and not at.warning
    assert any("서버" in c.value and "11:05" in c.value for c in at.caption)


def test_two_stage_page_renders(monkeypatch) -> None:
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    mix = _vss_mix()
    st.cache_data.clear()
    monkeypatch.setattr(mix, "load", lambda path=None: _mix_data())
    _no_live(monkeypatch)
    at = AppTest.from_function(_two_stage_page_script, default_timeout=30).run()
    assert not at.exception
    # 아이콘 붙은 expander 를 Streamlit 1.67 전 AppTest 는 status 로 분류한다
    labels = [e.label for e in list(at.expander) + list(at.status)]
    assert not at.warning and "발전원 조합 15개 비교표" in labels


def test_two_stage_page_without_result_warns(monkeypatch) -> None:
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    mix = _vss_mix()
    st.cache_data.clear()
    monkeypatch.setattr(mix, "load", lambda path=None: None)
    _no_live(monkeypatch)
    at = AppTest.from_function(_two_stage_page_script, default_timeout=30).run()
    assert not at.exception
    assert at.warning and "vss_mix.json" in at.warning[0].value


def test_two_stage_scene_html_cannot_close_script_tag() -> None:
    sys.path.insert(0, str(DASHBOARD_DIR))
    import page_stochastic_test as page

    html = page.scene_html({"title": "</script><b>"})
    assert "</script><b>" not in html and r"<\/script>" in html


def test_two_stage_scene_html_needs_no_internet() -> None:
    # 발표장처럼 인터넷이 없어도 3D 가 떠야 한다: three.js 를 CDN 이 아니라 HTML 안에 넣는다
    sys.path.insert(0, str(DASHBOARD_DIR))
    import page_stochastic_test as page

    html = page.scene_html({})
    assert "<script src=" not in html
    assert "THREE.OrbitControls" in html and "REVISION" in html


# ── 한눈에 보기 (3D 전력망) ──────────────────────────────────────────────────


def _vpp_view():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import vpp_view
    return vpp_view


@pytest.mark.parametrize(("sc", "demand", "cap", "load"), [
    # 순수요 50,000 · ESS 방전 2,000 → 발전기 부하 48,000 · 예비율 10% → 가용 52,800
    # 태양광 8,000 · 풍력 2,000 (총수요 60,000)
    (logic.CrisisScenario("폭염", demand_mult=1.15), 59_000, 52_800, 57_000),
    (logic.CrisisScenario("탈락", capacity_delta_mw=-1400), 50_000, 51_400, 48_000),
    (logic.CrisisScenario("램프", solar_mult=0.5), 54_000, 52_800, 52_000),
])
def test_plan_crisis_uses_generator_load(sc, demand, cap, load) -> None:
    # dispatch_api 의 예비율 분모는 발전기 부하(순수요 - 차단 - ESS 순출력)다 (models.reserve_pct)
    got = _vpp_view().plan_crisis(50_000.0, 48_000.0, 10.0, 8_000.0, 2_000.0, sc)
    assert got["demand_mw"] == pytest.approx(demand) and got["cap_mw"] == pytest.approx(cap)
    assert got["reserve_pct"] == pytest.approx((cap - load) / load * 100)


def test_plan_crisis_without_load_has_no_reserve() -> None:
    got = _vpp_view().plan_crisis(0.0, 0.0, 10.0, 0.0, 0.0, logic.CrisisScenario("탈락"))
    assert got["reserve_pct"] is None


def _plan_milp() -> dict:
    data = _milp_response()
    for h in data["hours"]:
        h.update(supply_mw=55_000.0, reserve_pct=6.0, co2_t=31_000.0)
    data["units"].append({"timestamp": "2026-09-17T00:00:00+09:00", "unit_id": "ghost_9",
                          "on": True, "p_mw": 1.0})
    return logic.parse_milp(data)


def test_build_view_groups_units_and_levels(settings) -> None:
    specs = {"nuclear_1": ("nuclear", 30_000.0), "nuclear_2": ("nuclear", 5_000.0),
             "lng_1": ("lng", 25_000.0)}
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(columns=["ts", "solar_mw", "wind_mw"]),
                                  specs, settings, smp=128.0, now_hour=30)
    assert view["status"] == "ok" and view["plan_day"] == "09/17" and len(view["hours"]) == 24
    assert view["now_hour"] == 23
    nuc = next(g for g in view["groups"] if g["code"] == "nuclear")
    assert nuc["units_total"] == 2 and nuc["on"][5] == 1 and nuc["mw"][5] == 30_000.0
    assert nuc["capacity_mw"] == 35_000.0  # 배터리 막대 = 출력 / 설비용량
    assert view["renew_capacity_mw"] == {"solar": 12_000.0, "wind": 3_500.0}
    assert view["ess_power_mw"] == settings.ess.power_mw
    assert view["hours"][0]["level"] == "warn"  # 6% < 7%
    # 0시 ESS 충전 500 → 발전기 부하 50,500 → 공급 능력 = 부하 x 1.06
    assert view["hours"][0]["cap_mw"] == pytest.approx(50_500 * 1.06)
    assert view["renewables"] is False and view["hours"][0]["solar_mw"] is None
    crisis = view["hours"][0]["crisis"][0]
    assert {"demand_mw", "cap_mw", "reserve_pct", "level"} <= set(crisis)
    assert len(view["hours"][0]["crisis"]) == len(settings.crisis)
    assert view["merit"][0]["cost_krw_per_mwh"] == 0.0


def test_build_view_uses_overlapping_renewables(settings) -> None:
    ts = pd.date_range("2026-09-17", periods=24, freq="h")
    renew = pd.DataFrame({"ts": ts, "solar_mw": 8_000.0, "wind_mw": 2_000.0})
    view = _vpp_view().build_view(_plan_milp(), renew, {}, settings, smp=None, now_hour=0)
    assert view["renewables"] is True and view["hours"][12]["solar_mw"] == 8_000.0


def test_build_view_marks_hours_without_forecast(settings) -> None:
    # 예측이 계획일 앞 12시간만 덮으면 나머지 시각은 0 이 아니라 "예측 없음"(None)
    ts = pd.date_range("2026-09-17", periods=12, freq="h")
    renew = pd.DataFrame({"ts": ts, "solar_mw": 8_000.0, "wind_mw": 2_000.0})
    view = _vpp_view().build_view(_plan_milp(), renew, {}, settings, smp=None, now_hour=0)
    assert view["hours"][11]["solar_mw"] == 8_000.0
    assert view["hours"][12]["solar_mw"] is None and view["hours"][12]["wind_mw"] is None


def test_build_view_ignores_missing_smp_text(settings) -> None:
    # collector 는 결측을 문자열 "None" 으로 줄 수 있다 (collector/domain.py)
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp="None",
                                  now_hour=0)
    assert view["smp"] is None


def test_build_view_follows_short_horizon_and_hides_nan(settings) -> None:
    view = _vpp_view().build_view(logic.parse_milp(_milp_response(hours=6)), pd.DataFrame(),
                                  {}, settings, smp=None, now_hour=14)
    assert len(view["hours"]) == 6 and view["now_hour"] == 5
    assert view["hours"][0]["reserve_pct"] is None  # 응답에 없던 값은 null (JSON 에 NaN 금지)
    assert view["hours"][0]["level"] == "none"
    json.dumps(view, allow_nan=False)


def test_build_view_adds_required_panels(settings) -> None:
    # 과제 원문 10번·모듈 3: 실시간 수급(실측) · 최적화 결과 · ESS 충방전 + 피크 감소
    peak = logic.parse_milp(_milp_response())  # peak_shaving 계획 (fixture 는 피크 5% 감소)
    realtime = {"ts": pd.Timestamp("2026-11-27 10:05"), "demand_mw": 60_000.0,
                "supply_mw": 63_600.0, "reserve_pct": 6.0}
    vss = {"vss_pct": 3.5, "n_scenarios": 10}
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0,
                                  realtime=realtime, peak=peak, vss=vss)
    rt = view["realtime"]
    assert rt["time"] == "11/27 10:05" and rt["level"] == "warn" and rt["supply_mw"] == 63_600.0
    opt = view["optimization"]
    assert opt["saving_pct"] == pytest.approx(3.7) and opt["saving_ok"] is False  # 기준 10% 이상
    assert opt["latency_ok"] is True and opt["vss_pct"] == 3.5 and opt["vss_ok"] is True
    assert opt["constraints"] == [{"name": "수급 균형", "ok": True},
                                  {"name": "예비율", "ok": False}]
    ess = view["ess_plan"]
    assert ess["cut_pct"] == 5.0 and ess["ok"] is True and len(ess["ess_mw"]) == 24
    assert ess["soc_pct"] == [50.0] * 24
    assert view["targets"]["milp_saving_pct"] == 10.0
    json.dumps(view, allow_nan=False)


def test_build_view_required_panels_missing_are_none(settings) -> None:
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0)
    assert view["realtime"] is None and view["ess_plan"] is None
    assert view["optimization"]["vss_pct"] is None


def test_build_view_describes_crisis_effects(settings) -> None:
    # 3D 연출은 이름이 아니라 시나리오 값으로 고른다: 수요↑ = 폭염, 용량↓ = 탈락, 태양광↓ = 램프다운
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0)
    kinds = [c["kind"] for c in view["crisis_effects"]]
    assert kinds == ["heat", "outage", "ramp"]
    assert view["crisis_effects"][1]["capacity_delta_mw"] == -1400.0
    assert view["crisis_effects"][2]["solar_mult"] == 0.5
    no_plan = _vpp_view().build_view(None, pd.DataFrame(), {}, settings, smp=None, now_hour=0)
    assert [c["kind"] for c in no_plan["crisis_effects"]] == kinds


def test_build_view_default_trip_is_largest_running_group(settings) -> None:
    # 발전소 탈락의 기본 대상 = 그 시각 출력이 가장 큰 가동 중 발전원 (과제는 1,400MW 만 정한다)
    specs = {"nuclear_1": ("nuclear", 30_000.0), "lng_1": ("lng", 25_000.0)}
    data = _milp_response()
    for u in data["units"]:  # 5시에는 LNG 가 원자력보다 크게, 9시에는 둘 다 정지
        if u["timestamp"].startswith("2026-09-17T05") and u["unit_id"] == "lng_1":
            u["p_mw"] = 40_000.0
        if u["timestamp"].startswith("2026-09-17T09"):
            u["on"], u["p_mw"] = False, 0.0
    view = _vpp_view().build_view(logic.parse_milp(data), pd.DataFrame(), specs, settings,
                                  smp=None, now_hour=0)
    assert view["hours"][0]["trip_default"] == "nuclear"
    assert view["hours"][5]["trip_default"] == "lng"
    assert view["hours"][9]["trip_default"] is None


def test_supply_trend_thins_to_step() -> None:
    rows = [{"ts": f"2026-11-30 10:{m:02d}:00", "demand_mw": 60_000.0, "supply_mw": 66_000.0 + m}
            for m in range(0, 60, 5)]
    # collector /data 응답 모양
    trend = logic.supply_trend(logic.ApiResult(data={"rows": rows}), step_min=10)
    assert [p["time"] for p in trend] == ["10:00", "10:10", "10:20", "10:30", "10:40", "10:50"]
    assert trend[0]["reserve_pct"] == pytest.approx(10.0)
    assert logic.supply_trend(logic.ApiResult(data={"rows": []})) == []


def test_build_view_crisis_has_load_for_formula(settings) -> None:
    # 계산식 (공급 능력′ − 발전기 부하′) ÷ 발전기 부하′ 가 화면 % 와 같아야 한다 (0시: ESS 충전 500)
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0)
    h0 = view["hours"][0]
    assert h0["load_mw"] == pytest.approx(50_500.0)
    for c in h0["crisis"]:
        assert (c["cap_mw"] - c["load_mw"]) / c["load_mw"] * 100 == pytest.approx(c["reserve_pct"])


def test_build_view_fuel_mw_and_marginal(settings) -> None:
    specs = {"nuclear_1": ("nuclear", 30_000.0), "lng_1": ("lng", 25_000.0)}
    data = _milp_response()
    data["merit_order"] = [{"rank": 1, "fuel": "nuclear"}, {"rank": 2, "fuel": "lng"}]
    for u in data["units"]:  # 7시에는 LNG 정지 → 한계 발전원 = 원자력
        if u["timestamp"].startswith("2026-09-17T07") and u["unit_id"] == "lng_1":
            u["on"], u["p_mw"] = False, 0.0
    view = _vpp_view().build_view(logic.parse_milp(data), pd.DataFrame(), specs, settings,
                                  smp=None, now_hour=0, co2={"lng": 0.4})
    assert view["fuel_mw"]["lng"][5] == 20_000.0 and view["fuel_mw"]["lng"][7] == 0.0
    assert view["hours"][5]["marginal"] == "lng" and view["hours"][7]["marginal"] == "nuclear"
    assert [m["fuel"] for m in view["merit"]] == ["renew", "nuclear", "lng"]
    assert view["co2_factor"] == {"lng": 0.4}


def test_build_view_realtime_trend_and_vss_parts(settings) -> None:
    rt = {"ts": pd.Timestamp("2026-11-30 10:00"), "demand_mw": 60_000.0, "supply_mw": 66_000.0,
          "reserve_pct": 10.0}
    trend = [{"time": "09:50", "reserve_pct": 9.5}]
    vss = {"vss_pct": 3.5, "n_scenarios": 10, "eev_won": 100.0, "rp_won": 96.5}
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0,
                                  realtime=rt, trend=trend, vss=vss)
    assert view["realtime"]["trend"] == trend
    assert view["optimization"]["eev_won"] == 100.0 and view["optimization"]["rp_won"] == 96.5
    plain = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None,
                                   now_hour=0)
    assert plain["optimization"]["eev_won"] is None and plain["co2_factor"] == {}
    json.dumps(view, allow_nan=False)


def test_build_view_without_plan(settings) -> None:
    view = _vpp_view().build_view(None, pd.DataFrame(), {}, settings, smp=None, now_hour=3)
    assert view["status"] == "no_plan" and "hours" not in view


def _vpp_page():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import page_vpp_view
    return page_vpp_view


def test_vpp_scene_html_cannot_close_script_tag() -> None:
    html = _vpp_page().scene_html({"status": "no_plan", "demand_source": "</script><b>"})
    assert "</script><b>" not in html and r"<\/script>" in html


def test_vpp_scene_html_needs_no_internet() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "<script src=" not in html and "THREE.OrbitControls" in html
    assert "__DATA__" not in html


def test_vpp_scene_has_stage_and_popups() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "WebGLRenderer" in html and "vppHooks.push" in html
    for text in ("예측 없음", "해 없음"):
        assert text in html


@pytest.mark.parametrize(("milp", "status"), [(False, "no_plan"), (True, "ok")])
def test_vpp_view_page(monkeypatch, fresh_cache, milp, status) -> None:
    from streamlit.testing.v1 import AppTest

    def fake(method, url, json=None, params=None, timeout=None):
        if milp and url.endswith(":8002/health"):
            return _FakeResponse(200, {"status": "ok"})
        if milp and url.endswith("/dispatch/milp"):
            return _FakeResponse(200, _milp_response())
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", fake)
    monkeypatch.delenv("DISPATCH_URL", raising=False)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))
    script = """
import streamlit as st
import app
import page_vpp_view
page_vpp_view.render = lambda view: st.session_state.__setitem__("vpp_view_seen", view)
st.session_state["vpp_ctx"] = app.build_context()
app.page_vpp_view()
"""
    at = AppTest.from_string(script, default_timeout=60).run()
    assert not at.exception
    view = at.session_state["vpp_view_seen"]
    assert view["status"] == status
    assert view["realtime"] is None  # collector 가 없으면 실측 게이지는 "응답 없음"
    if milp:
        assert view["plan_day"] == "09/17" and view["renewables"] is False
        # 통합 관제 ESS 카드와 같은 peak_shaving 계획, VSS 는 실제 결과가 없으면 비운다 (목업 금지)
        assert view["ess_plan"]["cut_pct"] == 5.0
        assert view["optimization"]["vss_pct"] is None
        assert view["co2_factor"] and "fuel_mw" in view  # generators.yaml 배출계수, 연료별 출력


def test_vpp_scene_has_required_panels() -> None:
    # 과제 원문 10번(실시간 수급 게이지·Merit Order 스택·탄소·알람)
    # + 2장 4번(최적화 결과·위기) + 모듈 3(ESS 충방전·피크 감소)
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ("실시간 전력 수급", "Merit Order", "ESS 충·방전", "피크 감소", "최적화 결과",
                 "탄소 배출", "위기 시나리오"):
        assert text in html, text


def test_vpp_scene_has_crisis_effects() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    # 폭염 = 화면을 일렁이게 하는 WebGL 왜곡 셰이더 (SVG 필터는 매 프레임 캔버스를 읽어 느리다),
    # 램프다운 = 태양광 위 구름, 탈락 = 경보등
    for text in ("heatShader", "clouds", "alarmLight", "crisis_effects"):
        assert text in html, text
    assert "feDisplacementMap" not in html


def test_vpp_scene_outage_removes_mw_not_units() -> None:
    # 과제 기준은 "1,400MW 탈락" 이고 generators.yaml 원자력 1기는 5,210MW 라 "1기 탈락" 이라고 하면
    # 기수와 MW 가 어긋난다 → 가동 기수는 그대로 두고 MW 만 뺀다
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "1기 탈락" not in html and "s.on -= 1" not in html
    assert "MW 탈락" in html


def test_vpp_scene_outage_target_is_selectable() -> None:
    # 탈락 발전소는 고정이 아니라 기본값(trip_default) + 클릭으로 바꾼다. 기수는 그대로, MW 만 뺀다
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "trip_default" in html and "state.trip" in html
    assert "1기 탈락" not in html and "s.on -= 1" not in html
    assert 'name === "원자력" && s.on > 0' not in html
    assert "MW 탈락" in html


def test_vpp_scene_separates_dispatchable_and_renewable_zones() -> None:
    # 원자력·석탄·LNG·수력(MILP 가 켜고 끄는 급전 발전원)과
    # 태양광·풍력(날씨 따라 들어오는 재생에너지)을
    # 다른 구역(바닥판)에 둔다
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "ZONES" in html


def test_vpp_scene_has_no_supply_chips() -> None:
    # 3D 안의 공급 칩 목록(이름 + 출력)과 지시선은 없다 — 같은 값이 오른쪽 공급 구성에 있다
    # (2026-11-30 사용자 결정). 구역 번호·이름 카드도 없다
    html = _vpp_page().scene_html({"status": "no_plan"})
    for gone in ("function chip(", "const COL = [", "function placeLabels(", 'id="leads"',
                 "mkLabel(", 'className = "mark"', "zoneTags"):
        assert gone not in html, gone


def test_vpp_scene_supply_mix_has_total_and_fills_column() -> None:
    # 공급 구성에 VPP 관제센터 총 공급을 다른 발전원처럼 한 줄로, 카드는 오른쪽 열 아래까지 늘린다
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "VPP 관제센터 총 공급" in html and 'id="mix"' in html
    assert "#mix { flex: 1" in html


def test_vpp_scene_has_no_heavy_fog() -> None:
    # 카메라가 장면에서 300 이상 떨어져 있어 안개가 가까이서 시작하면 화면 전체가 뿌옇다
    import re

    html = _vpp_page().scene_html({"status": "no_plan"})
    near = re.search(r"new THREE\.Fog\(scene\.background, (\d+)", html)
    assert near and int(near.group(1)) >= 600


def test_vpp_scene_tiles_are_spread_out() -> None:
    # 타일(폭 27, 깊이 25) 사이가 너무 붙지 않게: 가장 가까운 두 타일 중심 거리 >= 38
    import itertools
    import re

    html = _vpp_page().scene_html({"status": "no_plan"})
    block = re.search(r"const POS = \{(.*?)\};", html, re.S).group(1)
    pos = [(float(x), float(z)) for x, z in re.findall(r"\[(-?\d+), (-?\d+)\]", block)]
    assert len(pos) == 8
    gap = min(((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** .5
              for a, b in itertools.combinations(pos, 2))
    assert gap >= 38


def test_vpp_scene_has_focus_frame() -> None:
    # 카드 확대(드릴다운) 공통 틀: 패널·어두운 층·열고 닫기·숫자 트윈·움직임 줄이기·ESC
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ('id="focus"', 'id="dim"', "function openFocus(", "function closeFocus(",
                 "function tween(", "prefers-reduced-motion", '"Escape"', "const FOCUS = {"):
        assert text in html, text


def test_vpp_scene_focus_realtime_ess_opt() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ("FOCUS.realtime = ", "FOCUS.ess = ", "FOCUS.opt = ",
                 "절감률 = (규칙 − MILP) ÷ 규칙", "VSS = (EEV − RP) ÷ EEV",
                 "피크 감소 운전 계획 기준"):
        assert text in html, text


def test_vpp_scene_focus_merit_carbon_crisis() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ("FOCUS.merit = ", "FOCUS.carbon = ", "지금 가격을 정하는 발전원",
                 "계획 기준 · 위기 미반영"):
        assert text in html, text


def test_vpp_scene_focus_timers_are_guarded() -> None:
    # 열고 닫는 전환(430·450ms) 중에 ESC·다른 클릭이 와도
    # 늦게 도는 타이머가 3D 캔버스를 떼어 내지 않게
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "focus.gen" in html and "clearTimeout(focus.tOpen)" in html
    assert "clearTimeout(focus.tClose)" in html


def test_vpp_scene_formulas_reproduce_shown_percent() -> None:
    # 식에 보이는 숫자로 직접 계산하면 화면 % 가 나와야 한다 → 반올림이 큰 GW·억원 대신 MW·0.01억원
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "const mw0 =" in html and "const eok2 =" in html
    assert "발전기 부하 = 수요 − ESS 방전(+충전) − 부하차단" in html


def test_vpp_scene_crisis_opens_no_window_but_shows_formula() -> None:
    # 위기를 눌러도 확대 창은 열지 않는다. 대신 3D 왼쪽 아래 카드에 예비율과 실제 값을 넣은 식
    # (2026-11-30 사용자 결정)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert 'openFocus("crisis"' not in html and "FOCUS.crisis" not in html
    assert "window.vppScene" not in html and '"lift"' not in html
    assert "예비율 = (공급 능력′ − 발전기 부하′) ÷ 발전기 부하′" in html
    assert "function renderBanner(" in html


def test_vpp_scene_realtime_is_a_gauge_not_a_battery() -> None:
    # 배터리 모양은 ESS 전용. 실시간 수급(전력망 전체)은 반원 계기판 — 카드와 확대 화면 모두
    # (2026-11-30 사용자 선택)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "function gaugeSvg(" in html
    assert 'gaugeSvg("rtCardGauge"' in html and 'gaugeSvg("rtGauge"' in html
    assert "capacityColumnSvg" not in html and 'batterySvg("rtBat"' not in html


def test_vpp_scene_hour_change_is_smooth() -> None:
    # 시간이 한 칸 넘어갈 때: 숫자는 이전 값에서 흘러가듯(animateNums),
    # 시각 선·점은 미끄러지듯(slideMarks), 재생 중 슬라이더 손잡이는 끊김 없이
    # (step="any" + requestAnimationFrame). 값은 계획의 시각 값 그대로
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ("function animateNums(", "function slideMarks(", "data-slide=", 'step="any"',
                 "function playStep("):
        assert text in html, text
    assert "setInterval(" not in html  # 1.2초마다 툭 건너뛰던 재생
    # 진행률은 rAF 시각이 아니라 performance.now 로, 0~1 로 묶는다
    # (rAF 기준이 다르면 숫자가 튄다)
    assert "(now - t0)" not in html


def test_vpp_scene_optimization_split_milp_two_stage() -> None:
    # 최적화 결과는 MILP 반 · Two-Stage 반.
    # API 응답·제약 조건 충족은 보이지 않는다 (2026-11-30 사용자 결정)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert 'class="opt-half ${cls}"' in html
    assert 'cls: "milp", name: "MILP"' in html and 'cls: "ts", name: "Two-Stage"' in html
    for gone in ("API 응답", "제약 조건"):
        assert gone not in html, gone


def test_vpp_scene_optimization_card_meter_and_cost_bars() -> None:
    # 최적화 결과 반쪽마다: 목표선이 있는 달성 막대 + 비교 비용 두 줄 막대 + 차액 (2026-11-30)
    html = _vpp_page().scene_html({"status": "no_plan"})
    for part in ("opt-meter", "opt-goal", "opt-cost", "opt-diff", "optHalf("):
        assert part in html, part
    assert "#opt .opt-split" in html and "height: 100%" in html


def test_vpp_scene_timeline_shows_demand_and_alarm_hours() -> None:
    # 시간 바 = 3D 하단 전체 폭 타임라인: 24시간 수요 곡선,
    # 예비율 Warning·Critical 시간대 띠, 밤 음영,
    # 세로 막대 손잡이 (2026-11-30 사용자 선택)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert 'id="tline"' in html and "function renderTimeline(" in html
    assert "#hour::-webkit-slider-thumb" in html


def test_vpp_scene_realtime_card_fills_height() -> None:
    # 실시간 전력 수급 카드는 세로 배치: 예비율 계기판 → 수요·공급 막대 → 예비력, 카드 높이에 고르게
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "flex-direction: column; justify-content: space-evenly" in html
    assert 'class="rt-gauge"' in html


def test_vpp_scene_has_no_spreading_glow() -> None:
    # 빛이 번지는 효과는 모두 뺀다 (2026-11-30 사용자):
    # 바닥 발광판·후광·해무리·경보 번짐, CSS 청록 번짐
    html = _vpp_page().scene_html({"status": "no_plan"})
    for gone in ("glowTex", "halo", "heatFloor", "alarmGlow", "해무리", "0 0 12px rgba(25,230,193",
                 "0 0 24px rgba(25,230,193", "inset 0 0 8px rgba(25,230,193"):
        assert gone not in html, gone


def test_vpp_scene_timeline_has_no_day_night_shading() -> None:
    # 시간 그래프의 낮·밤 음영과 범례 "밤" 은 뺀다 (2026-11-30 사용자)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "밤</span>" not in html and "if (i < 7 || i > 18) s +=" not in html


def test_vpp_scene_supply_mix_expands_with_solid_bars() -> None:
    # 공급 구성도 눌러서 크게 (발전원별 연료비·출력·설비·이용률·가동·상태 + 비중),
    # 막대는 끊긴 점선 대신 꽉 찬 막대
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert 'data-focus="mix"' in html and "FOCUS.mix = " in html
    assert "#mix .bar .fill { background: var(--c)" in html


def test_vpp_scene_ramp_keeps_clouds_and_stills_wind() -> None:
    # 재생에너지 램프다운: 구름은 태양광 위에 머물고(흘러가 사라지지 않게),
    # 풍차는 멈춘다 (바람 없음)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "% 48) - 24" not in html
    assert "(1 - fx.ramp)" in html


def test_vpp_scene_uses_alarm_colors() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    # Two-Stage 탭과 같은 차콜 + 청록 관제 화면 (2026-11-27 사용자 결정, 주황 시안 대체)
    assert "#19e6c1" in html and "#f5b942" in html and "#ff5d5d" in html
    assert "#ff6a1a" not in html


# ── collector 실측 ───────────────────────────────────────────────────────────


def _trading_rows(days: list[str], skip: tuple[str, str] | None = None) -> list[dict]:
    """trading_by_fuel 응답 행. skip=(날짜, 발전원) 이면 그날 그 발전원은 결측."""
    rows = []
    for day in days:
        for h in range(24):
            ts = f"{day} {h:02d}:00:00"
            for fuel, mw in (("nuclear", 20000.0), ("bituminous_coal", 25000.0),
                             ("lng", 12000.0), ("solar", 1000.0), ("pumped", 300.0)):
                val = "None" if skip == (day, fuel) else mw
                rows.append({"ts": ts, "fuel": fuel, "capacity_mw": 1.0, "trade_mwh": val})
    return rows


def test_latest_demand_takes_last_and_hour_ago() -> None:
    rows = [{"ts": f"2026-10-17 {8 + (m // 60):02d}:{m % 60:02d}:00", "demand_mw": 50000.0 + m}
            for m in range(0, 65, 5)]
    res = logic.ApiResult(data={"rows": rows})
    d = logic.latest_demand(res)
    assert d["ts"] == pd.Timestamp("2026-10-17 09:00") and d["mw"] == 50060.0
    assert d["prev_mw"] == 50000.0


def test_latest_demand_missing() -> None:
    assert logic.latest_demand(logic.ApiResult(error="down")) is None
    res = logic.ApiResult(data={"rows": [{"ts": "2026-10-17 09:00:00", "demand_mw": "None"}]})
    assert logic.latest_demand(res) is None


def test_latest_supply_reserve_and_hour_ago() -> None:
    rows = [{"ts": f"2026-10-17 {8 + (m // 60):02d}:{m % 60:02d}:00",
             "demand_mw": 50000.0, "supply_mw": 55000.0 + m * 10} for m in range(0, 65, 5)]
    rows.append({"ts": "2026-10-17 09:05:00", "demand_mw": "None", "supply_mw": 99999.0})
    d = logic.latest_supply(logic.ApiResult(data={"rows": rows}))
    assert d["ts"] == pd.Timestamp("2026-10-17 09:00")  # 수요가 빈 마지막 행은 건너뛴다
    assert d["supply_mw"] == 55600.0 and d["demand_mw"] == 50000.0
    assert d["reserve_pct"] == pytest.approx(11.2)  # (55600 - 50000) / 50000 x 100
    assert d["prev_supply_mw"] == 55000.0
    assert d["prev_reserve_pct"] == pytest.approx(10.0)


def test_latest_supply_missing() -> None:
    assert logic.latest_supply(logic.ApiResult(error="down")) is None
    # supply_mw 를 주지 않는 collector (컬럼 추가 전) 이면 목업으로 돌아가게 None
    res = logic.ApiResult(data={"rows": [{"ts": "2026-10-17 09:00:00", "demand_mw": 50000.0}]})
    assert logic.latest_supply(res) is None
    res = logic.ApiResult(data={"rows": [
        {"ts": "2026-10-17 09:00:00", "demand_mw": 50000.0, "supply_mw": "None"}]})
    assert logic.latest_supply(res) is None
    single = logic.latest_supply(logic.ApiResult(data={"rows": [
        {"ts": "2026-10-17 09:00:00", "demand_mw": 50000.0, "supply_mw": 60000.0}]}))
    assert single["prev_supply_mw"] is None and single["prev_reserve_pct"] is None


def test_latest_full_day_skips_incomplete_day() -> None:
    res = logic.ApiResult(data={"rows": _trading_rows(
        ["2026-09-17", "2026-09-18"], skip=("2026-09-18", "nuclear"))})
    trading = logic.rows_frame(res, ("trade_mwh",))
    assert logic.latest_full_day(trading) == date(2026, 9, 17)


def test_latest_full_day_none_when_fuel_absent() -> None:
    rows = [r for r in _trading_rows(["2026-09-17"]) if r["fuel"] != "lng"]
    trading = logic.rows_frame(logic.ApiResult(data={"rows": rows}), ("trade_mwh",))
    assert logic.latest_full_day(trading) is None


def test_merit_fuel_order_by_latest_cost() -> None:
    cost = pd.DataFrame({
        "month": ["2026-07", "2026-08", "2026-08", "2026-08"],
        "fuel": ["lng", "lng", "bituminous_coal", "nuclear"],
        "cost_won_per_kwh": [1.0, 155.0, 90.0, 6.5],
    })
    fuels = ["pumped", "lng", "solar", "nuclear", "bituminous_coal", "unknown"]
    assert logic.merit_fuel_order(fuels, cost) == [
        "solar", "nuclear", "bituminous_coal", "lng", "unknown", "pumped",
    ]


def test_real_mix_same_day_demand() -> None:
    trading = logic.rows_frame(logic.ApiResult(data={"rows": _trading_rows(
        ["2026-09-16", "2026-09-17"])}), ("trade_mwh",))
    demand = pd.DataFrame({
        "ts": ["2026-09-17 00:00:00", "2026-09-17 00:05:00", "2026-09-17 01:00:00"],
        "demand_mw": [60000.0, 62000.0, 59000.0],
    })
    mix = logic.real_mix(trading, demand, date(2026, 9, 17))
    assert set(mix.hour) == set(range(24))
    assert mix.groupby("hour").mw.sum().iloc[0] == pytest.approx(58300.0)
    assert mix.loc[mix.hour == 0, "demand_mw"].iloc[0] == pytest.approx(61000.0)
    assert mix.loc[mix.hour == 5, "demand_mw"].isna().all()


def _mix() -> pd.DataFrame:
    """real_mix 모양의 이틀 시간 분량 (hour 0·1)."""
    return pd.DataFrame({
        "hour": [0, 0, 0, 1, 1, 1],
        "fuel": ["bituminous_coal", "lng", "solar", "bituminous_coal", "lng", "solar"],
        "mw": [1000.0, 500.0, 0.0, 800.0, 400.0, 200.0],
        "capacity_mw": [2000.0, 1000.0, 400.0, 2000.0, 1000.0, 400.0],
    })


def test_load_fuel_co2_reads_generators_yaml() -> None:
    co2 = logic.load_fuel_co2()
    assert co2["bituminous_coal"] > co2["lng"] > co2["nuclear"]
    assert "solar" not in co2


def test_load_fuel_co2_missing_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(logic, "_config_candidates", lambda *a, **k: [tmp_path / "x.yaml"])
    assert logic.load_fuel_co2() == {}


def test_real_carbon_by_hour_zero_for_unknown_fuel() -> None:
    carbon = logic.real_carbon_by_hour(_mix(), {"bituminous_coal": 0.9, "lng": 0.5})
    assert carbon[0] == pytest.approx(1000 * 0.9 + 500 * 0.5)
    assert carbon[1] == pytest.approx(800 * 0.9 + 400 * 0.5)


def test_real_carbon_by_fuel_follows_order() -> None:
    table = logic.real_carbon_by_fuel(
        _mix(), {"bituminous_coal": 0.9}, {"bituminous_coal": "유연탄"},
        ["solar", "bituminous_coal", "lng", "oil"],
    )
    assert list(table["발전원"]) == ["solar", "유연탄", "lng"]
    assert table.loc[1, "발전량(MWh)"] == 1800 and table.loc[1, "배출량(tCO2)"] == 1620
    assert table.loc[2, "배출량(tCO2)"] == 0


def test_real_utilization_top_and_rest() -> None:
    u = logic.real_utilization(_mix(), 1, top=2)
    assert list(u.fuel) == ["bituminous_coal", "lng", "기타"]
    assert u.loc[0, "util_pct"] == pytest.approx(40.0)
    assert u.loc[2, "mw"] == 200.0 and u.loc[2, "util_pct"] == pytest.approx(50.0)


def test_parse_stochastic_latest() -> None:
    latest = {
        "state": "running", "computed_at": "2026-10-23T15:31:00+09:00",
        "n_scenarios": 10, "reserve_ratio": 0.1, "shed_penalty_won_per_mwh": 1e7,
        "time_limit_s": 60.0, "mip_gap": 0.001, "result": logic.sample_stochastic(),
        "error": None,
    }
    data = logic.parse_stochastic_latest(latest)
    assert data["vss_pct"] == pytest.approx(3.51, abs=0.01)
    assert data["n_scenarios"] == 10 and data["reserve_ratio"] == 0.1 and data["state"] == "running"
    assert data["computed_at"].hour == 15
    assert logic.parse_stochastic_latest({**latest, "result": None}) is None
    # 제한 없음(null)과 예측 출처
    result = {**logic.sample_stochastic(), "start": "2026-09-27T01:00:00+09:00",
              "base_source": "forecast_api"}
    data = logic.parse_stochastic_latest({**latest, "time_limit_s": None, "result": result})
    assert data["time_limit_s"] is None and data["base_source"] == "forecast_api"
    assert data["start"].hour == 1
    # 고정 예비력 (MW). 필드가 없는 이전 응답은 0 으로 본다
    assert data["reserve_mw"] == 0.0
    data = logic.parse_stochastic_latest({**latest, "reserve_mw": 700.0})
    assert data["reserve_mw"] == 700.0


def test_reserve_text() -> None:
    assert logic.reserve_text(0.0, 700.0) == "예비력 700MW"
    assert logic.reserve_text(0.1, 0.0) == "예비율 10%"
    assert logic.reserve_text(0.1, 1000.0) == "예비율 10% + 예비력 1,000MW"
    assert logic.reserve_text(0.0, 0.0) == "예비력 없음"


# ── config/dashboard.yaml ({value, unit, source}) ───────────────────────────


def test_cfg_value_checks_unit() -> None:
    node = {"value": 5.0, "unit": "%", "source": "x"}
    assert logic.cfg_value(node, "%") == 5.0
    with pytest.raises(ValueError):
        logic.cfg_value(node, "ratio")
    with pytest.raises(ValueError):
        logic.cfg_value(5.0, "%")  # 맨 숫자는 받지 않는다


def test_load_settings_rejects_wrong_unit(tmp_path) -> None:
    import yaml

    raw = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    raw["ess"]["power_mw"]["unit"] = "kW"
    bad = tmp_path / "dashboard.yaml"
    bad.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ValueError):
        logic.load_settings(bad)


def _real_day_frames() -> tuple[pd.DataFrame, pd.DataFrame]:
    """하루치 실측 모양: power_demand(5분 → 여기서는 시간당 2행)와 real_mix 긴 표."""
    hours = range(24)
    power = pd.DataFrame({
        "ts": [f"2026-10-09 {h:02d}:{m:02d}:00" for h in hours for m in (0, 30)],
        "demand_mw": [50000.0 + 100 * h for h in hours for _ in (0, 30)],
        "supply_mw": [60000.0] * 48,
    })
    mix = pd.DataFrame([
        {"hour": h, "fuel": f, "mw": mw, "capacity_mw": 20000.0, "demand_mw": 50000.0 + 100 * h}
        for h in hours for f, mw in (("nuclear", 20000.0), ("lng", 10000.0), ("solar", 2000.0))
    ])
    return power, mix


def test_real_balance_matches_mock_columns(settings) -> None:
    power, mix = _real_day_frames()
    bal = logic.real_balance(power, mix)
    assert list(bal.hour) == list(range(24))
    row = bal.iloc[0]
    assert row.demand_mw == 50000 and row.available_capacity_mw == 60000 and row.solar_mw == 2000
    assert row.reserve_pct == pytest.approx(20.0)
    # 목업과 같은 코드로 시나리오를 적용한다: 수요 +15% → (60000 − 57500) / 57500
    heat = next(sc for sc in settings.crisis if sc.demand_mult > 1)
    demand, capacity = logic.apply_scenario(row, heat)
    assert (capacity - demand) / demand * 100 == pytest.approx(4.35, abs=0.01)
    assert len(logic.crisis_table(bal, settings)) == len(settings.crisis)


def test_real_balance_needs_full_day_and_supply() -> None:
    power, mix = _real_day_frames()
    assert logic.real_balance(power.iloc[:40], mix) is None          # 24시간이 안 된다
    assert logic.real_balance(power.drop(columns="supply_mw"), mix) is None
    assert logic.real_balance(pd.DataFrame(), mix) is None


def test_real_period_carbon_and_daily() -> None:
    from datetime import date

    trading = pd.DataFrame({
        "ts": ["2026-10-08 00:00:00", "2026-10-09 00:00:00", "2026-10-09 01:00:00",
               "2026-10-09 01:00:00", "2026-10-10 00:00:00"],
        "fuel": ["lng", "lng", "lng", "solar", "lng"],
        "trade_mwh": [100.0, 200.0, 300.0, 50.0, 400.0],
    })
    period = logic.real_period(trading, date(2026, 10, 9), date(2026, 10, 9))
    assert len(period) == 3 and set(period.date) == {date(2026, 10, 9)}
    hourly = logic.real_period_carbon(period, {"lng": 0.5})
    assert list(hourly) == [100.0, 150.0]                              # 태양광은 0
    daily = logic.real_daily_carbon(period, {"lng": 0.5})
    assert daily.loc[0, "발전량(MWh)"] == 550 and daily.loc[0, "배출(tCO2)"] == 250
    assert logic.real_period(pd.DataFrame(), date(2026, 10, 9), date(2026, 10, 9)).empty


def test_real_hourly_table() -> None:
    power, mix = _real_day_frames()
    bal = logic.real_balance(power, mix)
    table = logic.real_hourly_table(mix, bal, {"lng": 0.5}, {"lng": "가스"}, ["nuclear", "lng"])
    assert len(table) == 24
    assert list(table.columns) == ["시각", "수요(MW)", "nuclear(MW)", "가스(MW)", "공급능력(MW)",
                                   "예비율(%)", "배출(tCO2)"]
    assert table.loc[0, "배출(tCO2)"] == 5000 and table.loc[0, "예비율(%)"] == 20.0
    assert "공급능력(MW)" not in logic.real_hourly_table(mix, None, {}, {}, ["lng"])


def test_page_defaults_keep_types(settings) -> None:
    scn = settings.page_defaults["scenarios"]
    assert isinstance(scn["demand_steps"], int) and isinstance(scn["demand_step_pct"], float)
    sto = settings.page_defaults["stochastic_test"]
    # null(제한 없음)은 None 으로 그대로 둔다
    assert sto["time_limit_s"] is None and sto["compute_ws"] is False


def test_crisis_ok_column_follows_target(settings) -> None:
    col = logic.crisis_ok_column(settings)
    assert col == f"{settings.targets['crisis_reserve_pct']:g}% 유지"


def _analysis_page_script() -> None:
    """AppTest 가 실행할 스크립트: 분석 상세 페이지만 단독으로 띄운다."""
    import app
    import streamlit as st

    st.session_state["vpp_ctx"] = app.build_context()
    app.page_analysis()


def test_carbon_reduction_panel_uses_real_api_contract(monkeypatch, fresh_cache):
    """감축 패널은 dispatch_api 의 실제 carbon_reduction 응답으로 그려진다."""
    from streamlit.testing.v1 import AppTest

    import service
    from shared.schemas import MilpRequest

    # 외부 네트워크 없이 실제 서비스 응답을 화면에 연결한다.
    data = service.run_milp(MilpRequest(
        horizon_h=24, net_demand_mw=[65_000.0] * 24, include_units=False,
    )).model_dump(mode="json")
    assert data["carbon_reduction"]["valid"]

    def fake(method, url, json=None, params=None, timeout=None):
        if url.endswith(":8002/health"):
            return _FakeResponse(200, {"status": "ok"})
        if url.endswith("/dispatch/milp"):
            return _FakeResponse(200, data)
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", fake)
    monkeypatch.delenv("DISPATCH_URL", raising=False)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = AppTest.from_function(_analysis_page_script, default_timeout=120).run()
    assert not at.exception
    page = "".join(m.value for m in at.markdown)
    assert "탄소 감축 (목표 5%)" in page
    assert "배출 상한" in "".join(c.value for c in at.caption)
    assert any("탄소 감축" in m.label for m in at.metric)


def test_carbon_pareto_is_requested_not_automatic(monkeypatch, fresh_cache):
    """Pareto 는 버튼을 눌렀을 때만 호출하고, 같은 계수 기준으로 요청한다."""
    from streamlit.testing.v1 import AppTest

    import service
    from shared.schemas import ParetoRequest

    pareto_data = service.run_pareto(ParetoRequest(
        horizon_h=1, net_demand_mw=[65_000.0], use_ess=False, points=2,
        reduction_targets_pct=[5], total_time_limit_s=10,
    )).model_dump(mode="json")
    calls: list[dict] = []

    def fake(method, url, json=None, params=None, timeout=None):
        if url.endswith(":8002/health"):
            return _FakeResponse(200, {"status": "ok"})
        if url.endswith("/dispatch/milp"):
            return _FakeResponse(200, _milp_response())
        if url.endswith("/dispatch/pareto"):
            calls.append(json)
            return _FakeResponse(200, pareto_data)
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", fake)
    monkeypatch.delenv("DISPATCH_URL", raising=False)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = AppTest.from_function(_analysis_page_script, default_timeout=120).run()
    assert not at.exception and not calls      # 화면을 그리는 것만으로는 부르지 않는다

    tables_before = len(at.dataframe)
    next(b for b in at.button if "Pareto" in b.label).click().run()
    assert not at.exception and not at.error
    assert calls[0]["carbon_accounting"] == "configured"
    assert calls[0]["reduction_targets_pct"] == [5.0, 10.0]
    assert len(at.dataframe) > tables_before


def test_carbon_pareto_failure_shows_error_not_mock(monkeypatch, fresh_cache):
    """Pareto 호출이 실패하면 목업으로 대체하지 않고 오류를 보여 준다."""
    from streamlit.testing.v1 import AppTest

    def fake(method, url, json=None, params=None, timeout=None):
        if url.endswith(":8002/health"):
            return _FakeResponse(200, {"status": "ok"})
        if url.endswith("/dispatch/milp"):
            return _FakeResponse(200, _milp_response())
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", fake)
    monkeypatch.delenv("DISPATCH_URL", raising=False)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))

    at = AppTest.from_function(_analysis_page_script, default_timeout=120).run()
    next(b for b in at.button if "Pareto" in b.label).click().run()
    assert not at.exception
    assert at.error
    assert "vpp_pareto" not in at.session_state


def test_parse_milp_rejects_timeout_without_incumbent():
    data = _milp_response(status="time_limit")
    data["carbon"]["valid"] = False
    assert logic.parse_milp(data) is None


# ── 분석 페이지 (탄소·ESS 기간 분석) ─────────────────────────────────────────


def _analysis_view():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import analysis_view
    return analysis_view


def _an_page():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import page_analysis_view
    return page_analysis_view


def test_nav_is_control_analysis_two_stage() -> None:
    # 메뉴 = 통합 관제(3D) · 분석(기간 분석·예측·데이터) · Two-Stage. 예전 탭들은 메뉴에 없다
    src = (DASHBOARD_DIR / "app.py").read_text(encoding="utf-8")
    nav = src[src.index("st.navigation(["):src.index("])", src.index("st.navigation(["))]
    assert re.findall(r'title="([^"]+)"', nav) == ["통합 관제", "분석", "Two-Stage 테스트"]
    assert re.search(r'st\.Page\(page_analysis_view, title="분석"', nav)
    assert not re.search(r"\bpage_analysis\b|\bpage_data\b|\bpage_overview\b", nav)


def test_analysis_page_without_services(monkeypatch, fresh_cache) -> None:
    from streamlit.testing.v1 import AppTest

    def down(*a, **k):
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", down)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))
    script = """
import streamlit as st
import app
import page_analysis_view
page_analysis_view.render = lambda period: st.session_state.__setitem__("fd_seen", period)
st.session_state["vpp_ctx"] = app.build_context()
app.page_analysis_view()
"""
    at = AppTest.from_string(script, default_timeout=60).run()
    assert not at.exception
    period = at.session_state["fd_seen"]
    # 목업 없이 이유를 말한다
    assert period["status"] == "none" and period["reason"] == "collector 응답 없음"
    assert at.date_input(key="analysis_period")  # 분석 기간은 페이지 안에서 고른다


# ── 분석 페이지: 탄소·ESS 기간 분석 (과제 모듈 3 "대시보드에서 분석 기간 선택") ──────


def _period_rows(hours: int, skip: int | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    """5분 수요 (시간 h 는 1000+h MW) 와 시간별 거래량 (태양광 10·풍력 5·신재생 1·원자력 50)."""
    start = pd.Timestamp("2026-10-30 00:00")
    demand = pd.DataFrame([
        {"ts": start + pd.Timedelta(minutes=5 * i), "demand_mw": 1000.0 + i // 12}
        for i in range(hours * 12) if skip is None or i // 12 != skip])
    trading = pd.DataFrame([{"ts": start + pd.Timedelta(hours=h), "fuel": f, "trade_mwh": mw}
                            for h in range(hours)
                            for f, mw in (("solar", 10.0), ("wind", 5.0), ("renewable", 1.0),
                                          ("nuclear", 50.0))])
    return demand, trading


def test_period_net_demand_subtracts_must_take_hourly() -> None:
    # MilpRequest 계약: 순수요 = 수요 - (태양광 + 풍력 + 신재생). 수요는 5분 값의 시간 평균
    demand, trading = _period_rows(48)
    net, ts = logic.period_net_demand(demand, trading, date(2026, 10, 30), 2)
    assert len(net) == 48 and net[0] == 1000.0 - 16 and net[47] == 1047.0 - 16
    assert ts[0] == pd.Timestamp("2026-10-30 00:00") and ts[-1] == pd.Timestamp("2026-10-31 23:00")


def test_period_net_demand_missing_hour_is_none() -> None:
    demand, trading = _period_rows(24, skip=5)
    assert logic.period_net_demand(demand, trading, date(2026, 10, 30), 1) is None
    assert logic.period_net_demand(pd.DataFrame(), trading, date(2026, 10, 30), 1) is None


def test_clamp_period_to_milp_horizon() -> None:
    # MILP 는 한 번에 168시간까지 → 분석 기간은 최대 7일 (끝 날짜 기준으로 자른다)
    assert logic.ANALYSIS_MAX_DAYS == 7
    s, e = logic.clamp_period(date(2026, 10, 1), date(2026, 10, 31), logic.ANALYSIS_MAX_DAYS)
    assert (s, e) == (date(2026, 10, 25), date(2026, 10, 31))


def _plan(carbon: list[float], ess: list[float] | None = None, cut: float = 6.0,
          cost: float = 100e8, by_fuel: dict | None = None) -> dict:
    """logic.parse_milp 결과 중 기간 분석이 쓰는 키만."""
    return {"carbon_hourly_ton": carbon, "carbon_ton": sum(carbon), "milp_cost_won": cost,
            "carbon_by_fuel_ton": by_fuel or {},
            "ess_mw": ess or [0.0] * len(carbon),
            "ess": {"peak_before_mw": 100.0, "peak_after_mw": 100.0 - cut,
                    "peak_reduction_pct": cut, "soc_pct": [50.0] * len(carbon)} if ess else None}


def test_build_period_compares_ess_on_off(settings) -> None:
    ts = [pd.Timestamp("2026-10-30 00:00") + pd.Timedelta(hours=h) for h in range(3)]
    p = _analysis_view().build_period(settings, "10/30 하루", ts,
                                      _plan([10.0, 20.0, 30.0], [5.0, -5.0, 0.0]),
                                      _plan([12.0, 20.0, 30.0]))
    assert p["status"] == "ok" and p["label"] == "10/30 하루"
    assert p["ts"][0] == "2026-10-30T00:00:00"
    assert p["co2_with"] == [10.0, 20.0, 30.0] and p["co2_without"] == [12.0, 20.0, 30.0]
    assert p["total_with"] == 60.0 and p["total_without"] == 62.0
    assert p["diff_pct"] == pytest.approx(-2 / 62 * 100)
    assert p["ess_mw"] == [5.0, -5.0, 0.0] and p["soc_pct"] == [50.0, 50.0, 50.0]
    assert p["cut_pct"] == 6.0 and p["ok"] is True  # 목표 5% 이상
    assert p["before_mw"] == 100.0 and p["after_mw"] == 94.0


def test_build_period_without_plans_says_why(settings) -> None:
    p = _analysis_view().build_period(settings, "10/30 하루", [], None, None,
                                      reason="collector 응답 없음")
    assert p == {"status": "none", "label": "10/30 하루", "reason": "collector 응답 없음"}


def test_analysis_html_is_period_only_and_safe() -> None:
    # 분석 페이지 = 과제 필수인 탄소·ESS 기간 분석만 (예측 성적표·히트맵·상세표는 뺐다, 2026-11-30)
    html = _an_page().page_html({"status": "none", "label": "-", "reason": "</script><b>"})
    assert "</script><b>" not in html and "__DATA__" not in html
    assert "<script src=" not in html  # 인터넷 없이 뜬다
    for text in ("탄소·ESS 기간 분석", "ESS 있음", "ESS 없음", "피크 감소", "MILP 재계획"):
        assert text in html, text
    for gone in ("예측 성적표", "168시간 예측", "히트맵", "시간대 상세표"):
        assert gone not in html, gone


def test_two_stage_scene_has_no_fog() -> None:
    # Two-Stage 3D 에 안개를 두지 않는다 — 멀리 있는 단지가 뿌옇게 가린다 (2026-11-30 사용자 요청)
    html = (DASHBOARD_DIR / "scene3d.html").read_text(encoding="utf-8")
    assert "THREE.Fog" not in html and "scene.fog" not in html


def test_two_stage_summary_ranks_by_vss_among_normal_combos() -> None:
    """3D 화면 결과 요약: 공급 정상 조합 중 VSS 가 가장 높은·낮은 조합.

    기준(전체 켬)도 후보이고, 기준 대비 순위가 아니다.
    """
    html = (DASHBOARD_DIR / "scene3d.html").read_text(encoding="utf-8")
    assert "VSS 가장 높은 조합" in html and "VSS 가장 낮은 조합" in html
    assert "가장 많이 오른 조합" not in html and "가장 적게 내린 조합" not in html
    assert 'c.key !== VM.baseline && c.delta' not in html  # 기준을 후보에서 빼지 않는다


def test_two_stage_slider_label_has_fixed_width() -> None:
    """슬라이더 옆 값("+0.31배 · 21.6%" / "예측")의 폭이 바뀌면 가운데 정렬된 조작부가 다시
    가운데로 맞춰지며 드래그 중 슬라이더가 옆으로 밀린다 → 값 칸은 고정 폭이어야 한다."""
    import re

    html = (DASHBOARD_DIR / "scene3d.html").read_text(encoding="utf-8")
    rule = re.search(r"\.rng b \{([^}]*)\}", html).group(1)
    assert re.search(r"(?<![-\w])width:\s*\d+px", rule), rule
    assert "tabular-nums" in rule


def test_build_period_cost_carbon_tradeoff_and_fuel_share(settings) -> None:
    # 1) ESS 있음·없음의 비용·탄소·피크 비교  2) 발전원별 탄소 기여 (큰 순, 비중 %)
    ts = [pd.Timestamp("2026-11-01 00:00")]
    p = _analysis_view().build_period(
        settings, "11/01 하루", ts,
        _plan([90.0], [1.0], cost=675e8, by_fuel={"nuclear": 5.0, "bituminous_coal": 85.0,
                                                 "hydro": 0.0}),
        _plan([80.0], cost=679e8),
        names={"nuclear": "원자력", "bituminous_coal": "유연탄"})
    assert p["cost_with"] == 675e8 and p["cost_without"] == 679e8
    assert p["cost_diff_won"] == -4e8  # 음수 = ESS 로 아낀 돈
    assert [f["name"] for f in p["by_fuel"]] == ["유연탄", "원자력", "hydro"]
    top = p["by_fuel"][0]
    assert top["ton"] == 85.0 and top["share_pct"] == pytest.approx(85 / 90 * 100)
    assert p["by_fuel"][2]["share_pct"] == 0.0


def test_analysis_html_has_tradeoff_and_fuel_share() -> None:
    html = _an_page().page_html({"status": "none", "label": "-", "reason": "x"})
    for text in ("비용·탄소 Trade-off", "발전원별 탄소 기여"):
        assert text in html, text


def test_vpp_scene_has_simple_name_tags() -> None:
    # 3D 모형 위에 이름만 띄운다 (풍력·태양광·관제센터 …). 숫자·지시선 없이, 클릭은 막지 않는다
    # (2026-11-30 사용자 요청)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert '<div id="names"></div>' in html and "function placeNames(" in html
    assert "VPP 관제센터" in html
    assert "#names { position: absolute; inset: 0; pointer-events: none;" in html
    assert "placeNames();" in html  # 카메라를 돌려도 매 프레임 모형을 따라간다


def test_vpp_scene_mix_bars_grow_smoothly() -> None:
    # 공급 구성 막대도 숫자처럼 이전 길이에서 새 길이로 부드럽게 늘고 줄어든다
    # (2026-11-30 사용자 요청)
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "function growBars(" in html and "growBars(document);" in html
    assert 'data-w="bar-${n}"' in html and 'data-w="bar-total"' in html
    assert "transition: width .6s" in html
