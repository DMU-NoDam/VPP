"""불확실성 시나리오 생성기 (docs/formulation.md 7절).

forecast_api 의 Day-ahead 예측에서 출발해 수요만 정해진 폭으로 흔든다. 무작위 표본·축약은 없다.

    수요 x (1 + p / 100),  p = ±demand_step_pct x k,  k = 1..demand_steps

시나리오는 2 x demand_steps 개 (기본 ±2·4·6·8·10% → 10개), 확률은 모두 같다. 태양광·풍력은
예측 그대로다 — 켜고 끄는 대상이 아니라 수요에서 빼는 공급이다. 재생 예측이 빗나가는 경우는
다루지 않는다.

모든 숫자 파라미터는 config/stochastic.yaml 의 scenario_generator 블록에서 읽는다
(모듈을 불러올 때 한 번).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from shared.schemas import (
    ScenarioCheck,
    ScenarioDetail,
    ScenarioProfile,
    ScenarioRequest,
    ScenarioSetResponse,
)
from units import cfg_value, read_stochastic_yaml

# ScenarioRequest 필드 → (config 키, unit, 형). 요청에서 비운(None) 필드를 이 값으로 채운다
REQUEST_FIELDS = {
    "demand_steps": ("demand_steps", "count", int),
    "demand_step_pct": ("demand_step_pct", "%", float),
}


def load_generator_config(path: Path | None = None) -> dict[str, Any]:
    """scenario_generator 블록 (단위 확인 후 value 만)."""
    raw = read_stochastic_yaml(path)["scenario_generator"]
    cfg: dict[str, Any] = {
        field: cast(cfg_value(raw[key], unit))
        for field, (key, unit, cast) in REQUEST_FIELDS.items()
    }
    for key, unit, cast in [
        ("solar_capacity", "MW", float), ("wind_capacity", "MW", float),
        ("check_min_scenarios", "count", int), ("check_prob_sum_tol", "-", float),
        ("check_demand_bias", "%", float),
    ]:
        cfg[key] = cast(cfg_value(raw[key], unit))
    cfg["base_profile"] = ScenarioProfile(**cfg_value(raw["base_profile"], "MW"), source="config")
    return cfg


CFG = load_generator_config()

# forecast_api 를 쓸 수 없을 때의 기준 예측 (MW, 구간 없음).
# 기준일·출처는 config 의 base_profile.source.
# forecast_api 예측은 forecast_client.resolve_base 가 받아 요청의 base 로 넣는다.
DEFAULT_BASE: ScenarioProfile = CFG["base_profile"]


def with_defaults(req: ScenarioRequest) -> ScenarioRequest:
    """요청에서 비운(None) 필드를 config 기본값으로 채운다."""
    missing = {f: CFG[f] for f in REQUEST_FIELDS if getattr(req, f) is None}
    return req.model_copy(update=missing) if missing else req


def levels(req: ScenarioRequest) -> list[float]:
    """수요 변화율 (%) 목록, 낮은 쪽부터. 기본 [-10, -8, ..., -2, +2, ..., +10]."""
    req = with_defaults(req)
    up = [round(k * req.demand_step_pct, 6) for k in range(1, req.demand_steps + 1)]
    return [-p for p in reversed(up)] + up


def scenario_id(pct: float) -> str:
    """수요 변화율 → id. +4 → "D+04", -10 → "D-10", 2.5 → "D+2.5"."""
    return f"D{pct:+03g}"


# ── 검증 ─────────────────────────────────────────────────────────────────────


def checks(base: ScenarioProfile, scenarios: list[ScenarioDetail]) -> list[ScenarioCheck]:
    """생성 결과가 설계 의도대로인지 확인한다 (formulation.md 7.4)."""
    pred = np.asarray(base.demand_mw, dtype=float)
    prob = np.array([sc.probability for sc in scenarios])
    demand = np.array([sc.demand_mw for sc in scenarios])
    expected = prob @ demand
    bias = abs(float((expected.sum() - pred.sum()) / pred.sum() * 100)) if pred.sum() else 0.0
    # 0 에서 자르기 전 수요. 폭이 100% 를 넘으면 음수가 된다
    raw = np.array([pred * (1 + sc.demand_dev_pct / 100) for sc in scenarios])
    min_n, bias_max = CFG["check_min_scenarios"], CFG["check_demand_bias"]
    return [
        ScenarioCheck(name=f"시나리오 수 ≥ {min_n}", ok=len(scenarios) >= min_n,
                      detail=f"{len(scenarios)}개"),
        ScenarioCheck(name="확률 합 = 1", ok=abs(prob.sum() - 1) < CFG["check_prob_sum_tol"],
                      detail=f"{prob.sum():.6f}"),
        ScenarioCheck(name=f"기대 수요 편향 ≤ {bias_max:g}%", ok=bias <= bias_max,
                      detail=f"확률 가중 평균 vs 기준 예측 {bias:.2f}%"),
        ScenarioCheck(name="물리 범위", ok=bool((raw >= 0).all()),
                      detail=f"수요 ≥ 0. 0 에서 자른 값 {int((raw < 0).sum())}개"),
    ]


# ── 진입점 ───────────────────────────────────────────────────────────────────


def generate(req: ScenarioRequest) -> ScenarioSetResponse:
    """기준 예측의 수요를 단계별로 흔든 시나리오 집합. 같은 입력이면 같은 결과."""
    req = with_defaults(req)
    base = req.base or DEFAULT_BASE
    demand = np.asarray(base.demand_mw, dtype=float)
    solar = np.asarray(base.solar_mw, dtype=float)
    wind = np.asarray(base.wind_mw, dtype=float)
    pcts = levels(req)

    scenarios = []
    for pct in pcts:
        d = np.maximum(demand * (1 + pct / 100), 0.0)
        scenarios.append(ScenarioDetail(
            scenario_id=scenario_id(pct),
            probability=1 / len(pcts),
            demand_mw=d.tolist(), solar_mw=solar.tolist(), wind_mw=wind.tolist(),
            label=f"수요 {pct:+g}%",
            peak_net_load_mw=float((d - solar - wind).max()),
            demand_dev_pct=pct, solar_dev_pct=0.0, wind_dev_pct=0.0,
        ))

    return ScenarioSetResponse(
        horizon_h=len(demand), base=base, scenarios=scenarios, checks=checks(base, scenarios),
    )
