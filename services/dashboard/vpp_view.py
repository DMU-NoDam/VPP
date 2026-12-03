"""한눈에 보기 탭 데이터 — MILP 급전 계획을 3D 화면이 쓰는 값(view model) 하나로 묶는다.

설계: docs/superpowers/specs/2026-11-27-vpp-3d-overview-design.md
    화면의 게이지·알람·위기 시나리오는 전부 MILP 계획 기준이다 (5.1). 예비율은 hours.reserve_pct
    (켜 둔 발전기 여유 용량 ÷ 순수요)라 통합 관제의 실측 예비율과 정의가 다르다.

슬라이더·위기 버튼을 눌러도 페이지를 다시 그리지 않게 24시간 × 위기 3종을 미리 계산해 넘긴다.
"""

from __future__ import annotations

import math

import pandas as pd

import logic

# (화면 코드, 이름, MILP 연료 코드들). 태양광·풍력·ESS 는 generators.yaml 에 유닛이 없어 따로 다룬다
GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("nuclear", "원자력", ("nuclear",)),
    ("coal", "석탄", ("bituminous_coal", "anthracite")),
    ("lng", "LNG", ("lng",)),
    ("hydro", "수력", ("hydro",)),
)
FUEL_NAME = {"nuclear": "원자력", "bituminous_coal": "유연탄", "anthracite": "무연탄",
             "lng": "LNG", "hydro": "수력"}
RENEWABLE_STEP = "재생(태양광·풍력)"


def plan_crisis(net_mw: float, load_mw: float, reserve_pct: float, solar_mw: float,
                wind_mw: float, sc: logic.CrisisScenario) -> dict:
    """계획 한 시각에 위기 시나리오를 적용한 {수요, 공급 능력, 예비율}. spec 5.1.

    dispatch_api 의 예비율 분모는 발전기 부하(순수요 - 차단 - ESS 순출력)라 가용 용량은
    부하 x (1 + 예비율) 로 되돌린다. 폭염은 총수요(순수요 + 태양광 + 풍력)가 늘고, 태양광이 줄면
    발전기가 채워야 할 몫이 는다 — 둘 다 순수요와 발전기 부하에 같은 양을 더한다. 탈락은 가용
    용량에서 바로 뺀다. 부하가 0 이하이면 예비율은 None.
    """
    cap = load_mw * (1 + reserve_pct / 100) + sc.capacity_delta_mw
    extra = ((sc.demand_mult - 1) * (net_mw + solar_mw + wind_mw)
             + (1 - sc.solar_mult) * solar_mw)
    load = load_mw + extra
    pct = (cap - load) / load * 100 if load > 0 else None
    return {"demand_mw": net_mw + extra, "cap_mw": cap, "load_mw": load, "reserve_pct": pct}


def crisis_effects(settings: logic.Settings) -> list[dict]:
    """위기 시나리오별 3D 연출 종류와 값. 이름이 아니라 설정 값으로 고른다.

    용량이 빠지면 "outage"(발전소 탈락), 태양광이 줄면 "ramp"(램프다운), 수요가 늘면 "heat"(폭염).
    """
    out = []
    for sc in settings.crisis:
        kind = ("outage" if sc.capacity_delta_mw < 0 else "ramp" if sc.solar_mult < 1
                else "heat" if sc.demand_mult > 1 else "other")
        out.append({"kind": kind, "demand_mult": sc.demand_mult,
                    "capacity_delta_mw": sc.capacity_delta_mw, "solar_mult": sc.solar_mult})
    return out


