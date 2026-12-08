"""전날 기상 예보 — forecast_api 수요 예측에 넘길 예측 구간 기상 (Day-ahead, formulation.md 7.2).

forecast_api 는 기본으로 예측 시각의 "관측" 기상을 예보 대용으로 쓴다. 계획일 날씨를 미리 아는
셈이라 오차가 작게 잡힌다. 여기서는 Open-Meteo Previous Runs API 로 그 시각 weather_forecast_lead
일 전에 나온 예보를 받아 forecast_api 요청의 weather_override 로 넘길 값을 만든다.

    temperature_c = 좌표 있는 지점 예보 기온 평균 + 보정(시간대별)
                    보정 = 결정 시각 이전 temperature_offset_days 일 관측의
                           (temperature_stations 평균 - 좌표 있는 지점 평균)   (collector REST)
    irradiance    = irradiance_stations 예보 일사량 평균 (W/m² → MJ/m², 1시간 합)
    irradiance_{s}, wind_speed_{s}, wind_speed
                  = 태양광·풍력 지점별 예보 (forecast_api 의 태양광·풍력 기상 컬럼 이름 그대로).
                    좌표 없는 풍력 지점 = 좌표 있는 풍력 지점 예보 평균 + 보정
                    (시간대별, 기온과 같은 방식)

forecast_api 의 수요 기온은 13개 지점 평균인데 3곳은 좌표가 없어 예보를 못 받는다. 보정은 관측만
써서 미래 정보가 없다. 숫자 파라미터는 config/stochastic.yaml 의 forecast 블록에서 읽는다.
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import pandas as pd

from loaders.data_loader import fetch_dataset
from units import cfg_value, read_stochastic_yaml

# W/m² (1시간 평균) → MJ/m² (1시간 합): x 3600 s / 1e6. 기상청 일사량 단위에 맞춘다
W_TO_MJ_PER_H = 3600 / 1e6
# collector weather 의 결측 코드 -99 가 값으로 들어 있는 행이 있다 (기온으로 나올 수 없는 값)
MIN_VALID_TEMP_C = -50.0


class WeatherForecastError(RuntimeError):
    """예보나 보정용 관측을 받지 못했다."""


@dataclass(frozen=True)
class WeatherConfig:
    """config/stochastic.yaml forecast 블록의 예보 항목."""

    url: str
    lead_days: int
    timeout_s: float
    stations: dict[int, tuple[float, float]]  # 지점 → (위도, 경도). 좌표 있는 곳만
    temperature_stations: tuple[int, ...]
    irradiance_stations: tuple[int, ...]
    offset_days: int
    retries: int          # 예보 조회 시도 횟수 (시간 초과·연결 오류면 다시 시도)
    retry_wait_s: float   # 다시 시도하기 전 대기
    wind_stations: tuple[int, ...]  # forecast_api 풍력 기상 지점 (좌표 없는 곳은 보정으로 채운다)


def load_config(path: Path | None = None) -> WeatherConfig:
    raw = read_stochastic_yaml(path)["forecast"]
    stations = {int(k): (float(v[0]), float(v[1]))
                for k, v in cfg_value(raw["weather_stations"], "deg").items()}
    irr = tuple(int(s) for s in cfg_value(raw["irradiance_stations"], "-"))
    missing = [s for s in irr if s not in stations]
    if missing:
        raise ValueError(f"일사량 지점 {missing} 의 좌표가 weather_stations 에 없다")
    return WeatherConfig(
        url=str(cfg_value(raw["weather_forecast_url"], "-")),
        lead_days=int(cfg_value(raw["weather_forecast_lead"], "day")),
        timeout_s=float(cfg_value(raw["weather_forecast_timeout"], "s")),
        stations=stations,
        temperature_stations=tuple(int(s) for s in cfg_value(raw["temperature_stations"], "-")),
        irradiance_stations=irr,
        offset_days=int(cfg_value(raw["temperature_offset_days"], "day")),
        retries=int(cfg_value(raw["weather_forecast_retries"], "count")),
        retry_wait_s=float(cfg_value(raw["weather_forecast_retry_wait"], "s")),
        wind_stations=tuple(int(s) for s in cfg_value(raw["wind_stations"], "-")),
    )


# ── 예보 (Open-Meteo) ─────────────────────────────────────────────────────────


def _get_json(url: str, params: dict, cfg: WeatherConfig):
    """GET → JSON. 시간 초과·연결 오류면 cfg.retries 번까지 다시 시도한다."""
    full = f"{url}?{urllib.parse.urlencode(params)}"
    for attempt in range(1, cfg.retries + 1):
        try:
            with urllib.request.urlopen(full, timeout=cfg.timeout_s) as resp:  # noqa: S310
                return json.load(resp)
        except (OSError, ValueError) as e:
            if attempt == cfg.retries:
                raise WeatherForecastError(f"예보 조회 실패 ({cfg.retries}번 시도): {e}") from e
            time.sleep(cfg.retry_wait_s)


def fetch_forecast(first: datetime, last: datetime, cfg: WeatherConfig) -> pd.DataFrame:
    """좌표 있는 지점의 lead_days 일 전 예보.

    컬럼 (지점, temperature_c|irradiance), 인덱스 = tz 없는 KST 시각.
    """
    temp, rad, wind = (f"{v}_previous_day{cfg.lead_days}"
                       for v in ("temperature_2m", "shortwave_radiation", "wind_speed_10m"))
    ids = list(cfg.stations)
    body = _get_json(cfg.url, {
        "latitude": ",".join(str(cfg.stations[s][0]) for s in ids),
        "longitude": ",".join(str(cfg.stations[s][1]) for s in ids),
        "hourly": f"{temp},{rad},{wind}",
        "wind_speed_unit": "ms",  # 기상청 관측과 같은 m/s
        "start_date": first.date().isoformat(), "end_date": last.date().isoformat(),
        "timezone": "Asia/Seoul",
    }, cfg)
    locations = body if isinstance(body, list) else [body]  # 지점이 하나면 객체 하나
    if len(locations) != len(ids):
        raise WeatherForecastError(f"예보 지점 수가 다르다: {len(locations)} != {len(ids)}")
    frames = {}
    for sid, loc in zip(ids, locations):
        hourly = loc["hourly"]
        index = pd.to_datetime(hourly["time"])
        frames[(sid, "temperature_c")] = pd.Series(hourly[temp], index=index, dtype=float)
        radiation = pd.Series(hourly[rad], index=index, dtype=float)
        frames[(sid, "irradiance")] = radiation * W_TO_MJ_PER_H
        frames[(sid, "wind_speed")] = pd.Series(hourly[wind], index=index, dtype=float)
    return pd.DataFrame(frames)


# ── 보정 (관측, collector) ────────────────────────────────────────────────────


def _hourly_offset(diff: pd.Series, what: str) -> pd.Series:
    offset = diff.dropna().groupby(diff.dropna().index.hour).mean().reindex(range(24))
    if offset.isna().any():
        missing = list(offset[offset.isna()].index)
        raise WeatherForecastError(f"{what} 보정값이 없는 시간대: {missing}")
    return offset


def observed_offsets(decision: datetime,
                     cfg: WeatherConfig) -> tuple[pd.Series, dict[int, pd.Series]]:
    """결정 시각 이전 관측으로 만든 시간대(0~23)별 보정값.

    기온: (temperature_stations 평균 - 좌표 있는 지점 평균)
    풍속: 좌표 없는 풍력 지점마다 (그 지점 - 좌표 있는 풍력 지점 평균)
    """
    start = decision - timedelta(days=cfg.offset_days)
    url = os.getenv("COLLECTOR_URL", "http://collector:8000")
    try:
        rows = fetch_dataset(url, "weather", start=start.strftime("%Y-%m-%d %H:%M:%S"),
                             end=(decision - timedelta(seconds=1)).strftime("%Y-%m-%d %H:%M:%S"))
    except Exception as e:  # 연결 실패·HTTP 오류·응답 형식
        raise WeatherForecastError(f"보정용 관측 조회 실패: {e}") from e
    df = pd.DataFrame(rows)
    if df.empty:
        raise WeatherForecastError("보정용 관측이 없다")
    df["observed_at"] = pd.to_datetime(df["observed_at"])
    df["station_id"] = df["station_id"].astype(int)
    for col in ("temperature_c", "wind_speed_ms"):
        df[col] = pd.to_numeric(df.get(col), errors="coerce")
    # -99 결측 코드: 기온은 범위로, 풍속은 음수로 거른다
    temp = df[df["temperature_c"] > MIN_VALID_TEMP_C].pivot_table(
        index="observed_at", columns="station_id", values="temperature_c")
    full = temp.reindex(columns=list(cfg.temperature_stations)).mean(axis=1)
    known = temp.reindex(columns=[s for s in cfg.temperature_stations if s in cfg.stations])
    temp_offset = _hourly_offset(full - known.mean(axis=1), "기온")

    wind = df[df["wind_speed_ms"] >= 0].pivot_table(
        index="observed_at", columns="station_id", values="wind_speed_ms")
    known_w = wind.reindex(columns=[s for s in cfg.wind_stations if s in cfg.stations]).mean(axis=1)
    wind_offsets = {
        s: _hourly_offset(wind.reindex(columns=[s])[s] - known_w, f"풍속 {s}")
        for s in cfg.wind_stations if s not in cfg.stations
    }
    return temp_offset, wind_offsets


# ── 진입점 ───────────────────────────────────────────────────────────────────


def weather_override(times: list[datetime], decision: datetime,
                     cfg: WeatherConfig | None = None) -> list[dict]:
    """forecast_api weather_override. times = tz 있는 KST 시각.

    수요용 temperature_c·irradiance 와
    태양광·풍력용 지점별 irradiance_{s}·wind_speed_{s}·wind_speed.
    """
    cfg = cfg or load_config()
    naive = [t.replace(tzinfo=None) for t in times]
    hours = pd.DatetimeIndex(naive).hour
    forecast = fetch_forecast(naive[0], naive[-1], cfg).reindex(pd.DatetimeIndex(naive))
    if forecast.isna().any().any():
        raise WeatherForecastError("예보에 빈 시각이 있다 (보관 기간 밖이거나 아직 없는 예보)")
    temp_offset, wind_offsets = observed_offsets(decision.replace(tzinfo=None), cfg)

    temp_ids = [s for s in cfg.temperature_stations if s in cfg.stations]
    cols: dict[str, pd.Series] = {
        "temperature_c": forecast[[(s, "temperature_c") for s in temp_ids]].mean(axis=1)
        + temp_offset.reindex(hours).to_numpy(),
    }
    for s in cfg.irradiance_stations:
        cols[f"irradiance_{s}"] = forecast[(s, "irradiance")].clip(lower=0.0)
    cols["irradiance"] = pd.concat([cols[f"irradiance_{s}"] for s in cfg.irradiance_stations],
                                   axis=1).mean(axis=1)
    known_w = [s for s in cfg.wind_stations if s in cfg.stations]
    known_mean = forecast[[(s, "wind_speed") for s in known_w]].mean(axis=1)
    for s in cfg.wind_stations:
        if s in cfg.stations:
            cols[f"wind_speed_{s}"] = forecast[(s, "wind_speed")]
        else:
            cols[f"wind_speed_{s}"] = (known_mean + wind_offsets[s].reindex(hours).to_numpy()
                                       ).clip(lower=0.0)
    cols["wind_speed"] = pd.concat([cols[f"wind_speed_{s}"] for s in cfg.wind_stations],
                                   axis=1).mean(axis=1)
    return [
        {"datetime": t.isoformat(), **{k: round(float(v.iloc[i]), 4) for k, v in cols.items()}}
        for i, t in enumerate(times)
    ]
