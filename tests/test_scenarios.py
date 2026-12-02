"""시나리오 생성기(dispatch_api/scenarios.py) 단위 테스트 + POST /api/v1/scenarios."""

import importlib.util
import sys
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


@pytest.fixture(scope="module")
def v4():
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


def test_same_input_same_result() -> None:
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
    assert set(body) == {"horizon_h", "generator", "generator_note", "base", "scenarios", "checks"}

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