def _num(v: object) -> float | None:
    """숫자 → float. nan·None·숫자가 아닌 값(collector 결측 "None" 등) → None (JSON 에 NaN 금지)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def _level(settings: logic.Settings, reserve_pct: float | None) -> str:
    """알람 단계 css ("ok" | "warn" | "critical"). 값이 없으면 "none"."""
    return "none" if reserve_pct is None else logic.reserve_status(settings, reserve_pct)[1]


def _renewables(milp: dict, renew: pd.DataFrame
                ) -> tuple[list[float | None], list[float | None], bool]:
    """계획 시각별 태양광·풍력 예측. 예측이 없는 시각은 None ("예측 없음"), 하나라도 있으면 True.

    예측은 dispatch_api GET /dispatch/base (계획과 같은 기준 예측) 라 보통 모든 시각이 겹친다.
    캐시가 시(時)를 넘겨 갈리면 일부만 겹칠 수 있다. 없는 시각을 0 으로 채우면 "출력 0" 으로
    읽히므로 비워 둔다.
    """
    n = len(milp["timestamps"])
    if renew.empty:
        return [None] * n, [None] * n, False
    plan_ts = [ts.tz_localize(None) if ts.tzinfo else ts for ts in milp["timestamps"]]
    by_ts = renew.set_index("ts")
    hit = [ts in by_ts.index for ts in plan_ts]
    solar = [float(by_ts.at[ts, "solar_mw"]) if ok else None for ts, ok in zip(plan_ts, hit)]
    wind = [float(by_ts.at[ts, "wind_mw"]) if ok else None for ts, ok in zip(plan_ts, hit)]
    return solar, wind, any(hit)


def _groups(milp: dict, specs: dict[str, tuple[str, float]]) -> list[dict]:
    """발전원별 시간별 켜진 기수·출력 합. generators.yaml 에 없는 유닛은 버린다."""
    n = len(milp["timestamps"])
    start = milp["timestamps"][0]
    rank = {fuel: i + 1 for i, fuel in enumerate(milp["fuel_order"])}
    out = []
    for code, name, fuels in GROUPS:
        on, mw = [0] * n, [0.0] * n
        for u in milp["units"]:
            spec = specs.get(u["unit_id"])
            if spec is None or spec[0] not in fuels:
                continue
            h = round((pd.Timestamp(u["timestamp"]) - start) / pd.Timedelta(hours=1))
            if 0 <= h < n:
                on[h] += bool(u["on"])
                mw[h] += float(u["p_mw"])
        out.append({
            "code": code, "name": name,
            "units_total": sum(1 for f, _ in specs.values() if f in fuels),
            "capacity_mw": sum(p for f, p in specs.values() if f in fuels),
            "ranks": {f: rank[f] for f in fuels if f in rank},
            "on": on, "mw": mw,
        })
    return out


def _fuel_mw(milp: dict, specs: dict[str, tuple[str, float]]) -> dict[str, list[float]]:
    """MILP 연료 코드별 시각 출력 합 (Merit Order 확대 화면 — 유연탄·무연탄을 따로 보려고)."""
    n = len(milp["timestamps"])
    start = milp["timestamps"][0]
    out: dict[str, list[float]] = {f: [0.0] * n for f in milp["fuel_order"]}
    for u in milp["units"]:
        spec = specs.get(u["unit_id"])
        if spec is None:
            continue
        h = round((pd.Timestamp(u["timestamp"]) - start) / pd.Timedelta(hours=1))
        if 0 <= h < n:
            out.setdefault(spec[0], [0.0] * n)[h] += float(u["p_mw"])
    return out


def _marginal(fuel_mw: dict[str, list[float]], fuel_order: list[str], h: int) -> str | None:
    """그 시각 MILP 가 실제로 돌린 연료 중 가장 비싼 것 = 지금 가격을 정하는 발전원."""
    return next((f for f in reversed(fuel_order) if fuel_mw.get(f, [0.0] * (h + 1))[h] > 0), None)


def _trip_default(groups: list[dict], h: int) -> str | None:
    """발전소 탈락의 기본 대상: 그 시각 출력이 가장 큰 가동 중 발전원 코드 (없으면 None).

    과제는 "1,400MW 탈락" 만 정하고 발전소는 정하지 않는다. 화면에서 발전소를 클릭해 바꿀 수 있다.
    태양광·풍력·ESS 는 한 번에 1,400MW 가 고장 나는 설비가 아니라 후보에서 뺀다 (GROUPS 만 본다).
    """
    running = [(g["mw"][h], g["code"]) for g in groups if g["on"][h] > 0 and g["mw"][h] > 0]
    return max(running)[1] if running else None


def _merit(milp: dict, settings: logic.Settings) -> list[dict]:
    """켜지는 순서 계단. 맨 앞은 연료비 0 인 재생(태양광·풍력), 그다음 MILP merit_order 순."""
    renew_mw = sum(f.capacity_mw for f in settings.fleet if f.code in ("solar", "wind"))
    steps = [{"fuel": "renew", "name": RENEWABLE_STEP, "capacity_mw": renew_mw,
              "cost_krw_per_mwh": 0.0}]
    steps += [{"fuel": m["fuel"], "name": FUEL_NAME.get(m["fuel"], m["fuel"]),
               "capacity_mw": _num(m["capacity_mw"]),
               "cost_krw_per_mwh": _num(m["fuel_cost_krw_per_mwh"])} for m in milp["merit"]]
    return steps


def _realtime(rt: dict | None, settings: logic.Settings,
              trend: list[dict] | None = None) -> dict | None:
    """collector 실측 수급 한 시각 (과제 10번 "실시간 수급 게이지"). 통합 관제와 같은 값.

    trend = 최근 실측 예비율 추이 (logic.supply_trend) — 확대 화면용.
    """
    if rt is None:
        return None
    reserve = _num(rt["reserve_pct"])
    return {"time": f"{pd.Timestamp(rt['ts']):%m/%d %H:%M}", "demand_mw": _num(rt["demand_mw"]),
            "supply_mw": _num(rt["supply_mw"]), "reserve_pct": reserve,
            "level": _level(settings, reserve), "trend": list(trend or [])}


def _ess_plan(peak: dict | None, settings: logic.Settings) -> dict | None:
    """ESS 충·방전 스케줄과 피크 감소 (peak_shaving 계획. 통합 관제 ESS 카드와 같은 호출)."""
    if peak is None or not peak.get("ess"):
        return None
    ess = peak["ess"]
    cut = _num(ess["peak_reduction_pct"])
    return {"day": f"{peak['day']:%m/%d}", "ess_mw": [_num(v) for v in peak["ess_mw"]],
            "soc_pct": [_num(v) for v in ess.get("soc_pct") or []],
            "before_mw": _num(ess["peak_before_mw"]), "after_mw": _num(ess["peak_after_mw"]),
            "cut_pct": cut,
            "ok": cut is not None and logic.meets(settings, "ess_peak_cut_pct", cut)}


def _optimization(milp: dict, vss: dict | None, settings: logic.Settings) -> dict:
    """최적화 결과: MILP 비용·절감률·응답·제약 충족 + Two-Stage VSS (실제 계산 결과일 때만)."""
    vss_pct = _num(vss["vss_pct"]) if vss else None
    return {
        "milp_cost_won": milp["milp_cost_won"], "rule_cost_won": milp["rule_cost_won"],
        "saving_pct": milp["saving_pct"],
        "saving_ok": logic.meets(settings, "milp_saving_pct", milp["saving_pct"]),
        "latency_s": milp["latency_s"],
        "latency_ok": logic.meets(settings, "milp_latency_s", milp["latency_s"]),
        "constraints": [{"name": k, "ok": v} for k, v in milp["constraints"].items()],
        "vss_pct": vss_pct,
        "vss_ok": vss_pct is not None and logic.meets(settings, "vss_pct", vss_pct),
        "n_scenarios": vss.get("n_scenarios") if vss else None,
        # VSS = (EEV − RP) ÷ EEV 를 확대 화면에서 실제 값으로 보여 주려고
        "eev_won": _num(vss.get("eev_won")) if vss else None,
        "rp_won": _num(vss.get("rp_won")) if vss else None,
    }


def build_view(milp: dict | None, renew: pd.DataFrame, specs: dict[str, tuple[str, float]],
               settings: logic.Settings, smp: float | None, now_hour: int, *,
               realtime: dict | None = None, peak: dict | None = None,
               vss: dict | None = None, trend: list[dict] | None = None,
               co2: dict[str, float] | None = None) -> dict:
    """화면 값 하나 (계약은 plan Task 2). milp 가 None 이면 "no_plan" 만.

    realtime(collector 실측 수급) · peak(peak_shaving 계획) · vss(Two-Stage 실제 결과) 는 과제가
    요구하는 나머지 화면용이다. 없으면 None 으로 두고 화면이 "응답 없음" 을 보여 준다.
    trend(실측 예비율 추이) · co2(연료별 배출계수 tCO2/MWh) 는 카드 확대 화면용이다.
    """
    names = [sc.name for sc in settings.crisis]
    if milp is None:
        return {"status": "no_plan", "now_hour": now_hour, "crisis_names": names,
                "crisis_effects": crisis_effects(settings),
                "realtime": _realtime(realtime, settings, trend)}
    solar, wind, has_renew = _renewables(milp, renew)
    soc = milp["ess_soc_pct"]
    groups = _groups(milp, specs)
    fuel_mw = _fuel_mw(milp, specs)
    hours = []
    for h in range(len(milp["timestamps"])):
        net, reserve = milp["demand_mw"][h], _num(milp["reserve_pct"][h])
        load = net - milp["shed_mw"][h] - milp["ess_mw"][h]  # dispatch_api 예비율의 분모
        crisis = []
        for sc in settings.crisis:
            c = ({"demand_mw": None, "cap_mw": None, "load_mw": None, "reserve_pct": None}
                 if reserve is None
                 else plan_crisis(net, load, reserve, solar[h] or 0.0, wind[h] or 0.0, sc))
            crisis.append({**c, "level": _level(settings, c["reserve_pct"])})
        hours.append({
            "demand_mw": net, "supply_mw": _num(milp["supply_mw"][h]),
            "cap_mw": None if reserve is None else load * (1 + reserve / 100), "load_mw": load,
            "reserve_pct": reserve, "level": _level(settings, reserve),
            "ess_mw": milp["ess_mw"][h], "soc_pct": _num(soc[h]) if soc else None,
            "co2_t": _num(milp["co2_t"][h]), "solar_mw": solar[h], "wind_mw": wind[h],
            "crisis": crisis, "trip_default": _trip_default(groups, h),
            "marginal": _marginal(fuel_mw, milp["fuel_order"], h),
        })
    return {
        "status": "ok", "plan_day": f"{milp['day']:%m/%d}",
        "now_hour": min(now_hour, len(hours) - 1), "demand_source": milp["demand_source"],
        "saving_pct": milp["saving_pct"], "smp": _num(smp), "renewables": has_renew,
        "crisis_names": names, "crisis_effects": crisis_effects(settings), "hours": hours,
        "groups": groups, "merit": _merit(milp, settings), "fuel_mw": fuel_mw,
        "co2_factor": dict(co2 or {}),
        # 3D 배터리 막대(출력 / 설비)의 분모. 태양광·풍력은 generators.yaml 에 없어 fleet 설비
        "renew_capacity_mw": {f.code: f.capacity_mw for f in settings.fleet
                              if f.code in ("solar", "wind")},
        "ess_power_mw": settings.ess.power_mw,
        "realtime": _realtime(realtime, settings, trend),
        "optimization": _optimization(milp, vss, settings),
        "ess_plan": _ess_plan(peak, settings),
        "targets": dict(settings.targets),
    }
