"""Two-Stage Stochastic(dispatch_api/stochastic.py)·발전기 로더(units.py) 단위 테스트.

솔버 시간을 줄이려고 작은 계통(4유닛 x 6시간 x 3시나리오)으로 성질만 확인한다.
"""

import dataclasses
import importlib.util
import os
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from shared.schemas import Scenario, SolverOptions

DISPATCH_DIR = Path(__file__).resolve().parents[1] / "services" / "dispatch_api"


def _load(name: str):
    if str(DISPATCH_DIR) not in sys.path:
        sys.path.insert(0, str(DISPATCH_DIR))
    spec = importlib.util.spec_from_file_location(name, DISPATCH_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


units = _load("units")
stochastic = _load("stochastic")

START = datetime(2026, 9, 22)
TIGHT = SolverOptions(time_limit_s=30, mip_gap=1e-6)
# 작은 계통 테스트용 고정값 (config 와 무관하게 성질만 본다)
RUN_KW = dict(reserve_ratio=0.10, shed_penalty=10_000_000.0)
PARAMS = stochastic.StochasticParams(
    reserve_short_penalty_krw_per_mw=1_000_000.0, vss_target_pct=3.0
)


def unit(uid: str, fuel: str, p_max: float, p_min: float, cost: float, **kw) -> "units.Unit":
    base = dict(
        ramp_up_mw_per_h=p_max, ramp_down_mw_per_h=p_max, min_up_h=1, min_down_h=1,
        startup_cost_krw=1_000_000, co2_ton_per_mwh=0.5, u_init=0, init_state_h=1,
    )
    base.update(kw)
    return units.Unit(id=uid, fuel=fuel, p_max_mw=p_max, p_min_mw=p_min,
                      fuel_cost_krw_per_mwh=cost, **base)


# 느린 기저 1기(켜져 있음, 최소가동 6h) + 느린 중간 1기(꺼진 지 1h 라 5h 더 못 켬) + 속응 LNG 2기
FLEET = [
    unit("base", "nuclear", 600, 300, 10_000, min_up_h=6, min_down_h=6, u_init=1, init_state_h=6,
         ramp_up_mw_per_h=100, ramp_down_mw_per_h=100),
    unit("mid", "bituminous_coal", 400, 150, 60_000, min_up_h=6, min_down_h=6,
         startup_cost_krw=30_000_000),
    unit("lng_a", "lng", 300, 100, 150_000, min_up_h=2, min_down_h=2, init_state_h=2),
    unit("lng_b", "lng", 300, 100, 150_000, min_up_h=2, min_down_h=2, init_state_h=2),
]


def scen(sid: str, prob: float, demand: list[float]) -> Scenario:
    return Scenario(scenario_id=sid, probability=prob, demand_mw=demand,
                    solar_mw=[0.0] * len(demand), wind_mw=[50.0] * len(demand))


SCENARIOS = [
    scen("low", 0.3, [700, 720, 750, 780, 760, 730]),
    scen("mid", 0.4, [800, 850, 900, 950, 900, 850]),
    scen("high", 0.3, [900, 980, 1100, 1250, 1150, 1000]),
]


@pytest.fixture(autouse=True)
def _no_forecast_api(monkeypatch):
    """forecast_api 가 없는 환경: 닫힌 포트로 바로 실패시켜 base_profile 폴백을 쓴다."""
    monkeypatch.setenv("FORECAST_URL", "http://127.0.0.1:9")


@pytest.fixture(scope="module")
def params():
    return PARAMS


@pytest.fixture(scope="module")
def result(params):
    return stochastic.run(FLEET, SCENARIOS, params, START, opts=TIGHT, compute_ws=True, **RUN_KW)


# ── 로더 ─────────────────────────────────────────────────────────────────────


def test_latest_fuel_costs_picks_latest_month_and_converts() -> None:
    rows = [
        {"month": "2026-08", "fuel": "lng", "cost_won_per_kwh": 150.0},
        {"month": "2026-09", "fuel": "lng", "cost_won_per_kwh": 156.6},
        {"month": "2026-09", "fuel": "oil", "cost_won_per_kwh": None},
    ]
    assert units.latest_fuel_costs(rows) == {"lng": pytest.approx(156_600.0)}


def test_load_units_reads_generators_yaml() -> None:
    costs = {f: 1000.0 for f in ("nuclear", "bituminous_coal", "anthracite", "oil", "lng")}
    fleet = units.load_units(fuel_costs=costs)
    assert len(fleet) == len({u.id for u in fleet})
    hydro = [u for u in fleet if u.fuel == "hydro"]
    assert hydro and all(u.fuel_cost_krw_per_mwh == 0 for u in hydro)  # yaml 명시값 우선
    assert all(u.p_min_mw <= u.p_max_mw for u in fleet)


def test_load_units_subset_and_missing_cost() -> None:
    picked = units.load_units(fuel_costs={"lng": 1.0}, ids=["lng_1", "hydro_1"])
    assert [u.id for u in picked] == ["lng_1", "hydro_1"]
    with pytest.raises(KeyError):
        units.load_units(fuel_costs={}, ids=["lng_1"])
    with pytest.raises(ValueError):
        units.load_units(fuel_costs={}, ids=["없는_유닛"])


def test_fetch_fuel_costs_falls_back_to_csv(monkeypatch) -> None:
    monkeypatch.setenv("COLLECTOR_URL", "http://127.0.0.1:9")  # 닫힌 포트
    costs = units.fetch_fuel_costs(timeout_s=0.5)
    assert costs["lng"] > costs["bituminous_coal"] > costs["nuclear"] > 0


# ── 모델 성질 ────────────────────────────────────────────────────────────────


def test_ws_le_rp_le_eev(result) -> None:
    v = result.vss
    assert result.status == "optimal"
    assert v.ws_won <= v.rp_won + 1 <= v.eev_won + 2
    assert v.vss_won == pytest.approx(v.eev_won - v.rp_won)
    assert v.evpi_won == pytest.approx(v.rp_won - v.ws_won)


def test_expected_cost_matches_rp(result) -> None:
    assert result.expected_cost.total_won == pytest.approx(result.vss.rp_won, rel=1e-6)


def test_balance_holds_in_every_scenario(params) -> None:
    m = stochastic.build_model(FLEET, SCENARIOS, params, 0.10, 1e7)
    sol = stochastic.solve(m, TIGHT)
    for s, sc in enumerate(SCENARIOS):
        supply = sol.second["p"][:, :, s].sum(axis=0) + sol.second["shed"][:, s]
        net = np.array(sc.demand_mw) - np.array(sc.wind_mw)
        assert (supply >= net - 1e-4).all()
        # S1 등호: 남는 발전은 재생 출력(풍력 50)만큼만 버릴 수 있다
        assert (supply <= np.array(sc.demand_mw) + 1e-4).all()


def test_surplus_is_limited_to_renewable_output(params) -> None:
    # 최소출력 300 인 기저가 초기 가동 6h 를 못 채워 꺼지지 못한다. 순수요 250 (수요 300, 풍력 50)
    # 이면 남는 50 은 풍력 출력 제한으로 흡수되지만, 수요 280 이면 버릴 곳이 없어 해가 없다
    must_run = [dataclasses.replace(FLEET[0], init_state_h=0)]
    ok = stochastic.solve(
        stochastic.build_model(must_run, [scen("x", 1.0, [300.0] * 6)], params, 0.0, 1e7), TIGHT
    )
    assert ok.status == "optimal"
    bad = stochastic.solve(
        stochastic.build_model(must_run, [scen("x", 1.0, [280.0] * 6)], params, 0.0, 1e7), TIGHT
    )
    assert bad.status == "infeasible"


def test_run_raises_when_ev_plan_is_infeasible_in_a_scenario(params) -> None:
    # EV(평균 순수요 335)는 최소출력 300 인 mid 를 켠다. 낮은 시나리오(수요 280)에서는
    # 그 출력을 버릴 곳이 없어 EEV 를 평가할 수 없다 → VSS 를 NaN 으로 내지 않고 멈춘다
    fleet = [dataclasses.replace(FLEET[1], p_min_mw=300, init_state_h=6), FLEET[2]]
    scs = [scen("low", 0.5, [280.0] * 6), scen("high", 0.5, [490.0] * 6)]
    with pytest.raises(RuntimeError, match="EEV"):
        stochastic.run(fleet, scs, params, START, opts=TIGHT, reserve_ratio=0.0,
                       shed_penalty=10_000_000.0)


def test_reserve_mw_is_a_fixed_margin_over_expected_net_load(params) -> None:
    # S5: Σ Pmax·u + q >= 기대 순수요 + R. 예비력을 올리면 가동 설비가 늘고 비용은 줄지 않는다
    net = stochastic.net_load(stochastic.mean_scenario(SCENARIOS))
    p_max = np.array([u.p_max_mw for u in FLEET])
    costs = []
    for reserve_mw in (0.0, 300.0):
        sol = stochastic.solve(
            stochastic.build_model(FLEET, SCENARIOS, params, 0.0, 1e7, reserve_mw=reserve_mw),
            TIGHT,
        )
        capacity = p_max @ sol.first["u"]
        assert (capacity + sol.first["res_short"] >= net + reserve_mw - 1e-4).all()
        costs.append(sol.objective)
    assert costs[1] >= costs[0] - 1


def test_no_load_cost_is_charged_per_committed_hour() -> None:
    # 무부하비 비중 k = 0.1: 가동 시간마다 k·c·Pmax, 출력에는 (1-k)·c.
    # 정격(100MW)에서는 c·Pmax 그대로, 절반 출력(50MW)에서는 0.9·c·50 + 0.1·c·100
    lng = unit("solo", "lng", 100, 0, 100_000, startup_cost_krw=0, u_init=1)
    p = dataclasses.replace(PARAMS, no_load_share={"lng": 0.1})
    kw = dict(opts=TIGHT, reserve_ratio=0.0, shed_penalty=10_000_000.0)
    full = stochastic.run([lng], [scen("x", 1.0, [150.0, 150.0])], p, START, **kw)
    half = stochastic.run([lng], [scen("x", 1.0, [100.0, 100.0])], p, START, **kw)
    assert full.vss.rp_won == pytest.approx(2 * 100_000 * 100)
    assert half.vss.rp_won == pytest.approx(2 * (0.9 * 100_000 * 50 + 0.1 * 100_000 * 100))
    assert half.expected_cost.fuel_won == pytest.approx(half.vss.rp_won)


def test_output_follows_first_stage_commitment(params) -> None:
    # S2: 2단계 출력은 1단계 가동 상태 u 안에서만 움직인다 (실시간 추가 기동 없음)
    sol = stochastic.solve(stochastic.build_model(FLEET, SCENARIOS, params, 0.10, 1e7), TIGHT)
    for g, unit_ in enumerate(FLEET):
        on = sol.first["u"][g][:, None]
        p = sol.second["p"][g]
        assert (p <= unit_.p_max_mw * on + 1e-6).all()
        assert (p >= unit_.p_min_mw * on - 1e-6).all()


def test_ramp_limits_hourly_change(params) -> None:
    # S3: |P[t] - P[t-1]| <= RampRate. 기저 유닛(램프 100)이 시나리오마다 지킨다
    sol = stochastic.solve(stochastic.build_model(FLEET, SCENARIOS, params, 0.10, 1e7), TIGHT)
    assert (np.abs(np.diff(sol.second["p"][0], axis=0)) <= 100 + 1e-6).all()


def test_objective_is_startup_fuel_and_shed(result) -> None:
    # 3장 목적함수: 기동비 + 연료비 + 부하차단. 예비력이 충분하면 가정 항(페널티)은 0
    c = result.expected_cost
    assert c.recourse_won == pytest.approx(0.0, abs=1e-6)
    assert c.total_won == pytest.approx(c.startup_won + c.fuel_won + c.shed_won)


def test_fixed_first_stage_is_respected(params) -> None:
    ev = stochastic.solve(
        stochastic.build_model(FLEET, [stochastic.mean_scenario(SCENARIOS)], params, 0.1, 1e7),
        TIGHT,
    )
    eev = stochastic.solve(
        stochastic.build_model(FLEET, SCENARIOS, params, 0.1, 1e7, fixed=ev.first), TIGHT
    )
    for name in ("u", "y", "z"):
        np.testing.assert_array_equal(eev.first[name], ev.first[name])


def test_min_up_time_from_initial_state(params) -> None:
    # 기저 유닛은 초기 가동 6h 를 이미 채웠고, mid 는 기동하면 6h 유지해야 한다
    m = stochastic.build_model(FLEET, SCENARIOS, params, 0.10, 1e7)
    sol = stochastic.solve(m, TIGHT)
    u_mid = sol.first["u"][1]
    starts = [t for t in range(1, len(u_mid)) if u_mid[t] > u_mid[t - 1]]
    for t in starts:
        assert u_mid[t:t + 6].all() or t + 6 > len(u_mid) and u_mid[t:].all()


def test_shed_when_capacity_short(params) -> None:
    # 순부하 1950. 0~4시는 base+LNG = 1200, 5시에야 mid 가 켜져 1600 → 750x5 + 350 부족
    huge = [scen("x", 1.0, [2000.0] * 6)]
    r = stochastic.run(FLEET, huge, params, START, opts=TIGHT, **RUN_KW)
    assert r.scenarios[0].shed_mwh == pytest.approx(750 * 5 + 350, rel=1e-6)
    assert r.expected_hours[0].shed_mw == pytest.approx(750, rel=1e-6)


RT_PARAMS = dataclasses.replace(PARAMS, startup_time_h={"lng": 2, "bituminous_coal": 6})


def test_intraday_start_rules() -> None:
    # R1: 원자력은 당일 기동 불가, LNG 는 2시부터, 석탄은 6h 라 6시간 계획에서는 불가
    sol = stochastic.solve(
        stochastic.build_model(FLEET, SCENARIOS, RT_PARAMS, 0.0, 1e7), TIGHT
    )
    urt, u = sol.second["urt"], sol.first["u"]
    assert not urt[0].any() and not urt[1].any()
    assert not urt[2:, :2].any()
    # R2: 1단계에서 켠 유닛은 당일 또 켜지 않는다
    assert (u[:, :, None] + urt <= 1).all()
    # S2: 출력은 실제 가동 상태 o = u + u^RT 안에서만
    for g, unit_ in enumerate(FLEET):
        o = u[g][:, None] + urt[g]
        assert (sol.second["p"][g] <= unit_.p_max_mw * o + 1e-6).all()
    # R3: 당일 기동이 있으면 기동비 변수가 켜진다
    starts = np.diff(np.concatenate([np.zeros_like(urt[:, :1]), urt], axis=1), axis=1) > 0
    assert (sol.second["yrt"][starts] == 1).all()


def test_intraday_start_lowers_or_keeps_rp() -> None:
    # 2단계 선택지가 늘면 RP 는 같거나 줄어든다
    base = stochastic.solve(
        stochastic.build_model(FLEET, SCENARIOS, PARAMS, 0.0, 1e7), TIGHT
    )
    rt = stochastic.solve(stochastic.build_model(FLEET, SCENARIOS, RT_PARAMS, 0.0, 1e7), TIGHT)
    assert rt.objective <= base.objective + 1


def test_intraday_startup_off_removes_rt_variables() -> None:
    # 기동시간 표가 있어도 intraday_startup 을 끄면 당일 추가 기동 변수가 생기지 않는다
    off = dataclasses.replace(RT_PARAMS, intraday_startup=False)
    assert len(stochastic.build_model(FLEET, SCENARIOS, RT_PARAMS, 0.0, 1e7).RT) > 0
    assert len(stochastic.build_model(FLEET, SCENARIOS, off, 0.0, 1e7).RT) == 0


def test_mean_scenario_weights() -> None:
    m = stochastic.mean_scenario(SCENARIOS)
    assert m.demand_mw[0] == pytest.approx(0.3 * 700 + 0.4 * 800 + 0.3 * 900)


def test_load_params_reads_yaml() -> None:
    p = stochastic.load_params()
    assert p.reserve_short_penalty_krw_per_mw > 0
    assert p.startup_time_h["lng"] == 2 and "nuclear" not in p.startup_time_h
    # 저장소 config 는 당일 추가 기동을 꺼 둔다 (formulation.md 8.2 가정)
    assert not p.intraday_startup
    assert p.rt_start_hour(unit("x", "lng", 1, 0, 0)) is None
    on = dataclasses.replace(p, intraday_startup=True)
    assert on.rt_start_hour(unit("x", "lng", 1, 0, 0)) == 2
    assert on.rt_start_hour(unit("y", "hydro", 1, 0, 0)) == 1  # ceil(0.1)
    assert 0 < p.no_load_share["lng"] < 1 and "nuclear" not in p.no_load_share


def test_status_reports_non_optimal_ev(params, monkeypatch) -> None:
    """RP 가 optimal 이어도 EV 가 시간 제한에 걸리면 VSS 를 믿을 수 없으니 status 로 드러낸다."""
    real_solve = stochastic.solve
    calls = []

    def solve(m, opts):
        sol = real_solve(m, opts)
        calls.append(sol)
        return dataclasses.replace(sol, status="time_limit") if len(calls) == 2 else sol

    monkeypatch.setattr(stochastic, "solve", solve)
    res = stochastic.run(
        FLEET, SCENARIOS, params, START, opts=TIGHT, compute_ws=False, **RUN_KW
    )
    assert calls[0].status == "optimal"
    assert res.status == "time_limit"


def test_response_shape(result) -> None:
    assert len(result.first_stage) == len(FLEET) * 6
    assert len(result.scenarios) == 3 and result.n_scenarios == 3
    assert sum(s.probability for s in result.scenarios) == pytest.approx(1.0)
    assert result.scenarios[0].hours is None


# ── API ──────────────────────────────────────────────────────────────────────


def test_api_stochastic(monkeypatch) -> None:
    monkeypatch.setenv("COLLECTOR_URL", "http://127.0.0.1:9")
    main = _load("main")
    body = {
        "start": "2026-09-22T00:00:00+09:00",
        "scenarios": [s.model_dump() for s in SCENARIOS],
        "generator_ids": ["lng_1", "lng_2", "lng_3", "hydro_1"],
        "include_scenario_hours": True,
        "solver": {"time_limit_s": 20, "mip_gap": 0.001},
    }
    r = TestClient(main.app).post("/api/v1/dispatch/stochastic", json=body)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["n_scenarios"] == 3 and len(data["scenarios"][0]["hours"]) == 6
    assert data["scenario_generator"] == "request"
    assert {"rp_won", "eev_won", "vss_pct", "target_met"} <= data["vss"].keys()


@pytest.mark.parametrize(
    ("body", "expected"),
    [({}, 10), ({"demand_steps": 6}, 12), ({"demand_steps": 6, "demand_step_pct": 1.0}, 12)],
)
def test_api_generated_scenarios_use_given_steps(body, expected, result, monkeypatch) -> None:
    main = _load("main")
    real_generate, seen = main.generate, []

    def generate(req):
        res = real_generate(req)
        seen.append(len(res.scenarios))
        return res

    monkeypatch.setattr(main, "generate", generate)
    monkeypatch.setattr(main, "load_units", lambda ids=None: FLEET)
    monkeypatch.setattr(main.stochastic, "run", lambda *a, **k: result)
    r = TestClient(main.app).post(
        "/api/v1/dispatch/stochastic", json={"start": "2026-09-22T00:00:00", **body}
    )
    assert r.status_code == 200, r.text
    assert seen == [expected]
    # forecast_api 가 없어 base_profile (m_t 없음) → v4 대신 v3
    assert r.json()["scenario_generator"] == "v3"


def test_api_rejects_ragged_scenarios() -> None:
    main = _load("main")
    bad = [SCENARIOS[0].model_dump(), {**SCENARIOS[1].model_dump(), "demand_mw": [1.0]}]
    r = TestClient(main.app).post(
        "/api/v1/dispatch/stochastic", json={"start": "2026-09-22T00:00:00", "scenarios": bad}
    )
    assert r.status_code == 422


# ── 미리 계산 (precompute.py) ────────────────────────────────────────────────


def test_precompute_config_reads_yaml(tmp_path, monkeypatch) -> None:
    import yaml

    precompute = _load("precompute")
    raw = units.read_stochastic_yaml()
    raw["precompute"]["reserve_mw"]["value"] = 500
    raw["precompute"]["reserve_ratio"]["value"] = 0.0
    raw["precompute"]["unknown"] = 1
    f = tmp_path / "stochastic.yaml"
    f.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    monkeypatch.delenv("PRECOMPUTE_ENABLED", raising=False)
    cfg = precompute.load_config(f)
    assert cfg.reserve_mw == 500 and cfg.reserve_ratio == 0.0 and cfg.enabled
    monkeypatch.setenv("PRECOMPUTE_ENABLED", "false")
    assert not precompute.load_config(f).enabled


def test_precompute_repo_config_matches_measurement_table() -> None:
    cfg = _load("precompute").load_config()
    assert (cfg.reserve_ratio, cfg.reserve_mw) == (0.0, 700.0)
    assert cfg.shed_penalty_won_per_mwh == 3_093_000
    assert (cfg.refresh_hours, cfg.retry_minutes) == (1, 5)
    assert cfg.mip_gap == 1e-4  # 0.1% 면 EV 가 흔들려 VSS 가 크게 바뀐다


def test_precompute_compute_once_done_then_error_keeps_result(result, monkeypatch) -> None:
    precompute = _load("precompute")
    store = precompute.LatestStore(dataclasses.replace(precompute.load_config(), enabled=True))
    assert store.snapshot().state == "pending"
    monkeypatch.setattr(precompute, "load_units", lambda: FLEET)
    monkeypatch.setattr(precompute.stochastic, "run", lambda *a, **k: result)
    precompute.compute_once(store, now=datetime(2026, 10, 23, 15, 30))
    snap = store.snapshot()
    assert snap.state == "done" and snap.result.vss.vss_pct == result.vss.vss_pct
    assert snap.computed_at is not None

    def boom(*a, **k):
        raise RuntimeError("RP 를 풀지 못했다")

    monkeypatch.setattr(precompute.stochastic, "run", boom)
    precompute.compute_once(store)
    snap = store.snapshot()
    assert snap.state == "error" and "RP" in snap.error
    assert snap.result is not None  # 이전 결과는 남는다


def test_precompute_retries_fallback_result_once_forecast_is_back(result, monkeypatch) -> None:
    precompute = _load("precompute")
    store = precompute.LatestStore(dataclasses.replace(precompute.load_config(), enabled=True))
    fallback = sys.modules["scenarios"].DEFAULT_BASE
    solved = []
    monkeypatch.setattr(precompute, "load_units", lambda: FLEET)
    monkeypatch.setattr(precompute.stochastic, "run", lambda *a, **k: solved.append(1) or result)
    monkeypatch.setattr(precompute, "resolve_base", lambda now=None: fallback)
    precompute.compute_once(store)
    assert store.snapshot().result.base_source == "config" and store.used_fallback_base()
    assert precompute.next_wait_s(store) == store.cfg.retry_minutes * 60

    # forecast_api 가 아직 안 되면 다시 풀지 않고 이전 결과를 그대로 둔다
    precompute.compute_once(store, forecast_only=True)
    assert len(solved) == 1 and store.snapshot().state == "done"

    forecast = fallback.model_copy(update={"source": "forecast_api"})
    monkeypatch.setattr(precompute, "resolve_base", lambda now=None: forecast)
    precompute.compute_once(store, forecast_only=True)
    assert len(solved) == 2 and store.snapshot().result.base_source == "forecast_api"
    assert not store.used_fallback_base()
    assert precompute.next_wait_s(store) == store.cfg.refresh_hours * 3600


def test_precompute_disabled_starts_no_thread() -> None:
    import threading

    precompute = _load("precompute")
    store = precompute.LatestStore(dataclasses.replace(precompute.load_config(), enabled=False))
    assert precompute.start_background(store, threading.Event()) is None
    assert store.snapshot().state == "disabled"


def test_api_stochastic_latest(monkeypatch) -> None:
    monkeypatch.setenv("PRECOMPUTE_ENABLED", "false")
    main = _load("main")
    r = TestClient(main.app).get("/api/v1/dispatch/stochastic/latest")
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "disabled" and data["result"] is None
    assert data["n_scenarios"] == 10  # scenario_generator 기본값 (수요 ±5단계)
    assert data["reserve_ratio"] == 0.0 and data["reserve_mw"] == 700.0


# ── config/stochastic.yaml ({value, unit, source}) ──────────────────────────


def test_cfg_value_checks_unit() -> None:
    node = {"value": 60, "unit": "s", "source": "x"}
    assert units.cfg_value(node, "s") == 60
    with pytest.raises(ValueError):
        units.cfg_value(node, "min")
    with pytest.raises(ValueError):
        units.cfg_value(60, "s")  # 맨 숫자는 받지 않는다


def test_api_fills_empty_fields_from_config(result, monkeypatch) -> None:
    main = _load("main")
    d = stochastic.load_request_defaults()
    seen = {}

    def run(*a, **k):
        seen.update(k)
        return result

    monkeypatch.setattr(main, "load_units", lambda ids=None: FLEET)
    monkeypatch.setattr(main.stochastic, "run", run)
    r = TestClient(main.app).post(
        "/api/v1/dispatch/stochastic", json={"start": "2026-09-22T00:00:00"}
    )
    assert r.status_code == 200, r.text
    assert seen["reserve_ratio"] == d.reserve_ratio
    assert seen["reserve_mw"] == d.reserve_mw
    assert seen["shed_penalty"] == d.shed_penalty_won_per_mwh
    assert (seen["opts"].time_limit_s, seen["opts"].mip_gap) == (d.time_limit_s, d.mip_gap)


def test_repo_config_has_no_time_limit() -> None:
    assert stochastic.load_request_defaults().time_limit_s is None
    assert _load("precompute").load_config().time_limit_s is None


def test_solve_without_time_limit(params) -> None:
    res = stochastic.run(FLEET, SCENARIOS, params, START, compute_ws=False,
                         opts=SolverOptions(time_limit_s=None, mip_gap=1e-6), **RUN_KW)
    assert res.status == "optimal" and res.vss.vss_won >= -1e-6 * res.vss.eev_won


def test_api_uses_forecast_window_when_base_empty(result, monkeypatch) -> None:
    from shared.schemas import ScenarioProfile

    main = _load("main")
    start = datetime.fromisoformat("2026-09-27T01:00:00+09:00")
    base = ScenarioProfile(demand_mw=[800.0] * 6, solar_mw=[0.0] * 6, wind_mw=[50.0] * 6,
                           start=start, source="forecast_api")
    seen = {}

    def run(*a, **k):
        seen.update(k)
        return result

    monkeypatch.setattr(main, "resolve_base", lambda: base)
    monkeypatch.setattr(main, "load_units", lambda ids=None: FLEET)
    monkeypatch.setattr(main.stochastic, "run", run)
    client = TestClient(main.app)
    r = client.post("/api/v1/dispatch/stochastic", json={"start": "2026-11-02T00:00:00+09:00"})
    assert r.status_code == 200, r.text
    assert seen["start"] == start  # 예측 구간이 계획 시작 시각이 된다
    assert r.json()["base_source"] == "forecast_api"

    body = {"scenarios": [s.model_dump() for s in SCENARIOS]}
    r = client.post("/api/v1/dispatch/stochastic", json=body)
    assert r.status_code == 200 and r.json()["base_source"] == "request"
    assert seen["start"].hour == 0 and seen["start"].utcoffset().total_seconds() == 9 * 3600


# ── 발전원 조합별 VSS 미리 계산 (precompute.MixStore) ─────────────────────────


def _mix_store(monkeypatch, enabled: bool = True):
    precompute = _load("precompute")
    cfg = dataclasses.replace(precompute.load_config(), enabled=True, mix_enabled=enabled)
    calls = []

    def measure(base, opts, n_combos=None, log=print, line=None):
        calls.append((base.start, opts.mip_gap, opts.time_limit_s))
        return {"plan_day": base.start.date().isoformat(), "rows": []}

    monkeypatch.setattr(precompute.vss_mix_compute, "measure_base", measure)
    # 실제로는 별도 프로세스에서 돈다 (test_mix_runs_measure_in_subprocess). 가짜 measure 를 쓰려고
    # 여기서는 같은 프로세스에서 부른다
    monkeypatch.setattr(precompute, "run_isolated", lambda fn, *args: fn(*args))
    return precompute, precompute.LatestStore(cfg), precompute.MixStore(cfg), calls


def test_mix_computes_once_per_plan_day(result, monkeypatch) -> None:
    precompute, store, mix, calls = _mix_store(monkeypatch)
    base = sys.modules["scenarios"].DEFAULT_BASE.model_copy(update={
        "source": "forecast_api", "start": datetime(2026, 12, 3, tzinfo=precompute.KST)})
    store.set_done(result, datetime.now(precompute.KST), base)
    assert precompute.compute_mix_if_needed(store, mix)
    assert not precompute.compute_mix_if_needed(store, mix)  # 같은 계획일이면 다시 안 푼다
    snap = mix.snapshot()
    assert snap.state == "done" and snap.plan_day == "2026-12-03"
    assert calls[0][1:] == (store.cfg.mip_gap, store.cfg.mix_time_limit_s)  # 타일과 같은 gap

    store.set_done(result, datetime.now(precompute.KST),
                   base.model_copy(update={"start": datetime(2026, 12, 4, tzinfo=precompute.KST)}))
    assert precompute.compute_mix_if_needed(store, mix)  # 11시가 지나 계획일이 바뀌면 다시 푼다
    assert mix.snapshot().plan_day == "2026-12-04" and len(calls) == 2


def test_mix_skips_fallback_base_and_disabled(result, monkeypatch) -> None:
    precompute, store, mix, calls = _mix_store(monkeypatch)
    fallback = sys.modules["scenarios"].DEFAULT_BASE  # source="config"
    store.set_done(result, datetime.now(precompute.KST), fallback)
    assert not precompute.compute_mix_if_needed(store, mix) and calls == []

    precompute, store, mix, calls = _mix_store(monkeypatch, enabled=False)
    assert mix.snapshot().state == "disabled"


def test_mix_error_keeps_previous_result(result, monkeypatch) -> None:
    precompute, store, mix, _ = _mix_store(monkeypatch)
    base = sys.modules["scenarios"].DEFAULT_BASE.model_copy(update={
        "source": "forecast_api", "start": datetime(2026, 12, 3, tzinfo=precompute.KST)})
    store.set_done(result, datetime.now(precompute.KST), base)
    precompute.compute_mix_if_needed(store, mix)

    def boom(*a, **k):
        raise RuntimeError("HiGHS 실패")

    monkeypatch.setattr(precompute.vss_mix_compute, "measure_base", boom)
    store.set_done(result, datetime.now(precompute.KST),
                   base.model_copy(update={"start": datetime(2026, 12, 4, tzinfo=precompute.KST)}))
    assert not precompute.compute_mix_if_needed(store, mix)
    snap = mix.snapshot()
    assert snap.state == "error" and "HiGHS" in snap.error and snap.plan_day == "2026-12-03"


def test_api_stochastic_mix_latest(monkeypatch) -> None:
    monkeypatch.setenv("PRECOMPUTE_ENABLED", "false")
    main = _load("main")
    r = TestClient(main.app).get("/api/v1/dispatch/stochastic/mix/latest")
    assert r.status_code == 200
    data = r.json()
    assert data["state"] == "disabled" and data["result"] is None and data["plan_day"] is None


def test_api_dispatch_base_returns_plan_forecast(monkeypatch) -> None:
    """MILP 가 쓰는 기준 예측을 그대로 낸다 (대시보드 통합 관제의 태양광·풍력)."""
    monkeypatch.setenv("PRECOMPUTE_ENABLED", "false")
    main = _load("main")
    base = sys.modules["scenarios"].DEFAULT_BASE.model_copy(update={
        "source": "forecast_api", "renewable_model": "lightgbm",
        "start": datetime(2026, 12, 4, tzinfo=sys.modules["forecast_client"].KST)})
    monkeypatch.setattr(main, "cached_latest_base", lambda: base)
    r = TestClient(main.app).get("/api/v1/dispatch/base")
    assert r.status_code == 200
    data = r.json()
    assert data["solar_mw"] == base.solar_mw and data["wind_mw"] == base.wind_mw
    assert data["start"].startswith("2026-12-04") and data["renewable_model"] == "lightgbm"


def test_api_dispatch_base_unavailable_is_503(monkeypatch) -> None:
    monkeypatch.setenv("PRECOMPUTE_ENABLED", "false")
    main = _load("main")

    def down():
        raise main.ForecastUnavailableError("forecast_api 호출 실패")

    monkeypatch.setattr(main, "cached_latest_base", down)
    r = TestClient(main.app).get("/api/v1/dispatch/base")
    assert r.status_code == 503 and "forecast_api" in r.json()["detail"]


def test_run_isolated_runs_in_another_process() -> None:
    """조합별 VSS (5분) 를 같은 프로세스에서 돌리면 GIL 때문에 MILP 요청이 늦어진다."""
    precompute = _load("precompute")
    assert precompute.run_isolated(os.getpid) != os.getpid()


def test_mix_runs_measure_in_subprocess(result, monkeypatch) -> None:
    precompute, store, mix, _ = _mix_store(monkeypatch)
    used = []
    monkeypatch.setattr(precompute, "run_isolated",
                        lambda fn, *args: used.append(fn) or fn(*args))
    base = sys.modules["scenarios"].DEFAULT_BASE.model_copy(update={
        "source": "forecast_api", "start": datetime(2026, 12, 3, tzinfo=precompute.KST)})
    store.set_done(result, datetime.now(precompute.KST), base)
    assert precompute.compute_mix_if_needed(store, mix)
    assert used == [precompute.vss_mix_compute.measure_base]
