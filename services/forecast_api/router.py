"""POST /api/v1/forecast 라우터. HTTP 요청/응답 변환만 담당하고,
실제 예측 로직은 forecast_engine에 맡긴다.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd
from fastapi import APIRouter, HTTPException

from data_client import weather_columns
from forecast_engine import ModelLoadError, run_forecast
from schemas import ForecastRequest, ForecastResponse

router = APIRouter(prefix="/api/v1")

TARGETS = ("demand", "solar", "wind")


@router.post("/forecast", response_model=ForecastResponse)
def forecast(req: ForecastRequest) -> ForecastResponse:
    targets = TARGETS if req.target == "all" else (req.target,)
    if req.model_asof is not None and req.target != "demand":
        raise HTTPException(status_code=422, detail="model_asof 는 target=demand 에만 쓸 수 있다")
    override = None
    if req.weather_override:
        override = pd.DataFrame([p.model_dump() for p in req.weather_override])
        # forecast_engine 은 tz 없는 한국 시각으로 다룬다
        override["datetime"] = pd.to_datetime(override["datetime"]).map(
            lambda t: t.tz_convert("Asia/Seoul").tz_localize(None) if t.tzinfo else t)
        override = override.set_index("datetime")

    forecasts = {}
    for target in targets:
        # 그 target 의 기상 컬럼이 모두 있을 때만 예보를 쓴다
        # (일부만 바꾸면 지점 값과 평균이 어긋난다)
        need = weather_columns(target)
        use = None
        if override is not None and all(c in override and override[c].notna().all() for c in need):
            use = override[need]
        try:
            forecasts[target] = run_forecast(
                target=target,
                start_date=req.start_date,
                end_date=req.end_date,
                horizon_hours=req.horizon_hours,
                model_name=req.model,
                pi_method=req.pi_method,
                weather_override=use,
                model_asof=req.model_asof,
                start_at_end_date=req.start_at_end_date,
            )
            forecasts[target]["weather_input"] = "observed" if use is None else "forecast"
        except (FileNotFoundError, ModelLoadError) as e:
            raise HTTPException(
                status_code=500,
                detail={"result_code": "21", "result_msg": "MODEL_LOAD_ERROR", "detail": str(e)},
            ) from e
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e)) from e
        except NotImplementedError as e:
            raise HTTPException(
                status_code=501,
                detail={"result_code": "21", "result_msg": "MODEL_NOT_IMPLEMENTED",
                        "detail": str(e)},
            ) from e

    return ForecastResponse(
        generated_at=datetime.now(),
        horizon_hours=req.horizon_hours,
        forecasts=forecasts,
    )
