"""구간별 비용 절감률 측정 (Rule vs MILP / MILP+ESS).

지정한 구간의 모든 날(24시간이 빠짐없는 날)을 하루씩 풀어, 구간별로 날짜별 비용을 합쳐
절감률을 낸다. KPI 는 ESS 포함(MILP+ESS vs Rule) 이 주 숫자다.

    절감률 = (Rule 비용 - 최적화 비용) / Rule 비용 x 100   (total_cost_krw 합)

사용법 (레포 루트에서, 의존성이 있는 dispatch_api docker 이미지로 실행):
    python scripts/measure_kpi_by_dates.py \
        --period 최근3개월=2026-09-01..2026-11-09 --period 03~05=2026-03-01..2026-05-31
    python scripts/measure_kpi_by_dates.py --no-load-off --period ...   # 무부하 비용 제외
    python scripts/measure_kpi_by_dates.py --config-dir /경로/config --json out.json --period ...

--no-load-off 는 모든 발전기의 no_load_frac 를 0 으로 둔다 (Rule 과 MILP 비용 회계 모두).
구간 안에서 24시간이 다 없는 날은 건너뛰고 몇 일을 썼는지 함께 적는다.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd

REPO_ROOT: Path = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "services" / "dispatch_api"))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import measure_dispatch_kpi as kpi  # noqa: E402

import baseline  # noqa: E402
import milp  # noqa: E402
from loaders.config_loader import (  # noqa: E402
    load_ess,
    load_generator_specs,
    load_settings,
    resolve_fuel_costs,
)
from loaders.data_loader import read_csv_dataset  # noqa: E402
from models import DispatchInput  # noqa: E402
from schedule import cost_reduction_pct  # noqa: E402


def parse_period(text: str) -> tuple[str, dt.date, dt.date]:
    """'이름=YYYY-MM-DD..YYYY-MM-DD' 를 (이름, 시작, 끝) 으로."""
    name: str
    span: str
    name, span = text.split("=", 1)
    start_text: str
    end_text: str
    start_text, end_text = span.split("..", 1)
    return name, dt.date.fromisoformat(start_text), dt.date.fromisoformat(end_text)


def full_days(net_demand: pd.Series) -> list[dt.date]:
    """24시간이 모두 있는 날짜 목록."""
    counts: pd.Series = net_demand.groupby(net_demand.index.date).size()
    return sorted(d for d, n in counts.items() if n == 24)


def main() -> None:
    parser: argparse.ArgumentParser = argparse.ArgumentParser(description="구간별 절감률 측정")
    parser.add_argument("--period", action="append", required=True,
                        help="이름=시작..끝 (예: 03~05=2026-03-01..2026-05-31), 여러 번 줄 수 있다")
    parser.add_argument("--config-dir", default=str(REPO_ROOT / "config"))
    parser.add_argument("--csv-dir", default=str(REPO_ROOT / "data" / "csv"))
    parser.add_argument("--no-load-off", action="store_true", help="no_load_frac 를 0 으로 둔다")
    parser.add_argument("--json", help="날짜별 결과를 저장할 경로")
    args: argparse.Namespace = parser.parse_args()

    config_dir: Path = Path(args.config_dir)
    csv_dir: Path = Path(args.csv_dir)
    settings = load_settings(config_dir / "settings.yaml")
    specs = load_generator_specs(config_dir / "generators.yaml")
    generators = resolve_fuel_costs(
        specs, read_csv_dataset(csv_dir, "fuel_cost"), settings.fuel_cost_month
    )
    if args.no_load_off:
        generators = [replace(g, no_load_frac=0.0) for g in generators]
    solver_config = milp.SolverConfig.from_settings(settings)
    ess = replace(load_ess(config_dir / "ess.yaml"), mode="cost")
    net_demand: pd.Series = kpi.load_net_demand(settings, csv_dir)
    available: list[dt.date] = full_days(net_demand)
    nuclear_min: list[float] = [g.p_min_mw for g in generators if g.fuel == "nuclear"]
    no_load: list[float] = sorted({g.no_load_frac for g in generators})
    print(f"원전 p_min {nuclear_min} · no_load_frac {no_load} · config {config_dir}", flush=True)

    periods: list[tuple[str, dt.date, dt.date]] = [parse_period(p) for p in args.period]
    cache: dict[dt.date, dict[str, Any]] = {}
    summary: dict[str, dict[str, Any]] = {}

    for name, start, end in periods:
        days: list[dt.date] = [d for d in available if start <= d <= end]
        for d in days:
            if d in cache:
                continue
            t0: pd.Timestamp = pd.Timestamp(d, tz=net_demand.index.tz)
            chunk: pd.Series = net_demand[(net_demand.index >= t0)
                                          & (net_demand.index < t0 + pd.Timedelta(days=1))]
            inp: DispatchInput = DispatchInput(
                generators=generators,
                timestamps=[t.to_pydatetime() for t in chunk.index],
                net_demand_mw=[float(v) for v in chunk.to_numpy()],
                reserve_margin_ratio=settings.reserve_margin_ratio,
                storage_rate_pct=None,
            )
            common: dict[str, Any] = dict(solver_config=solver_config,
                                          hydro_policy=settings.hydro_policy)
            rule = baseline.run(inp, hydro_policy=settings.hydro_policy,
                                shed_penalty_krw_per_mwh=0.0)
            plain = milp.solve(inp, **common)
            with_ess = milp.solve(inp, ess=ess, **common)
            ok: bool = plain.status == "optimal" and with_ess.status == "optimal"
            cache[d] = {
                "date": str(d), "ok": ok, "status": [plain.status, with_ess.status],
                "rule": rule.total_cost_krw,
                "milp": plain.total_cost_krw if ok else None,
                "milp_ess": with_ess.total_cost_krw if ok else None,
                "ess_pct": cost_reduction_pct(rule, with_ess) if ok else None,
            }
            print(f"{d} Rule {rule.total_cost_krw / 1e8:,.0f}억 "
                  f"MILP+ESS {cache[d]['ess_pct']} {cache[d]['status']}", flush=True)

        done: list[dict[str, Any]] = [cache[d] for d in days if cache[d]["ok"]]
        if not done:
            summary[name] = {"days": 0}
            continue
        rule_sum: float = sum(r["rule"] for r in done)
        summary[name] = {
            "start": str(start), "end": str(end), "days": len(done),
            "rule_eok": rule_sum / 1e8,
            "milp_eok": sum(r["milp"] for r in done) / 1e8,
            "milp_ess_eok": sum(r["milp_ess"] for r in done) / 1e8,
            "reduction_ess_pct": 100 * (rule_sum - sum(r["milp_ess"] for r in done)) / rule_sum,
            "reduction_plain_pct": 100 * (rule_sum - sum(r["milp"] for r in done)) / rule_sum,
        }

    print("\n구간 | 일수 | Rule억 | MILP억 | MILP+ESS억 | 절감률(ESS포함) | 절감률(ESS제외)")
    for name, s in summary.items():
        if s["days"] == 0:
            print(f"{name} | 0일 (측정 가능한 날 없음)")
            continue
        print(f"{name} | {s['days']} | {s['rule_eok']:,.0f} | {s['milp_eok']:,.0f} | "
              f"{s['milp_ess_eok']:,.0f} | {s['reduction_ess_pct']:.2f}% | "
              f"{s['reduction_plain_pct']:.2f}%")
    if args.json:
        Path(args.json).write_text(
            json.dumps({"summary": summary, "days": list(cache.values())},
                       ensure_ascii=False, indent=1),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
