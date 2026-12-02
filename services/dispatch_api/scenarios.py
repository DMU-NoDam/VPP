"""불확실성 시나리오 생성기 (docs/formulation.md 7절).

forecast_api 의 Day-ahead 예측에서 출발해 수요만 흔든다. 태양광·풍력은 예측 그대로다 — 켜고 끄는
대상이 아니라 수요에서 빼는 공급이다. 재생 예측이 빗나가는 경우는 다루지 않는다. 무작위는 없다.

v4 (기본)  수요_t = 예측_t + u_s x m_t   (m_t = forecast_api 90% 예측구간 반폭)
           u_s 와 확률은 과거 계획일 오차 u_day = mean_t (실제 - 예측) / m_t 를 칸으로 나눈 표
           (config/{v4_table}, scripts/build_scenario_v4.py 가 만든다). 칸마다 시나리오 1개.
           기준 예측에 m_t 가 없으면 (base_profile 폴백) v3 로 폴백한다.
v3         수요_t = 예측_t x (1 + p / 100),  p = ±demand_step_pct x k,  k = 1..demand_steps
           시나리오 2 x demand_steps 개, 확률 균등 (이전 방식).

모든 숫자 파라미터는 config/stochastic.yaml 의 scenario_generator 블록에서 읽는다
(모듈을 불러올 때 한 번).
"""

from __future__ import annotations

import json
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
from units import cfg_value, find_file, read_stochastic_yaml

# ScenarioRequest 필드 → (config 키, unit, 형). 요청에서 비운(None) 필드를 이 값으로 채운다
REQUEST_FIELDS = {
    "generator": ("generator", "-", str),
    "demand_steps": ("demand_steps", "count", int),
    "demand_step_pct": ("demand_step_pct", "%", float),
}
GENERATORS = ("v3", "v4")


def load_v4_table(name: str) -> dict[str, Any]:
    """stochastic.yaml 과 같은 폴더의 v4 확률표 (build_scenario_v4.py 결과)."""
    path = find_file("STOCHASTIC_YAML", "config", "stochastic.yaml").parent / name
    return json.loads(path.read_text(encoding="utf-8"))


def load_generator_config(path: Path | None = None) -> dict[str, Any]:
    """scenario_generator 블록 (단위 확인 후 value 만)."""
    raw = read_stochastic_yaml(path)["scenario_generator"]
    cfg: dict[str, Any] = {
        field: cast(cfg_value(raw[key], unit))
        for field, (key, unit, cast) in REQUEST_FIELDS.items()
    }
    if cfg["generator"] not in GENERATORS:
        raise ValueError(f"scenario_generator.generator 는 {GENERATORS} 중 하나다: "
                         f"{cfg['generator']}")
    for key, unit, cast in [
        ("solar_capacity", "MW", float), ("wind_capacity", "MW", float),
        ("check_min_scenarios", "count", int), ("check_prob_sum_tol", "-", float),
        ("check_demand_bias", "%", float),
    ]:
        cfg[key] = cast(cfg_value(raw[key], unit))
    cfg["v4_table"] = load_v4_table(cfg_value(raw["v4_table"], "-"))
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


def default_count() -> int:
    """config 기본값으로 만들 때의 시나리오 수 (v4 는 칸 수, v3 는 2 x demand_steps)."""
    if CFG["generator"] == "v4":
        return len(CFG["v4_table"]["bins"])
    return len(levels(ScenarioRequest()))


# ── v3: 수요 ±단계 ────────────────────────────────────────────────────────────


def levels(req: ScenarioRequest) -> list[float]:
    """v3 수요 변화율 (%) 목록, 낮은 쪽부터. 기본 [-10, -8, ..., -2, +2, ..., +10]."""
    req = with_defaults(req)
    up = [round(k * req.demand_step_pct, 6) for k in range(1, req.demand_steps + 1)]
    return [-p for p in reversed(up)] + up


def scenario_id(pct: float) -> str:
    """v3 수요 변화율 → id. +4 → "D+04", -10 → "D-10", 2.5 → "D+2.5"."""
    return f"D{pct:+03g}"


def _v3(req: ScenarioRequest, demand: np.ndarray) -> list[tuple[str, str, float, np.ndarray]]:
    """(id, 라벨, 확률, 자르기 전 수요) 목록."""
    pcts = levels(req)
    return [(scenario_id(p), f"수요 {p:+g}%", 1 / len(pcts), demand * (1 + p / 100))
            for p in pcts]


