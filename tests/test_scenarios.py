"""시나리오 생성기(dispatch_api/scenarios.py) 단위 테스트 + POST /api/v1/scenarios."""

import importlib.util
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from shared.schemas import ScenarioProfile, ScenarioRequest

DISPATCH_DIR = Path(__file__).resolve().parents[1] / "services" / "dispatch_api"


def _load(name: str):
    if str(DISPATCH_DIR) not in sys.path:
        sys.path.insert(0, str(DISPATCH_DIR))  # main.py 가 `import scenarios` 를 평평하게 쓴다
    spec = importlib.util.spec_from_file_location(name, DISPATCH_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


scenarios = _load("scenarios")

# forecast_api 응답 모양의 기준 예측 (구간 반폭 포함)
H = 24
FORECAST_BASE = ScenarioProfile(
    demand_mw=[60000.0 + 8000 * np.sin(np.pi * h / H) for h in range(H)],
    solar_mw=[0.0] * 6 + [3000.0] * 12 + [0.0] * 6,
    wind_mw=[150.0] * H,
    demand_margin_mw=[4800.0] * H,
    solar_margin_mw=[15.0] * 6 + [900.0] * 12 + [15.0] * 6,
    wind_margin_mw=[250.0] * H,
    source="forecast_api",
)


@pytest.fixture(autouse=True)
def _no_forecast_api(monkeypatch):
    """forecast_api 가 없는 환경: 닫힌 포트로 바로 실패시켜 base_profile 폴백을 쓴다."""
    monkeypatch.setenv("FORECAST_URL", "http://127.0.0.1:9")


@pytest.fixture(scope="module")
def result():
    """v3 (수요 ±단계)."""
    return scenarios.generate(ScenarioRequest(generator="v3", base=FORECAST_BASE))


@pytest.fixture
def uniform(monkeypatch):
    """v4 균등 확률 (지금까지 방식: 확률표의 bins 그대로)."""
    monkeypatch.setitem(scenarios.CFG, "v4_probability", "uniform")


@pytest.fixture
def v4(uniform):
    return scenarios.generate(ScenarioRequest(base=FORECAST_BASE))


# ── v3 ───────────────────────────────────────────────────────────────────────


def test_default_set_is_ten_demand_levels(result) -> None:
    assert result.horizon_h == 24 and result.generator == "v3" and result.generator_note is None
    assert [s.scenario_id for s in result.scenarios] == [
        "D-10", "D-08", "D-06", "D-04", "D-02", "D+02", "D+04", "D+06", "D+08", "D+10"]
    for sc in result.scenarios:
        assert len(sc.demand_mw) == len(sc.solar_mw) == len(sc.wind_mw) == 24
    assert result.base.demand_margin_mw == FORECAST_BASE.demand_margin_mw  # 응답에 구간도 실린다


def test_equal_probabilities(result) -> None:
    assert all(s.probability == pytest.approx(0.1) for s in result.scenarios)


def test_only_demand_moves(result) -> None:
    by_id = {s.scenario_id: s for s in result.scenarios}
    d0 = np.asarray(FORECAST_BASE.demand_mw)
    assert by_id["D+06"].demand_mw == pytest.approx(list(d0 * 1.06))
    assert by_id["D-10"].demand_mw == pytest.approx(list(d0 * 0.90))
    # 태양광·풍력은 예측 그대로 — 켜고 끄는 대상이 아니라 수요에서 빼는 공급이다
    for sc in result.scenarios:
        assert sc.solar_mw == FORECAST_BASE.solar_mw and sc.wind_mw == FORECAST_BASE.wind_mw
        assert sc.solar_dev_pct == sc.wind_dev_pct == 0.0


def test_labels_and_peaks(result) -> None:
    sc = result.scenarios[-1]
    assert sc.label == "수요 +10%" and sc.demand_dev_pct == pytest.approx(10.0)
    net = np.asarray(sc.demand_mw) - np.asarray(sc.solar_mw) - np.asarray(sc.wind_mw)
    assert sc.peak_net_load_mw == pytest.approx(net.max())
    peaks = [s.peak_net_load_mw for s in result.scenarios]
    assert peaks == sorted(peaks)  # 수요가 낮은 쪽부터


def test_same_input_same_result(uniform) -> None:
    for gen in ("v3", "v4"):
        req = ScenarioRequest(generator=gen, base=FORECAST_BASE)
        assert scenarios.generate(req) == scenarios.generate(req)


def test_design_checks_pass(result) -> None:
    assert [c.name for c in result.checks if not c.ok] == []
    assert len(result.checks) == 4


def test_custom_steps() -> None:
    req = ScenarioRequest(generator="v3", demand_steps=2, demand_step_pct=2.5, base=FORECAST_BASE)
    assert scenarios.levels(req) == [-5.0, -2.5, 2.5, 5.0]
    res = scenarios.generate(req)
    assert [s.scenario_id for s in res.scenarios] == ["D-05", "D-2.5", "D+2.5", "D+05"]
    assert sum(s.probability for s in res.scenarios) == pytest.approx(1.0)
    # 4개면 "시나리오 수 ≥ 10" 만 실패한다
    assert [c.name for c in res.checks if not c.ok] == ["시나리오 수 ≥ 10"]


def test_physical_range_check_fails_on_negative_demand() -> None:
    """폭이 100% 를 넘으면 수요를 0 에서 자르고 물리 범위·편향 검사에 드러난다."""
    res = scenarios.generate(ScenarioRequest(generator="v3", demand_steps=6, demand_step_pct=20.0))
    assert min(min(s.demand_mw) for s in res.scenarios) == 0.0
    failed = {c.name for c in res.checks if not c.ok}
    assert "물리 범위" in failed and any(n.startswith("기대 수요 편향") for n in failed)


def test_custom_base_profile_without_margins() -> None:
    base = ScenarioProfile(demand_mw=[100.0] * 12, solar_mw=[0.0] * 6 + [10.0] * 6,
                           wind_mw=[5.0] * 12)
    res = scenarios.generate(ScenarioRequest(base=base))
    assert res.horizon_h == 12
    # 구간(m_t)이 없으니 기본값 v4 를 요청해도 v3 로 폴백하고 이유를 적는다
    assert res.generator == "v3" and "m_t" in res.generator_note
    assert res.scenarios[0].demand_mw == pytest.approx([90.0] * 12)


# ── v4 ───────────────────────────────────────────────────────────────────────


def test_v4_is_default_and_follows_table(v4) -> None:
    table = scenarios.CFG["v4_table"]
    assert scenarios.CFG["generator"] == "v4"
    assert v4.generator == "v4" and v4.generator_note is None
    assert len(v4.scenarios) == len(table["bins"]) >= 10
    assert [s.probability for s in v4.scenarios] == [b["probability"] for b in table["bins"]]
    assert [s.scenario_id for s in v4.scenarios] == [f"U{b['u_s']:+.2f}" for b in table["bins"]]
    us = [b["u_s"] for b in table["bins"]]
    assert us == sorted(us)  # u 가 낮은 쪽부터


def test_v4_moves_demand_by_u_times_margin(v4) -> None:
    pred = np.asarray(FORECAST_BASE.demand_mw)
    m = np.asarray(FORECAST_BASE.demand_margin_mw)
    for sc, b in zip(v4.scenarios, scenarios.CFG["v4_table"]["bins"]):
        assert sc.demand_mw == pytest.approx(list(pred + b["u_s"] * m))
        assert sc.solar_mw == FORECAST_BASE.solar_mw and sc.wind_mw == FORECAST_BASE.wind_mw


def test_v4_labels() -> None:
    assert scenarios.u_id(1.16) == "U+1.16" and scenarios.u_id(-0.5) == "U-0.50"
    assert scenarios.u_label(1.16) == "구간 위 끝 +1.16배"
    assert scenarios.u_label(-0.492) == "구간 아래 끝 -0.49배"


def test_v4_checks_report_bias_as_measured(v4) -> None:
    """과거 오차가 위로 치우쳐 기대 수요가 예측보다 높다. 억지로 맞추지 않고 수치를 보고한다."""
    table = scenarios.CFG["v4_table"]
    e_u = sum(b["probability"] * b["u_s"] for b in table["bins"])
    pred = np.asarray(FORECAST_BASE.demand_mw)
    m = np.asarray(FORECAST_BASE.demand_margin_mw)
    bias = e_u * m.sum() / pred.sum() * 100
    check = next(c for c in v4.checks if c.name.startswith("기대 수요 편향"))
    assert check.detail.endswith(f"{bias:+.2f}%")
    assert check.ok == (abs(bias) <= scenarios.CFG["check_demand_bias"])
    assert sum(s.probability for s in v4.scenarios) == pytest.approx(1.0)


def test_endpoint() -> None:
    from fastapi.testclient import TestClient

    app = _load("main").app
    client = TestClient(app)
    res = client.post("/api/v1/scenarios", json={"demand_steps": 6})
    assert res.status_code == 200
    body = res.json()
    assert len(body["scenarios"]) == 12
    assert body["base"]["source"] == "config"  # forecast_api 가 없으면 폴백
    assert body["generator"] == "v3"  # base_profile 에는 m_t 가 없어 v4 → v3
    assert all(c["ok"] for c in body["checks"])
    assert set(body) == {"horizon_h", "generator", "generator_note", "v4_probability", "n_eff",
                         "base", "scenarios", "checks"}

    res = client.post("/api/v1/scenarios", json={"base": FORECAST_BASE.model_dump(mode="json")})
    assert res.json()["generator"] == "v4"
    assert client.post("/api/v1/scenarios", json={"generator": "v5"}).status_code == 422

    assert client.post("/api/v1/scenarios", json={"demand_steps": 0}).status_code == 422
    assert client.post("/api/v1/scenarios", json={"demand_step_pct": 0}).status_code == 422


def test_empty_request_uses_config_defaults() -> None:
    """비운 필드는 config/stochastic.yaml 의 scenario_generator 값으로 채운다."""
    req = scenarios.with_defaults(ScenarioRequest(demand_steps=3))
    assert req.demand_steps == 3  # 준 값은 그대로
    assert req.demand_step_pct == scenarios.CFG["demand_step_pct"]
    full = scenarios.with_defaults(ScenarioRequest())
    for field in scenarios.REQUEST_FIELDS:
        assert getattr(full, field) == scenarios.CFG[field]


# ── v4 가중치 확률 (계획일과 비슷한 날일수록 크게) ──────────────────────────────

KST = timezone(timedelta(hours=9))
EDGES = [-0.5, 0.0, 0.5]  # 4칸


def _day(day: str, u: float, temp: float = 10.0, peak: float = 70000.0) -> dict:
    return {"day": day, "u_day": u, "temperature_c": temp, "predicted_peak_mw": peak}


def _table(days: list[dict]) -> dict:
    return {"bin_edges": EDGES, "days": days, "weather_input": "forecast", "bins": []}


@pytest.fixture
def weighted(monkeypatch):
    """가중치 방식 + 작은 표. 각 테스트가 _table 로 days 를 바꾼다."""
    def use(days, s_day=30.0, s_temp=None, s_peak=None):
        monkeypatch.setitem(scenarios.CFG, "v4_probability", "weighted")
        monkeypatch.setitem(scenarios.CFG, "v4_table", _table(days))
        monkeypatch.setitem(scenarios.CFG, "v4_weight_s_day", s_day)
        monkeypatch.setitem(scenarios.CFG, "v4_weight_s_temp", s_temp)
        monkeypatch.setitem(scenarios.CFG, "v4_weight_s_peak", s_peak)
    return use


def _base(day: date, temp: float | None = None) -> ScenarioProfile:
    start = datetime(day.year, day.month, day.day, tzinfo=KST)
    return FORECAST_BASE.model_copy(update={
        "start": start, "temperature_c": None if temp is None else [temp] * H})


def test_day_distance_ignores_year_and_wraps() -> None:
    assert scenarios.day_distance(date(2026, 12, 31), date(2026, 1, 1)) == 1
    assert scenarios.day_distance(date(2025, 12, 4), date(2026, 12, 4)) == 0
    assert scenarios.day_distance(date(2026, 1, 1), date(2026, 7, 2)) == 182


def test_weights_multiply_three_gaussians() -> None:
    days = [_day("2026-01-01", 0.0, temp=7.0, peak=72000.0)]
    w = scenarios.v4_weights(days, date(2026, 1, 31), temp=4.0, peak=70000.0,
                             s_day=30.0, s_temp=3.0, s_peak=4000.0)
    assert w[0] == pytest.approx(np.exp(-1.0) * np.exp(-1.0) * np.exp(-0.25))
    # 끈 항 (None) 은 곱하지 않는다
    assert scenarios.v4_weights(days, date(2026, 1, 1), temp=None, peak=0.0,
                                s_day=30.0, s_temp=None, s_peak=None)[0] == 1.0


def test_weighted_probability_is_weight_share_and_u_is_weighted_mean(weighted) -> None:
    # 계획일 1/1: 같은 날짜(무게 1) 두 날과 30일 떨어진 날(무게 e^-1) 하나
    days = [_day("2026-01-01", -0.8), _day("2025-01-01", 0.2), _day("2026-01-31", 0.3),
            _day("2025-12-31", 0.9), _day("2026-01-02", -0.2)]
    weighted(days)
    w = np.array([1.0, 1.0, np.exp(-1.0), np.exp(-(1 / 30) ** 2), np.exp(-(1 / 30) ** 2)])
    gen = scenarios.generate(ScenarioRequest(base=_base(date(2027, 1, 1))))
    assert gen.generator == "v4" and gen.v4_probability == "weighted"
    probs = [s.probability for s in gen.scenarios]
    assert probs == pytest.approx([w[0], w[4], w[1] + w[2], w[3]] / w.sum())
    u_mid = (0.2 * w[1] + 0.3 * w[2]) / (w[1] + w[2])
    assert gen.scenarios[2].scenario_id == scenarios.u_id(u_mid)
    assert gen.n_eff == pytest.approx(w.sum() ** 2 / (w ** 2).sum())


def test_low_n_eff_warns(weighted) -> None:
    weighted([_day("2026-01-01", u) for u in (-0.8, -0.2, 0.2, 0.9)])
    gen = scenarios.generate(ScenarioRequest(base=_base(date(2026, 1, 1))))
    assert gen.n_eff == pytest.approx(4.0)
    assert "n_eff" in gen.generator_note
    check = next(c for c in gen.checks if c.name.startswith("유효 표본 수"))
    assert not check.ok and check.detail.startswith("4.0")


def test_bin_without_weight_stops(weighted) -> None:
    """칸에 날이 없으면 (무게 합 0) 시나리오가 10개보다 적어지므로 멈춘다."""
    weighted([_day("2026-01-01", u) for u in (-0.8, -0.2, 0.2)])  # 위 칸 [0.5, ∞) 이 빈다
    with pytest.raises(ValueError, match="빈 칸"):
        scenarios.generate(ScenarioRequest(base=_base(date(2026, 1, 1))))


def test_temperature_term_needs_plan_day_temperature(weighted) -> None:
    days = [_day("2026-01-01", u, temp=t) for u, t in ((-0.8, 0.0), (-0.2, 5.0), (0.2, 10.0),
                                                         (0.9, 15.0))]
    weighted(days, s_temp=3.0)
    gen = scenarios.generate(ScenarioRequest(base=_base(date(2026, 1, 1), temp=0.0)))
    assert gen.scenarios[0].probability > 0.9  # 기온 0℃ 인 날만 크게 센다
    # 계획일 기온이 없으면 (관측 기상 폴백) 기온 항을 빼고 알린다
    gen = scenarios.generate(ScenarioRequest(base=_base(date(2026, 1, 1))))
    assert [s.probability for s in gen.scenarios] == pytest.approx([0.25] * 4)
    assert "기온" in gen.generator_note


def test_peak_term_uses_predicted_peak(weighted) -> None:
    days = [_day("2026-01-01", u, peak=p) for u, p in ((-0.8, 60000.0), (-0.2, 70000.0),
                                                         (0.2, 80000.0), (0.9, 90000.0))]
    weighted(days, s_peak=4000.0)
    base = _base(date(2026, 1, 1)).model_copy(update={"demand_mw": [90000.0] * H})
    gen = scenarios.generate(ScenarioRequest(base=base))
    assert gen.scenarios[-1].probability > 0.9


def test_weighted_without_plan_day_falls_back_to_uniform(weighted) -> None:
    """계획일을 모르면 (start 없음) 시기 거리를 잴 수 없어 균등 확률로 하고 알린다."""
    days = [_day("2026-01-01", u) for u in (-0.8, -0.2, 0.2, 0.9)]
    weighted(days)
    table = scenarios.CFG["v4_table"]
    table["bins"] = scenarios.uniform_bins(days, EDGES)
    gen = scenarios.generate(ScenarioRequest(base=FORECAST_BASE))
    assert gen.v4_probability == "uniform" and "계획일" in gen.generator_note
    assert [s.probability for s in gen.scenarios] == pytest.approx([0.25] * 4)


def test_endpoint_empty_bin_is_422(weighted) -> None:
    """빈 칸으로 멈추면 API 는 422 와 이유를 돌려준다 (서버 오류 500 이 아니라)."""
    from fastapi.testclient import TestClient

    weighted([_day("2026-01-01", u) for u in (-0.8, -0.2, 0.2)])
    client = TestClient(_load("main").app)
    body = {"base": _base(date(2026, 1, 1)).model_dump(mode="json")}
    res = client.post("/api/v1/scenarios", json=body)
    assert res.status_code == 422 and "빈 칸" in res.json()["detail"]
    res = client.post("/api/v1/dispatch/stochastic", json=body)
    assert res.status_code == 422 and "빈 칸" in res.json()["detail"]


def test_repo_config_uses_weighted_time_only() -> None:
    cfg = scenarios.load_generator_config()
    assert cfg["v4_probability"] == "weighted"
    assert cfg["v4_weight_s_day"] == 30.0
    assert cfg["v4_weight_s_temp"] is None and cfg["v4_weight_s_peak"] is None
    assert cfg["check_min_n_eff"] == 30
