"""발전원 조합별 VSS (대시보드 Two-Stage 탭, formulation.md 8.2).

"내일 어떤 발전원을 켜 둘 수 있느냐에 따라 VSS 가 오르는지 내리는지"를 본다. Two-Stage 모델은 API
기본값 그대로 두고, 쓸 발전원 조합만 바꾼다. 시나리오는 API 와 같은 생성기·기본값 (v4) 이고,
10개 시나리오를 모든 조합에 똑같이 넣어 VSS 차이가 발전원 구성에서만 나게 한다.

발전원 조합: 원자력 / 석탄(유연탄 + 무연탄) / LNG / 수력 의 공집합 뺀 15개.
첫 번째(전체)가 기준이다.

precompute.py 가 계획일이 바뀔 때마다 백그라운드로 계산해 GET /dispatch/stochastic/mix/latest 로
내주고, scripts/measure_vss_mix.py 는 같은 함수로 특정 계획일을 잰다. 조합당 20초 안팎이라 15개에
5분쯤 걸린다 (WS 포함).
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable
from datetime import datetime

import scenarios
import stochastic
import units
from shared.schemas import (
    Scenario,
    ScenarioProfile,
    ScenarioRequest,
    ScenarioSetResponse,
    SolverOptions,
    UnitHour,
)

# 그룹 이름 → generators.yaml 의 fuel. 무연탄은 400MW 라 따로 두면 조합만 늘어 석탄에 묶는다
GROUPS: dict[str, tuple[str, ...]] = {
    "원자력": ("nuclear",),
    "석탄": ("bituminous_coal", "anthracite"),
    "LNG": ("lng",),
    "수력": ("hydro",),
}

Log = Callable[[str], None]


# ── 시나리오 ─────────────────────────────────────────────────────────────────


def scenario_set(base: ScenarioProfile, log: Log = print) -> ScenarioSetResponse:
    """API 생성기 기본값의 시나리오 집합 (수요만 흔든 10개, 낮은 쪽부터).

    생성기가 경고(generator_note — v3 폴백, 확률표와 기상 조건 불일치)를 내면 log 로 남긴다.
    """
    gen = scenarios.generate(ScenarioRequest(base=base))
    if gen.generator_note:
        log(f"경고 (시나리오 생성기 {gen.generator}): {gen.generator_note}")
    return gen


# ── 발전원 조합 ──────────────────────────────────────────────────────────────


def combos() -> list[tuple[str, ...]]:
    """그룹 조합 15개. 큰 조합부터 — 첫 번째(4개 전체)가 기준이다."""
    names = tuple(GROUPS)
    return [c for size in range(len(names), 0, -1) for c in itertools.combinations(names, size)]


def unit_ids(combo: tuple[str, ...], fuel_of: dict[str, str]) -> list[str]:
    """조합에 든 그룹의 유닛 id (generators.yaml 순서)."""
    fuels = {f for g in combo for f in GROUPS[g]}
    return [uid for uid, fuel in fuel_of.items() if fuel in fuels]


def group_capacity(all_units: list, renewable_caps: dict[str, float]) -> dict[str, float]:
    """발전원별 설비용량 (MW). 대시보드가 발전원 옆 배터리(출력 / 설비)를 그릴 때 쓴다."""
    out = {g: sum(u.p_max_mw for u in all_units if u.fuel in fuels) for g, fuels in GROUPS.items()}
    return {**out, **renewable_caps}


def renewable_caps() -> dict[str, float]:
    """태양광·풍력 설비용량 (stochastic.yaml scenario_generator)."""
    return {"태양광": scenarios.CFG["solar_capacity"], "풍력": scenarios.CFG["wind_capacity"]}


def is_short(capacity_mw: float, peak_net_mw: float) -> bool:
    """설비 합 < 시나리오 최대 순수요. 이때 VSS 는 공급 부족 페널티로 채워져 비교 의미가 없다."""
    return capacity_mw < peak_net_mw


def group_plan(first_stage: list[UnitHour], fuel_of: dict[str, str],
               horizon_h: int) -> dict[str, dict]:
    """전날 계획을 그룹별 시간 배열로: 켠 유닛 수와 계획 출력(시나리오 출력의 기대값, MW)."""
    group_of = {fuel: g for g, fuels in GROUPS.items() for fuel in fuels}
    start = min(u.timestamp for u in first_stage) if first_stage else None
    plan = {g: {"units": 0, "on": [0] * horizon_h, "mw": [0.0] * horizon_h} for g in GROUPS}
    seen = set()
    for u in first_stage:
        g = group_of[fuel_of[u.unit_id]]
        t = int((u.timestamp - start).total_seconds() // 3600)
        if u.unit_id not in seen:
            seen.add(u.unit_id)
            plan[g]["units"] += 1
        plan[g]["on"][t] += int(u.on)
        plan[g]["mw"][t] += u.p_mw
    return plan


# ── 정리 ─────────────────────────────────────────────────────────────────────


def summarize(rows: list[dict]) -> list[dict]:
    """각 행에 기준(전체) 대비 VSS 차이 delta (%p) 를 붙인다. 기준을 못 풀었으면 None."""
    full = combos()[0]
    base = next((r for r in rows if tuple(r["combo"]) == full and r["status"] != "failed"), None)
    out = []
    for r in rows:
        ok = base is not None and r["status"] != "failed" and r["vss_pct"] is not None
        out.append({**r, "delta": r["vss_pct"] - base["vss_pct"] if ok else None})
    return out


def extremes(rows: list[dict]) -> tuple[dict | None, dict | None, list[dict]]:
    """(VSS 가장 높은 조합, 가장 낮은 조합, 제외한 조합).

    높은·낮은 조합은 공급이 정상인 조합 중 (기준 포함), 제외는 공급 부족·풀이 실패.

    대시보드 결과 요약 (vss_mix.extremes) 과 같은 기준이다.
    """
    excluded = [r for r in rows if r["short"] or r["status"] == "failed" or r["vss_pct"] is None]
    ok = sorted((r for r in rows if r not in excluded), key=lambda r: r["vss_pct"], reverse=True)
    return (ok[0] if ok else None), (ok[-1] if ok else None), excluded


# ── 계산 ─────────────────────────────────────────────────────────────────────


def solve_combo(combo: tuple[str, ...], all_units: list, picked: list[Scenario],
                start: datetime, peak_net: float, opts: SolverOptions) -> dict:
    """조합 하나를 RP·EV·EEV·WS 로 푼 결과 행. 못 풀면 status="failed", error 에 이유."""
    fuel_of = {u.id: u.fuel for u in all_units}
    ids = unit_ids(combo, fuel_of)
    chosen = [u for u in all_units if u.id in ids]
    capacity = sum(u.p_max_mw for u in chosen)
    row = {"combo": combo, "capacity_mw": capacity, "short": is_short(capacity, peak_net),
           "status": "failed", "vss_pct": None, "bound_pct": None, "shed_mwh": None,
           "rp_won": None, "eev_won": None, "ws_won": None, "cost": None,
           "plan": None, "scenarios": None, "error": None}
    d = stochastic.load_request_defaults()
    t0 = time.perf_counter()
    try:
        r = stochastic.run(chosen, picked, stochastic.load_params(), start,
                           reserve_ratio=d.reserve_ratio, reserve_mw=d.reserve_mw,
                           shed_penalty=d.shed_penalty_won_per_mwh, opts=opts, compute_ws=True)
        v = r.vss
        row.update(
            status=r.status, vss_pct=v.vss_pct, rp_won=v.rp_won, eev_won=v.eev_won,
            ws_won=v.ws_won,
            # 상한: RP ≥ WS 이므로 VSS = EEV − RP ≤ EEV − WS
            bound_pct=(v.eev_won - v.ws_won) / v.eev_won * 100 if v.ws_won else None,
            shed_mwh=sum(s.shed_mwh * s.probability for s in r.scenarios),
            cost=r.expected_cost.model_dump(),
            plan=group_plan(r.first_stage, fuel_of, r.horizon_h),
            scenarios=[{"id": s.scenario_id, "probability": s.probability,
                        "total_won": s.cost.total_won, "shed_mwh": s.shed_mwh}
                       for s in r.scenarios],
        )
    except RuntimeError as e:  # RP·EV·EEV 중 하나를 못 풀었다
        row["error"] = str(e)
    row["seconds"] = round(time.perf_counter() - t0, 1)
    return row


def measure_base(base: ScenarioProfile, opts: SolverOptions, n_combos: int | None = None,
                 log: Log = print, line: Callable[[dict], str] | None = None) -> dict:
    """기준 예측 하나로 조합 15개 (앞에서 n_combos 개) 를 푼다.

    반환은 대시보드 Two-Stage 탭이 읽는 결과 dict.
    """
    gen = scenario_set(base, log)
    picked = list(gen.scenarios)
    peak_net = max(float(stochastic.net_load(s).max()) for s in picked)
    log(f"계획일 {base.start.date()}, 기준 예측 {base.source} (데이터 {base.issued_at} 까지)")
    all_units = units.load_units()

    rows = []
    for combo in combos()[:n_combos]:
        row = solve_combo(combo, all_units, picked, base.start, peak_net, opts)
        rows.append(row)
        if line is not None:
            log(line(row))

    return {
        "plan_day": base.start.date().isoformat(),
        "generator": gen.generator,
        "generator_note": gen.generator_note,
        "v4_probability": gen.v4_probability,
        "n_eff": gen.n_eff,
        "weather_input": base.weather_input,
        "renewable_model": base.renewable_model,
        "start": base.start.isoformat(),
        "base_issued_at": base.issued_at.isoformat() if base.issued_at else None,
        "groups": {g: list(f) for g, f in GROUPS.items()},
        "group_capacity_mw": group_capacity(all_units, renewable_caps()),
        "base": {"demand_mw": base.demand_mw, "solar_mw": base.solar_mw, "wind_mw": base.wind_mw},
        "scenarios": [{"id": s.scenario_id, "probability": s.probability,
                       "demand_mw": s.demand_mw} for s in picked],
        "rows": rows,
    }
