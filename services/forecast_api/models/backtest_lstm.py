"""
수요 LSTM 월별 백테스트 모델 (오프라인 실행 전용, torch 필요)

dispatch_api 의 시나리오 생성기 v4 확률표(scripts/build_scenario_v4.py)는 "모델이 학습하지
않은 날"의 Day-ahead 예측 오차가 필요하다. 서빙 모델(train_lstm.py)은 최근 데이터까지 학습해서
그 이전 날로는 오차를 잴 수 없다 (작게 잡힌다). 그래서 달마다, 그 달 첫날의 Day-ahead 결정 시각
이전 데이터만으로 train_lstm.py 와 같은 절차를 다시 돌린다 (rolling-origin 백테스트).

    cutoff = 그 달 1일의 전날 decision_hour 시     (그 달 모든 날의 결정 시각보다 이르다)
    1차 학습: cutoff - calib(4주) 까지 → calib 구간에서 168시간 이어서 예측
              → PI ("몇 시간 뒤 x 몇 시")
    2차 학습: cutoff 까지                  → 그 달 예측용 모델

학습 데이터는 cutoff 시각의 행까지다 (서빙 API 가 end_date 시각의 행까지 쓰는 것과 같다).
기상은 train_lstm.py 와 같이 관측값으로 학습한다
(예측할 때 예보를 넣는 것은 요청의 weather_override).

결과 (서빙 파일과 같은 형식, 서빙 모델 파일은 건드리지 않는다):
    saved/backtest/demand_lstm_{YYYY-MM}.pt
    saved/backtest/demand_lstm_{YYYY-MM}_eval.json
POST /api/v1/forecast 에 model_asof="YYYY-MM" 를 주면 이 모델로 예측한다.

실행 (forecast_api 폴더에서):
    python models/backtest_lstm.py --start 2025-12 --months 12
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd
import torch

sys.path.append(str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parent))

from data_client import available_range, get_mock_data  # noqa: E402
from pi import compute_horizon_hour_pi, target_hours  # noqa: E402
from train_lgbm import CALIB_DAYS, CALIB_ORIGIN_STEP_H, CONFIDENCE, MAX_HORIZON, _pi_extra  # noqa: E402
from train_lstm import (  # noqa: E402
    EPOCHS,
    HIDDEN_SIZE,
    LOOKBACK,
    lstm_exog_columns,
    predict_fn,
    prepare,
    recursive_backtest,
    train_model,
)

TARGET = "demand"  # v4 시나리오는 수요만 흔든다
BACKTEST_DIR = Path(__file__).resolve().parent / "saved" / "backtest"


def cutoff_for(month: str, decision_hour: int) -> pd.Timestamp:
    """"2025-12" → 2025-11-30 {decision_hour}:00. 그 달 모든 날의 Day-ahead 결정 시각 이전."""
    return pd.Timestamp(f"{month}-01") - pd.Timedelta(days=1) + pd.Timedelta(hours=decision_hour)


def months(start: str, n: int) -> list[str]:
    """"2025-12", 3 → ["2025-12", "2026-01", "2026-02"]."""
    return [p.strftime("%Y-%m") for p in pd.period_range(start, periods=n, freq="M")]


def train_month(df: pd.DataFrame, month: str, decision_hour: int,
                out_dir: Path = BACKTEST_DIR, epochs: int = EPOCHS) -> dict:
    """한 달치 백테스트 모델을 학습해 out_dir 에 저장하고 평가 dict 를 돌려준다.

    df: prepare() 를 거친 전체 기간 (cutoff 이후 행은 여기서 잘라 쓰지 않는다)
    """
    exog_cols = lstm_exog_columns(TARGET)
    cutoff = cutoff_for(month, decision_hour)
    calib_start = cutoff - pd.Timedelta(days=CALIB_DAYS)
    seen = df[df["datetime"] <= cutoff].reset_index(drop=True)
    if seen.empty or seen["datetime"].max() < cutoff:
        raise ValueError(f"{month}: {cutoff} 까지의 데이터가 없다")

    # 1차 학습 → calib 구간에서 168h 이어서 예측 → PI (train_lstm.train_one 과 같다)
    calib_model, calib_stats, _ = train_model(seen[seen["datetime"] < calib_start], exog_cols,
                                              epochs)
    origins = list(pd.date_range(calib_start, cutoff - pd.Timedelta(hours=MAX_HORIZON),
                                 freq=f"{CALIB_ORIGIN_STEP_H}h"))
    cb = recursive_backtest(predict_fn(calib_model), seen, TARGET, calib_stats, origins,
                            MAX_HORIZON)
    cal = {"pi_type": "horizon_hour",
           **compute_horizon_hour_pi(np.abs(cb["actual"] - cb["pred"]),
                                     target_hours(origins, MAX_HORIZON), CONFIDENCE)}

    # 2차 학습 → 그 달 예측용 모델
    model, stats, train_seconds = train_model(seen, exog_cols, epochs)

    out_dir.mkdir(parents=True, exist_ok=True)
    torch.save({
        "state_dict": model.state_dict(),
        "input_size": 1 + len(exog_cols),
        "hidden_size": HIDDEN_SIZE,
        "lookback": LOOKBACK,
        "target_mode": "mw",
        "stats": stats,
    }, out_dir / f"{TARGET}_lstm_{month}.pt")
    evaluation = {
        "model": "lstm",
        "backtest_month": month,
        "cutoff": str(cutoff),
        "inputs": ["prev_target", *exog_cols],
        "train_seconds": round(train_seconds, 1),
        "pi_type": "horizon_hour",
        "margins": [round(float(x), 3) for x in cal["margins"]],
        **_pi_extra(cal),
        # 서빙 API 가 metrics 자리에 읽는다. 백테스트 모델은 따로 시험하지 않는다
        "test_metrics": {"24h": {}, "168h": {}},
    }
    (out_dir / f"{TARGET}_lstm_{month}_eval.json").write_text(
        json.dumps(evaluation, ensure_ascii=False, indent=2), encoding="utf-8")
    return evaluation


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--start", required=True, help="첫 달 YYYY-MM")
    parser.add_argument("--months", type=int, required=True, help="몇 달")
    parser.add_argument("--decision-hour", type=int, default=11,
                        help="Day-ahead 결정 시각 (dispatch_api config/stochastic.yaml "
                             "forecast.lead 13h 와 맞춘 전날 11시)")
    args = parser.parse_args()

    start, end = available_range(TARGET)
    df = prepare(get_mock_data(TARGET, start=start, end=end), TARGET).reset_index(drop=True)
    for month in months(args.start, args.months):
        t0 = time.time()
        ev = train_month(df, month, args.decision_hour)
        print(f"{month}: cutoff {ev['cutoff']}, 24h 뒤 반폭 {ev['margins'][23]:.0f} MW, "
              f"{time.time() - t0:.0f}초", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
