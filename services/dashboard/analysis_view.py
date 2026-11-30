"""분석 페이지 데이터 — 탄소·ESS 기간 분석 (과제 모듈 3).

설계: docs/superpowers/specs/2026-11-30-forecast-data-page-design.md
목업은 쓰지 않는다. 받을 수 없으면 status "none" 과 이유를 넘기고 화면은 그 이유를 쓴다.
"""

from __future__ import annotations

import math

import pandas as pd

import logic
from logic import Settings


def _num(v: object) -> float | None:
    """숫자 → JSON 값 (없거나 NaN 이면 null)."""
    if v is None:
        return None
    v = float(v)
    return None if math.isnan(v) else v


def _nums(values: list | None) -> list[float | None]:
    return [_num(v) for v in values or []]


def build_period(
    settings: Settings,
    label: str,
    ts: list[pd.Timestamp],
    with_ess: dict | None,
    without_ess: dict | None,
    reason: str = "",
    names: dict[str, str] | None = None,
) -> dict:
    """탄소·ESS 기간 분석 (과제 모듈 3: 분석 기간 → 시간대별 탄소, ESS 충·방전, 피크 감소).

    with_ess = 그 기간 실측 순수요를 peak_shaving 으로 다시 푼 MILP 계획 (logic.parse_milp),
    without_ess = 같은 수요를 ESS 없이 푼 계획. 탄소와 ESS 가 같은 계획에서 나온다.
    둘 중 하나라도 없으면 status "none" 과 reason.

    비용·탄소 Trade-off (cost_*: ESS 있음·없음 총비용, cost_diff_won 음수 = ESS 로 아낀 돈) 와
    발전원별 탄소 기여 (by_fuel: ESS 있음 계획, 배출 큰 순, names 로 한글 이름) 도 같이 넣는다.
    """
    if with_ess is None or without_ess is None:
        return {"status": "none", "label": label, "reason": reason}
    ess = with_ess.get("ess") or {}
    cut = _num(ess.get("peak_reduction_pct"))
    total_with, total_without = with_ess["carbon_ton"], without_ess["carbon_ton"]
    by_fuel = sorted(with_ess.get("carbon_by_fuel_ton", {}).items(), key=lambda kv: -kv[1])
    fuel_total = sum(v for _, v in by_fuel)
    return {
        "status": "ok", "label": label,
        "ts": [pd.Timestamp(t).isoformat() for t in ts],
        "co2_with": _nums(with_ess["carbon_hourly_ton"]),
        "co2_without": _nums(without_ess["carbon_hourly_ton"]),
        "total_with": total_with, "total_without": total_without,
        "diff_pct": (total_with - total_without) / total_without * 100 if total_without else None,
        "ess_mw": _nums(with_ess["ess_mw"]), "soc_pct": _nums(ess.get("soc_pct")),
        "before_mw": _num(ess.get("peak_before_mw")),
        "after_mw": _num(ess.get("peak_after_mw")),
        "cut_pct": cut, "target": logic.target_text(settings, "ess_peak_cut_pct"),
        "ok": None if cut is None else logic.meets(settings, "ess_peak_cut_pct", cut),
        "cost_with": with_ess["milp_cost_won"], "cost_without": without_ess["milp_cost_won"],
        "cost_diff_won": with_ess["milp_cost_won"] - without_ess["milp_cost_won"],
        "by_fuel": [{"name": (names or {}).get(f, f), "ton": v,
                     "share_pct": v / fuel_total * 100 if fuel_total else 0.0} for f, v in by_fuel],
    }
