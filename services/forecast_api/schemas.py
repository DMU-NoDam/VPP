"""
forecast_api 전용 요청/응답 스키마.

주의: shared/schemas.py에도 ForecastRequest/ForecastResponse가 있는데,
필드가 다르다 (target 선택 필드·신뢰구간 필드가 없음). 그쪽은 팀 공용이라
C/D와 협의 후 맞춰야 하고, 지금 이 파일은 forecast_api 내부에서
먼저 구조를 완성하기 위한 로컬 스키마다.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Target = Literal["demand", "solar", "wind", "all"]
ModelName = Literal["auto", "lightgbm", "lstm"]
PiMethod = Literal["conformal", "quantile"]


class WeatherPoint(BaseModel):
    """예측 구간 한 시각의 기상 (예보). target 마다 그 target 의 기상 컬럼이 모두 있을 때만 쓴다.

    지점별 컬럼은 data_client.weather_columns 이름 그대로 더 붙인다:
    irradiance_{지점} (태양광 7곳, MJ/m²), wind_speed_{지점}·wind_speed (풍력 6곳, m/s).
    """

    model_config = ConfigDict(extra="allow")

    datetime: datetime
    temperature_c: float | None = None  # 수요용 전 지점 평균 기온 (℃)
    irradiance: float | None = None     # 태양광 지점 평균 일사량 (MJ/m², 1시간 합) — 수요·태양광


class ForecastRequest(BaseModel):
    start_date: str = Field(..., description="과거 데이터 수집 시작일 (YYYY-MM-DD)")
    end_date: str = Field(..., description="과거 데이터 수집 종료일 (YYYY-MM-DD)")
    target: Target = Field(..., description="demand / solar / wind / all")
    horizon_hours: int = Field(..., ge=24, le=168, description="예측 시간 범위 (24~168)")
    model: ModelName = "auto"
    pi_method: PiMethod = "conformal"
    start_at_end_date: bool = Field(
        False,
        description="true 면 데이터가 end_date 전에 끝나도 end_date + 1h 부터 예측한다. 과거 값을 "
                    "쓰지 않는 model=lightgbm 의 solar/wind 만 (아니면 422). "
                    "실측이 늦는 태양광·풍력의 "
                    "실시간 Day-ahead 용",
    )
    model_asof: str | None = Field(
        None, pattern=r"^\d{4}-\d{2}$",
        description="YYYY-MM 이면 그 달의 수요 백테스트 LSTM (models/backtest_lstm.py) 으로 "
                    "예측한다. "
                    "target 은 demand 만. 서빙 모델 성능 평가가 아니라 과거 Day-ahead 오차 측정용",
    )
    weather_override: list[WeatherPoint] | None = Field(
        None,
        description="예측 구간 기상 예보 (수요 target 만). 주면 그 시각의 관측값 대신 쓴다. "
                    "비우면 지금처럼 관측값을 예보 대용으로 쓴다",
    )


class ForecastPoint(BaseModel):
    datetime: datetime
    predicted: float
    lower_bound: float
    upper_bound: float


class TargetForecast(BaseModel):
    model_used: str
    pi_method: str
    # 예측 구간 기상: "forecast" (요청의 weather_override) / "observed" (관측값을 예보 대용)
    weather_input: Literal["forecast", "observed"] = "observed"
    metrics: dict[str, float]
    points: list[ForecastPoint]


class ForecastResponse(BaseModel):
    result_code: str = "00"
    result_msg: str = "OK"
    generated_at: datetime
    horizon_hours: int
    forecasts: dict[str, TargetForecast]


class ErrorResponse(BaseModel):
    result_code: str
    result_msg: str
    detail: str
