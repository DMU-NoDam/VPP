"""발전원 조합별 VSS 측정 스크립트 (D, 2026-11-25).

계산은 dispatch_api/vss_mix_compute.py 가 한다 (서버의 precompute 가 계획일마다 같은 함수로 계산해
GET /api/v1/dispatch/stochastic/mix/latest 로 내준다). 이 스크립트는 특정 계획일을 손으로 재거나,
서버가 결과를 못 낼 때 대시보드가 대신 읽는 스냅샷(services/dashboard/vss_mix.json)을 만든다.

시나리오는 API 와 같은 생성기·기본값 (formulation.md 7절, 지금 v4). 기준 예측은 계획일의
forecast_api Day-ahead 예측이고, 예측 구간 기상은 config forecast.weather_input (전날 예보).
예보를 못 받아 관측으로
폴백했으면 멈춘다. 계획일: --date 가 없으면 VSS 타일(precompute)과 같은 최신 계획일.
풀이 조건은 config/stochastic.yaml precompute 블록의 mip_gap·mix_time_limit (서버와 같다).

사용법 (레포 루트에서, collector·forecast_api 가 떠 있어야 한다):
    python scripts/measure_vss_mix.py                     # 15 조합, 최신 계획일
    python scripts/measure_vss_mix.py --date 2026-11-03   # 그 계획일
    python scripts/measure_vss_mix.py --combos 1          # 기준(전체)만, 시간 확인용
    python scripts/measure_vss_mix.py --json services/dashboard/vss_mix.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "services" / "dispatch_api"))
sys.path.insert(0, str(REPO_ROOT))

import forecast_client  # noqa: E402
from vss_mix_compute import extremes, measure_base  # noqa: E402

import precompute  # noqa: E402
from shared.schemas import ScenarioProfile, SolverOptions  # noqa: E402


def base_forecast(plan_day: date | None) -> ScenarioProfile:
    """계획일의 Day-ahead 기준 예측. None 이면 최신 계획일 (VSS 타일과 같다).

    그 날짜가 아니면 멈춘다 (config 로 폴백하지 않는다).
    """
    if plan_day is None:
        try:
            return forecast_client.latest_base()
        except forecast_client.ForecastUnavailableError as e:
            raise SystemExit(f"최신 계획일의 기준 예측을 받지 못했다 ({e}). "
                             "collector·forecast_api 가 떠 있는지 확인한다") from e
    now = datetime(plan_day.year, plan_day.month, plan_day.day, tzinfo=forecast_client.KST)
    base = forecast_client.latest_base(now)
    if base.start is None or base.start.date() != plan_day:
        raise SystemExit(f"forecast_api 기준 예측의 계획일이 {plan_day} 가 아니다: {base.start}")
    return base


def require_weather(base: ScenarioProfile, expected: str) -> None:
    """기준 예측의 예측 구간 기상이 config 와 다르면 (예보를 못 받아 관측으로 폴백) 멈춘다."""
    if base.weather_input != expected:
        raise SystemExit(f"기준 예측 기상이 {base.weather_input} 다 (config: {expected}). "
                         "예보를 받을 수 있을 때 다시 돌린다")


def solver_options() -> SolverOptions:
    """서버 precompute 와 같은 풀이 조건 (config precompute.mip_gap·mix_time_limit)."""
    cfg = precompute.load_config()
    return SolverOptions(time_limit_s=cfg.mix_time_limit_s, mip_gap=cfg.mip_gap)


def measure(plan_day: date | None, n_combos: int | None = None) -> dict:
    base = base_forecast(plan_day)
    require_weather(base, forecast_client.load_config().weather_input)
    return measure_base(base, solver_options(), n_combos,
                        log=lambda s: print(s, flush=True), line=_line)


def _fmt(v: float | None, spec: str = ".2f") -> str:
    return "-" if v is None else format(v, spec)


def _line(r: dict) -> str:
    name = "+".join(r["combo"])
    short = " 공급 부족" if r["short"] else ""
    return (f"  {name:<18} {r['capacity_mw'] / 1e3:5.1f}GW  {r['status']:<10} "
            f"VSS {_fmt(r['vss_pct']):>6}%  상한 {_fmt(r['bound_pct']):>6}%  "
            f"부하차단 {_fmt(r['shed_mwh'], ',.0f'):>7}MWh  {r['seconds']:5.1f}s{short}")


def report(result: dict) -> None:
    """대시보드 결과 요약과 같은 기준: 공급이 정상인 조합 중 VSS 가장 높은·낮은 조합."""
    high, low, excluded = extremes(result["rows"])
    print("\n결론 (공급이 정상인 조합 중)")
    if high is not None:
        print(f"  VSS 가장 높은 조합: {'+'.join(high['combo'])} ({high['vss_pct']:.2f}%)")
        print(f"  VSS 가장 낮은 조합: {'+'.join(low['combo'])} ({low['vss_pct']:.2f}%)")
    else:
        print("  공급이 정상인 조합을 풀지 못했다")
    if excluded:
        print("  제외 (공급 부족·풀이 실패): " + ", ".join("+".join(r["combo"]) for r in excluded))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--date", type=date.fromisoformat, default=None,
                        help="계획일 (없으면 최신 계획일)")
    parser.add_argument("--combos", type=int, default=None, help="앞에서 N 개 조합만 (1 = 기준만)")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()
    # 로컬에서 docker compose 서비스를 부른다 (이미 정했으면 그대로)
    os.environ.setdefault("FORECAST_URL", "http://localhost:8001")
    os.environ.setdefault("COLLECTOR_URL", "http://localhost:8000")

    result = measure(args.date, args.combos)
    report(result)
    if args.json:
        args.json.write_text(json.dumps(result, ensure_ascii=False, indent=1, default=str),
                             encoding="utf-8")
        print(f"\n저장: {args.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
