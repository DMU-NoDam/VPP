"""시나리오 생성기 v4 의 확률표를 만든다 (docs/formulation.md 7절).

과거 계획일 D 마다 (config/stochastic.yaml scenario_generator.v4_period, 양 끝 포함)
    예측_t, m_t : forecast_api POST /forecast, 결정 시각 = D 전날 (24 - lead)시, D 0~23시
                  (기준 예측과 같은 Day-ahead 조건, forecast_client.py). 예측 구간 기상은
                  config forecast.weather_input (forecast = 전날 예보, weather_forecast.py).
                  예보를 못 받으면 관측으로 폴백하지 않고 멈춘다.
                  예측 모델은 config v4_forecast_model — backtest_monthly 면 그 날이 속한 달의
                  forecast_api 백테스트 LSTM (그 달 1일 전날 결정 시각까지만 학습,
                  요청의 model_asof).
                  먼저 forecast_api 폴더에서 models/backtest_lstm.py 로 모델을 만들어 둔다
    실제_t      : collector GET /data/power_demand, 5분 → 1시간 평균 (forecast_api 학습과 같다)
    u_day       = mean_t (실제_t - 예측_t) / m_t
    기온        : 그날 예측에 넣은 전날 기온 예보의 D 0~23시 평균
                  (weather_forecast.weather_override, 결정 시각 같음)
    예측 피크   = max_t 예측_t (실측 피크가 아니다 — 계획일에는 예측만 안다)
u_day 를 v4_bin_edges 로 나눈 칸마다
    u_s = 칸에 든 u_day 의 평균,  확률 = 칸에 든 날 수 / 전체 날 수   (균등 확률, uniform)
를 config/{v4_table} 에 저장한다. 빈 칸이 있으면 저장하지 않고 멈춘다.
가중치 확률 (v4_probability: weighted) 은 계획일마다 달라 생성기가 날별 u_day·기온·예측 피크로
계산한다 (scenarios.py). 표에는 날별 값과 칸 경계만 있으면 된다.

weather_input 이 observed 면 forecast_api 가 예측 시각의 관측 기상을 쓰므로 오차가 실제 Day-ahead
보다 작게 잡힌다 (formulation.md 7.2).

사용법 (레포 루트에서, collector·forecast_api 가 떠 있어야 한다):
    python scripts/build_scenario_v4.py            # 계산하고 저장
    python scripts/build_scenario_v4.py --dry-run  # 저장하지 않고 칸만 출력
    python scripts/build_scenario_v4.py --add-features
        # 저장된 표의 날마다 기온·예측 피크만 더한다 (예측을 다시 돌리지 않는다, 365일 15분쯤)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "services" / "dispatch_api"))
sys.path.insert(0, str(REPO_ROOT))

import forecast_client  # noqa: E402
import weather_forecast  # noqa: E402

from loaders.data_loader import fetch_dataset, to_hourly  # noqa: E402
from units import cfg_value, find_file, read_stochastic_yaml  # noqa: E402


class EmptyBinError(RuntimeError):
    """u_day 가 하나도 들지 않은 칸이 있다 (시나리오가 칸 수보다 적어진다)."""


# ── 계산 (순수 함수) ─────────────────────────────────────────────────────────


def u_day(actual: list[float], predicted: list[float], margin: list[float]) -> float:
    """하루의 u = mean_t (실제_t - 예측_t) / m_t."""
    a, p, m = (np.asarray(x, dtype=float) for x in (actual, predicted, margin))
    return float(np.mean((a - p) / m))


def bin_bounds(inner_edges: list[float]) -> list[tuple[float, float]]:
    """안쪽 경계 → 칸 [아래, 위) 목록. 양 끝은 -∞, +∞."""
    edges = [-math.inf, *inner_edges, math.inf]
    if any(lo >= hi for lo, hi in zip(edges, edges[1:])):
        raise ValueError(f"경계가 오름차순이 아니다: {inner_edges}")
    return list(zip(edges, edges[1:]))


def make_bins(days: dict[str, float], inner_edges: list[float]) -> list[dict]:
    """{날짜: u_day} → 칸마다 u_s(평균)·확률(날 수 비율)·날짜. 빈 칸이 있으면 EmptyBinError."""
    bins = []
    for lo, hi in bin_bounds(inner_edges):
        members = sorted(d for d, u in days.items() if lo <= u < hi)
        bins.append({
            "lower": None if math.isinf(lo) else lo,
            "upper": None if math.isinf(hi) else hi,
            "n_days": len(members),
            "probability": len(members) / len(days),
            "u_s": float(np.mean([days[d] for d in members])) if members else None,
            "days": members,
        })
    empty = [b for b in bins if not b["n_days"]]
    if empty:
        where = ", ".join(f"[{b['lower']}, {b['upper']})" for b in empty)
        n = len(bins) - len(empty)
        raise EmptyBinError(f"빈 칸 {len(empty)}개: {where} — 시나리오가 {n}개")
    return bins


# ── 데이터 (REST) ────────────────────────────────────────────────────────────


def model_asof(day: date, forecast_model: str) -> str | None:
    """확률표용 예측 모델. backtest_monthly → 그 날이 속한 달의 백테스트 모델 "YYYY-MM"
    (forecast_api models/backtest_lstm.py: 그 달 1일 전날 결정 시각까지만 학습), serving → None."""
    if forecast_model == "backtest_monthly":
        return f"{day:%Y-%m}"
    if forecast_model == "serving":
        return None
    raise ValueError(f"v4_forecast_model 은 backtest_monthly / serving: {forecast_model}")


def day_ahead_demand(day: date, cfg: forecast_client.ForecastConfig,
                     asof: str | None = None) -> tuple[list, list]:
    """계획일 day 의 Day-ahead 수요 예측과 m_t (0~23시). asof 는 백테스트 모델 달."""
    start = datetime(day.year, day.month, day.day, tzinfo=forecast_client.KST)
    issued = start - timedelta(hours=cfg.lead_h)
    series = forecast_client.fetch(issued, cfg, targets=("demand",),
                                   weather=cfg.weather_input, model_asof=asof)["demand"]
    first = cfg.lead_h - 1  # issued + 1h 가 0번째
    window = slice(first, first + cfg.horizon_h)
    expected = [start + timedelta(hours=h) for h in range(cfg.horizon_h)]
    if series.times[window] != expected:
        raise RuntimeError(f"{day}: 예측 구간이 {start} 부터가 아니다 ({series.times[first]})")
    return series.predicted[window], series.margin[window]


def day_temperature(day: date, cfg: forecast_client.ForecastConfig) -> float:
    """계획일 day 0~23시 전날 기온 예보 평균 (℃). day_ahead_demand 가 forecast_api 에 넣은 값과 같다
    (같은 결정 시각, 같은 weather_override)."""
    start = datetime(day.year, day.month, day.day, tzinfo=forecast_client.KST)
    issued = start - timedelta(hours=cfg.lead_h)
    points = weather_forecast.weather_override(
        [start + timedelta(hours=h) for h in range(cfg.horizon_h)], issued)
    return float(np.mean([p["temperature_c"] for p in points]))


def add_day_features(table: dict, temperature_of) -> dict:
    """표의 날마다 temperature_c (temperature_of(day), ℃) 와 predicted_peak_mw 를 더한다.

    predicted_peak_mw = max(predicted_mw). u_day·예측은 바꾸지 않는다.
    """
    for d in table["days"]:
        d["temperature_c"] = float(temperature_of(date.fromisoformat(d["day"])))
        d["predicted_peak_mw"] = float(max(d["predicted_mw"]))
    return table


def actual_demand(day: date, collector_url: str) -> list[float]:
    """계획일 day 0~23시의 실측 수요 (MW, 1시간 평균). 빈 시간이 있으면 멈춘다."""
    rows = fetch_dataset(collector_url, "power_demand",
                         start=f"{day} 00:00:00", end=f"{day} 23:59:59")
    hourly = to_hourly(rows, "ts", ["demand_mw"], resample="mean", min_sample_ratio=0)
    values = hourly["demand_mw"].tolist()
    if len(values) != 24 or any(v != v for v in values):  # NaN
        raise RuntimeError(f"{day}: 실측 수요가 24시간 다 있지 않다 ({len(values)}개)")
    return values


# ── 진입점 ───────────────────────────────────────────────────────────────────


def build(dry_run: bool = False) -> dict:
    raw = read_stochastic_yaml()["scenario_generator"]
    period = cfg_value(raw["v4_period"], "date")
    inner = [float(x) for x in cfg_value(raw["v4_bin_edges"], "m_t 배")]
    forecast_model = str(cfg_value(raw["v4_forecast_model"], "-"))
    first, last = date.fromisoformat(period["start"]), date.fromisoformat(period["end"])
    cfg = forecast_client.load_config()
    collector = os.environ["COLLECTOR_URL"]

    records = []
    day = first
    while day <= last:
        pred, margin = day_ahead_demand(day, cfg, model_asof(day, forecast_model))
        act = actual_demand(day, collector)
        u = u_day(act, pred, margin)
        inside = float(np.mean(np.abs(np.subtract(act, pred)) <= np.asarray(margin)))
        records.append({"day": day.isoformat(), "u_day": u, "inside_ratio": inside,
                        "predicted_mw": pred, "margin_mw": margin, "actual_mw": act})
        add_day_features({"days": records[-1:]}, lambda d: day_temperature(d, cfg))
        print(f"{day}  u_day {u:+.3f}  구간 안 {inside * 100:5.1f}%", flush=True)
        day += timedelta(days=1)

    u_by_day = {r["day"]: r["u_day"] for r in records}
    us = np.array(list(u_by_day.values()))
    print(f"\n{len(us)}일: u_day 최소 {us.min():+.3f}, 최대 {us.max():+.3f}, 평균 {us.mean():+.3f}")
    bins = make_bins(u_by_day, inner)  # 빈 칸이면 여기서 멈춘다
    for b in bins:
        print(f"  [{b['lower']}, {b['upper']})  {b['n_days']:2d}일  p={b['probability']:.3f}"
              f"  u_s={b['u_s']:+.3f}")

    table = {
        "generated_at": datetime.now(forecast_client.KST).isoformat(timespec="seconds"),
        "period": period,
        "bin_edges": inner,
        "lead_h": cfg.lead_h,
        "weather_input": cfg.weather_input,
        "forecast_model": forecast_model,
        "n_days": len(records),
        "u_day_mean": float(us.mean()),
        "hourly_inside_ratio": float(np.mean([r["inside_ratio"] for r in records])),
        "bins": bins,
        "days": records,
    }
    if not dry_run:
        save(table)
    return table


def table_path() -> Path:
    """stochastic.yaml 과 같은 폴더의 v4 표 (생성기도 같은 규칙으로 읽는다)."""
    raw = read_stochastic_yaml()["scenario_generator"]
    config_dir = find_file("STOCHASTIC_YAML", "config", "stochastic.yaml").parent
    return config_dir / cfg_value(raw["v4_table"], "-")


def save(table: dict) -> None:
    path = table_path()
    path.write_text(json.dumps(table, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n저장: {path}")


def add_features() -> dict:
    """저장된 표에 날별 기온·예측 피크만 더해 다시 저장한다. 예측·u_day 는 그대로."""
    cfg = forecast_client.load_config()
    if cfg.weather_input != "forecast":
        raise SystemExit("기온은 전날 예보로만 더한다 (config forecast.weather_input = forecast)")
    table = json.loads(table_path().read_text(encoding="utf-8"))

    def temperature(day: date) -> float:
        value = day_temperature(day, cfg)
        print(f"{day}  기온 {value:5.1f}℃", flush=True)
        return value

    save(add_day_features(table, temperature))
    return table


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="저장하지 않고 칸만 출력")
    parser.add_argument("--add-features", action="store_true",
                        help="저장된 표에 날별 기온·예측 피크만 더한다 (예측을 다시 돌리지 않는다)")
    args = parser.parse_args()
    # 로컬에서 docker compose 서비스를 부른다 (이미 정했으면 그대로)
    os.environ.setdefault("FORECAST_URL", "http://localhost:8001")
    os.environ.setdefault("COLLECTOR_URL", "http://localhost:8000")
    if args.add_features:
        add_features()
        return 0
    try:
        build(args.dry_run)
    except EmptyBinError as e:
        print(f"\n멈춤: {e}. config 의 v4_bin_edges 를 다시 정해야 한다", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