# ── v4: 예측구간 x 과거 오차 분포 ─────────────────────────────────────────────


def u_id(u: float) -> str:
    """v4 u_s → id. +1.16 → "U+1.16", -0.5 → "U-0.50"."""
    return f"U{u:+.2f}"


def u_label(u: float) -> str:
    """v4 u_s → 라벨. +1.16 → "구간 위 끝 +1.16배", -0.49 → "구간 아래 끝 -0.49배"."""
    return f"구간 {'위' if u >= 0 else '아래'} 끝 {u:+.2f}배"


def _v4(demand: np.ndarray, margin: np.ndarray) -> list[tuple[str, str, float, np.ndarray]]:
    """(id, 라벨, 확률, 자르기 전 수요) 목록. 칸 순서 = u 가 낮은 쪽부터."""
    return [(u_id(b["u_s"]), u_label(b["u_s"]), b["probability"], demand + b["u_s"] * margin)
            for b in CFG["v4_table"]["bins"]]


# ── 검증 ─────────────────────────────────────────────────────────────────────


def checks(base: ScenarioProfile, scenarios: list[ScenarioDetail],
           raw: np.ndarray) -> list[ScenarioCheck]:
    """생성 결과가 설계 의도대로인지 확인한다 (formulation.md 7.5). raw = 0 에서 자르기 전 수요."""
    pred = np.asarray(base.demand_mw, dtype=float)
    prob = np.array([sc.probability for sc in scenarios])
    demand = np.array([sc.demand_mw for sc in scenarios])
    expected = prob @ demand
    bias = float((expected.sum() - pred.sum()) / pred.sum() * 100) if pred.sum() else 0.0
    min_n, bias_max = CFG["check_min_scenarios"], CFG["check_demand_bias"]
    return [
        ScenarioCheck(name=f"시나리오 수 ≥ {min_n}", ok=len(scenarios) >= min_n,
                      detail=f"{len(scenarios)}개"),
        ScenarioCheck(name="확률 합 = 1", ok=abs(prob.sum() - 1) < CFG["check_prob_sum_tol"],
                      detail=f"{prob.sum():.6f}"),
        ScenarioCheck(name=f"기대 수요 편향 ≤ {bias_max:g}%", ok=abs(bias) <= bias_max,
                      detail=f"확률 가중 평균 vs 기준 예측 {bias:+.2f}%"),
        ScenarioCheck(name="물리 범위", ok=bool((raw >= 0).all()),
                      detail=f"수요 ≥ 0. 0 에서 자른 값 {int((raw < 0).sum())}개"),
    ]


# ── 진입점 ───────────────────────────────────────────────────────────────────


def generate(req: ScenarioRequest) -> ScenarioSetResponse:
    """기준 예측의 수요를 흔든 시나리오 집합. 같은 입력이면 같은 결과."""
    req = with_defaults(req)
    base = req.base or DEFAULT_BASE
    demand = np.asarray(base.demand_mw, dtype=float)
    solar = np.asarray(base.solar_mw, dtype=float)
    wind = np.asarray(base.wind_mw, dtype=float)

    used, note = req.generator, None
    if used == "v4" and base.demand_margin_mw is None:
        used, note = "v3", "기준 예측에 90% 구간(m_t)이 없어 v3 로 폴백했다"
    if used == "v4":
        rows = _v4(demand, np.asarray(base.demand_margin_mw, dtype=float))
        built = CFG["v4_table"].get("weather_input")
        if base.weather_input and built and base.weather_input != built:
            note = (f"기준 예측의 기상({base.weather_input})과 확률표를 만든 기상({built})이 "
                    "다르다 — 오차 분포가 맞지 않을 수 있다")
    else:
        rows = _v3(req, demand)

    scenarios = []
    for sid, label, prob, raw in rows:
        d = np.maximum(raw, 0.0)
        scenarios.append(ScenarioDetail(
            scenario_id=sid, probability=prob,
            demand_mw=d.tolist(), solar_mw=solar.tolist(), wind_mw=wind.tolist(),
            label=label,
            peak_net_load_mw=float((d - solar - wind).max()),
            demand_dev_pct=float((d.sum() - demand.sum()) / demand.sum() * 100)
            if demand.sum() else 0.0,
            solar_dev_pct=0.0, wind_dev_pct=0.0,
        ))

    return ScenarioSetResponse(
        horizon_h=len(demand), generator=used, generator_note=note, base=base,
        scenarios=scenarios,
        checks=checks(base, scenarios, np.array([r[3] for r in rows])),
    )
