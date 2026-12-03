"""forecast_api 연동 — 시나리오 생성의 기준 예측(base)과 90% 예측구간을 REST 로 받는다.

CLAUDE.md 규칙 4: forecast_api 모듈을 import 하지 않고 POST /api/v1/forecast 만 부른다.
부를 수 없거나 응답으로 기준 예측을 만들 수 없으면 config 의 base_profile 로 폴백한다.

Day-ahead 조건 (config/stochastic.yaml 의 forecast 블록):
    계획일 D 의 0시~23시를, 전날 (24 - lead)시까지의 데이터로 예측한다. 즉 lead ~ lead + horizon - 1
    시간 뒤 예측이다 (lead 13 이면 전날 11시 데이터로 13~36시간 뒤). forecast_api 는 "데이터 마지막
    시각 + 1h" 부터 예측하므로 end_date 에 그 결정 시각을 주고 lead + horizon - 1 시간을 받아 뒤의
    horizon 시간만 쓴다.

세 target 의 데이터 끝 시각이 다르다 (수요는 5분 실측, 태양광·풍력은 연료원별 거래량이라 늦게
들어온다). 그래서 먼저 지금 시각으로 한 번 불러 target 마다의 데이터 끝 시각을 알아내고
(= 첫 예측 시각 - 1h), 세 target 모두 데이터가 있는 가장 최근 결정 시각으로 다시 부른다.

예측 구간 기상 (config 의 forecast.weather_input): forecast 면 전날 기상 예보를 요청의
weather_override 로 넘긴다 (weather_forecast.py). 예보를 못 받으면 관측(forecast_api 기본, 계획일
날씨를 미리 아는 셈)으로 폴백하고 기준 예측의 weather_input 에 적는다.

end_date 에 시각("YYYY-MM-DD HH:MM:SS")을 넣는 것은 forecast_api 스키마 설명(YYYY-MM-DD)에 없는
사용법이다. 2026-11-03 로컬에서 동작을 확인했고, B 와 계약으로 맞춰야 한다.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import weather_forecast
from weather_forecast import WeatherForecastError

from scenarios import DEFAULT_BASE
from shared.constants import API_PREFIX
from shared.schemas import ScenarioProfile
from units import cfg_value, read_stochastic_yaml

logger = logging.getLogger(__name__)
# 한국 표준시. 서머타임이 없어 고정 오프셋으로 충분하다 (컨테이너에 tzdata 가 없어도 동작)
KST = timezone(timedelta(hours=9))
TARGETS = ("demand", "solar", "wind")
HOUR = timedelta(hours=1)
# cached_latest_base 용: {요청 시각(시 단위): 기준 예측}. 항목은 최대 1개
_CACHE: dict[datetime, ScenarioProfile] = {}
_CACHE_LOCK: threading.Lock = threading.Lock()
# {계획일 시작 시각: 그 계획일의 첫 기준 예측}. 항목은 최대 1개 (Day-ahead 결정은 계획일마다 한 번)
_PLAN_DAY: dict[datetime, ScenarioProfile] = {}


class ForecastUnavailableError(RuntimeError):
    """forecast_api 를 부를 수 없거나, 응답으로 세 target 이 맞는 기준 예측을 만들 수 없다."""


@dataclass(frozen=True)
class ForecastConfig:
    """config/stochastic.yaml 의 forecast 블록."""

    history_days: int
    horizon_h: int
    lead_h: int
    timeout_s: float
    weather_input: str  # "forecast" (전날 예보) / "observed" (forecast_api 기본, 관측값)
    plan_day_basis: str  # "demand" (수요 데이터 기준, 실시간) / "all" (세 target 공통 데이터 기준)
    renewable_model: str  # plan_day_basis=demand 일 때 태양광·풍력 모델 (과거 발전량을 안 쓰는 것)

    @property
    def steps(self) -> int:
        """forecast_api 에 요청할 예측 길이: 결정 시각 + 1h 부터 계획일 23시까지."""
        return self.lead_h + self.horizon_h - 1


def load_config(path: Path | None = None) -> ForecastConfig:
    raw = read_stochastic_yaml(path)["forecast"]
    return ForecastConfig(
        history_days=int(cfg_value(raw["history"], "day")),
        horizon_h=int(cfg_value(raw["horizon"], "h")),
        lead_h=int(cfg_value(raw["lead"], "h")),
        timeout_s=float(cfg_value(raw["timeout"], "s")),
        weather_input=str(cfg_value(raw["weather_input"], "-")),
        plan_day_basis=str(cfg_value(raw["plan_day_basis"], "-")),
        renewable_model=str(cfg_value(raw["renewable_model"], "-")),
    )


@dataclass(frozen=True)
class TargetForecast:
    """target 하나의 예측. 배열 길이는 모두 같다."""

    times: list[datetime]
    predicted: list[float]
    margin: list[float]  # 90% 구간 반폭 = upper - predicted (lower 는 0 에서 잘려 있어 쓰지 않는다)


def _post(payload: dict, timeout_s: float) -> dict:
    url = os.getenv("FORECAST_URL", "http://forecast_api:8001") + f"{API_PREFIX}/forecast"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:  # noqa: S310 (내부 URL)
        return json.load(resp)


def _to_kst(text: str) -> datetime:
    """forecast_api 의 시각은 tz 없는 한국 시각이다 (CLAUDE.md 규칙 11: aware 로 바꾼다)."""
    ts = datetime.fromisoformat(text)
    return ts.replace(tzinfo=KST) if ts.tzinfo is None else ts.astimezone(KST)


def fetch(
    end: datetime, cfg: ForecastConfig, targets: tuple[str, ...] = TARGETS,
    weather: str = "observed", model_asof: str | None = None,
    model: str | None = None, start_at_end_date: bool = False,
    weather_points: list[dict] | None = None,
) -> dict[str, TargetForecast]:
    """end 시각까지의 데이터로 targets 를 cfg.steps 시간 예측한다 (기본 세 target 모두).

    weather 가 "forecast" 면 예측 구간 기상으로 전날 예보를 넘긴다 (weather_points 가 있으면 그것,
    없으면 받는다. 못 받거나 forecast_api 가 안 쓰면 WeatherForecastError). "observed" 면
    forecast_api 기본 (관측값을 예보 대용).
    model 은 forecast_api 모델 (None 이면 auto). start_at_end_date 는 데이터가 일찍 끝나도
    end + 1h 부터 예측한다 (과거 값을 안 쓰는 direct 모델만, 실측이 늦는 태양광·풍력용).
    model_asof ("YYYY-MM", 수요만) 를 주면 forecast_api 의 그 달 백테스트 모델로 예측한다
    (v4 확률표용, scripts/build_scenario_v4.py). None 이면 서빙 모델.
    """
    end = end.astimezone(KST)
    payload = {
        "start_date": (end - timedelta(days=cfg.history_days)).date().isoformat(),
        "end_date": end.strftime("%Y-%m-%d %H:%M:%S"),
        "target": "all" if set(targets) == set(TARGETS) else targets[0],
        "horizon_hours": cfg.steps,
    }
    if len(targets) != 1 and set(targets) != set(TARGETS):
        raise ValueError(f"target 은 하나 또는 세 개 모두여야 한다: {targets}")
    if model_asof is not None:
        payload["model_asof"] = model_asof
    if model is not None:
        payload["model"] = model
    if start_at_end_date:
        payload["start_at_end_date"] = True
    if weather == "forecast":
        if weather_points is None:
            times = [end + h * HOUR for h in range(1, cfg.steps + 1)]
            weather_points = weather_forecast.weather_override(times, end)
        payload["weather_override"] = weather_points
    elif weather not in ("forecast", "observed"):
        raise ValueError(f"weather 는 forecast / observed: {weather}")
    try:
        body = _post(payload, cfg.timeout_s)
    except (OSError, ValueError) as e:  # 연결 실패·타임아웃·HTTP 오류·JSON 아님
        raise ForecastUnavailableError(f"forecast_api 호출 실패: {e}") from e
    if "weather_override" in payload:
        for target in targets:
            used = body.get("forecasts", {}).get(target, {}).get("weather_input")
            if used != "forecast":  # 옛 forecast_api 는 모르는 필드를 조용히 버린다
                raise WeatherForecastError(
                    f"forecast_api 가 {target} 에 예보 기상을 쓰지 않았다 ({used})")
    out = {}
    try:
        for target in targets:
            points = body["forecasts"][target]["points"]
            if len(points) < cfg.steps:
                raise ForecastUnavailableError(f"{target} 예측이 {len(points)}시간뿐이다")
            out[target] = TargetForecast(
                times=[_to_kst(p["datetime"]) for p in points],
                predicted=[float(p["predicted"]) for p in points],
                # forecast_api 가 소수 1자리로 반올림해 보내므로 차이도 1자리로 맞춘다
                margin=[round(float(p["upper_bound"]) - float(p["predicted"]), 1) for p in points],
            )
    except (KeyError, TypeError, ValueError) as e:
        raise ForecastUnavailableError(f"forecast_api 응답 형식 오류: {e!r}") from e
    return out


def decision_time(data_end: datetime, lead_h: int) -> datetime:
    """data_end 이전의 가장 늦은 결정 시각. 결정 시각 + lead 가 자정이 되도록 고른다."""
    hour = (-lead_h) % 24
    cut = data_end.replace(hour=hour, minute=0, second=0, microsecond=0)
    return cut if cut <= data_end else cut - timedelta(days=1)


def latest_base(now: datetime | None = None, cfg: ForecastConfig | None = None) -> ScenarioProfile:
    """가장 최근 계획일의 기준 예측 + 90% 구간 반폭. 못 만들면 ForecastUnavailableError.

    plan_day_basis 가 demand 면 수요 데이터 기준 (보통 내일) 으로, 태양광·풍력은 과거 발전량 없이
    renewable_model + 전날 예보 기상으로 예측한다 (태양광·풍력 실측은 약 4주 늦게 들어온다).
    그게 안 되면 (예보·forecast_api 실패) 세 target 공통 데이터 기준으로 폴백한다.
    """
    cfg = cfg or load_config()
    now = (now or datetime.now(KST)).astimezone(KST).replace(minute=0, second=0, microsecond=0)
    if cfg.plan_day_basis == "demand":
        try:
            return _realtime_base(now, cfg)
        except (ForecastUnavailableError, WeatherForecastError) as e:
            logger.warning("수요 기준 실시간 기준 예측을 못 만들어 세 target 공통 기준으로 "
                           "한다: %s", e)
    return _common_base(now, cfg)


def _window(series: dict[str, TargetForecast], start: datetime, cfg: ForecastConfig) -> slice:
    """issued + 1h 부터의 예측에서 계획일 0~23시 구간. 시각이 안 맞으면 ForecastUnavailableError."""
    first = cfg.lead_h - 1  # issued + 1h 가 0번째 → issued + lead 가 (lead - 1)번째
    window = slice(first, first + cfg.horizon_h)
    expected = [start + h * HOUR for h in range(cfg.horizon_h)]
    for target, ser in series.items():
        if ser.times[window] != expected:
            got = ser.times[first].isoformat()
            raise ForecastUnavailableError(
                f"{target} 예측 구간이 {start.isoformat()} 부터가 아니다 ({got})")
    return window


def _temperatures(points: list[dict] | None, window: slice) -> list[float] | None:
    """weather_override 에서 계획일 구간의 기온 (℃). 예보가 없거나 기온이 빠졌으면 None."""
    if points is None:
        return None
    part = points[window]
    if any(p.get("temperature_c") is None for p in part):
        return None
    return [float(p["temperature_c"]) for p in part]


def _profile(series: dict[str, TargetForecast], window: slice, start: datetime,
             issued: datetime, weather: str, renewable_model: str,
             points: list[dict] | None = None) -> ScenarioProfile:
    def part(target: str, field: str, floor: bool = False) -> list[float]:
        values = getattr(series[target], field)[window]
        # 태양광·풍력의 음수 예측은 출력 0 으로 본다
        return [max(v, 0.0) for v in values] if floor else list(values)

    return ScenarioProfile(
        demand_mw=part("demand", "predicted"),
        solar_mw=part("solar", "predicted", floor=True),
        wind_mw=part("wind", "predicted", floor=True),
        demand_margin_mw=part("demand", "margin"),
        solar_margin_mw=part("solar", "margin"),
        wind_margin_mw=part("wind", "margin"),
        start=start,
        issued_at=issued,
        source="forecast_api",
        weather_input=weather,
        renewable_model=renewable_model,
        temperature_c=_temperatures(points, window),
    )


def _realtime_base(now: datetime, cfg: ForecastConfig) -> ScenarioProfile:
    """수요 데이터 기준 계획일. 태양광·풍력은 실측 없이 renewable_model + 전날 예보."""
    if cfg.weather_input != "forecast":
        raise WeatherForecastError(
            "실시간 기준은 태양광·풍력에 예보 기상이 필요하다 (weather_input)")
    probe = fetch(now, cfg, targets=("demand",))
    issued = decision_time(probe["demand"].times[0] - HOUR, cfg.lead_h)
    start = issued + timedelta(hours=cfg.lead_h)
    logger.info("Day-ahead 기준 예측 (수요 기준): 데이터 %s 까지 → 계획일 %s", issued, start.date())
    points = weather_forecast.weather_override(
        [issued + h * HOUR for h in range(1, cfg.steps + 1)], issued)
    series = fetch(issued, cfg, targets=("demand",), weather="forecast", weather_points=points)
    for target in ("solar", "wind"):
        series |= fetch(issued, cfg, targets=(target,), weather="forecast", weather_points=points,
                        model=cfg.renewable_model, start_at_end_date=True)
    window = _window(series, start, cfg)
    return _profile(series, window, start, issued, "forecast", cfg.renewable_model, points)


def _common_base(now: datetime, cfg: ForecastConfig) -> ScenarioProfile:
    """세 target 이 모두 있는 가장 최근 계획일 (태양광·풍력은 서빙 모델 = 과거 발전량 사용)."""
    probe = fetch(now, cfg)
    data_end = min(probe[t].times[0] for t in TARGETS) - HOUR  # 세 target 공통의 데이터 끝
    issued = decision_time(data_end, cfg.lead_h)
    start = issued + timedelta(hours=cfg.lead_h)
    logger.info("Day-ahead 기준 예측: 데이터 %s 까지 → 계획일 %s (lead %dh)",
                issued, start.date(), cfg.lead_h)

    weather, points = cfg.weather_input, None
    try:
        if weather == "forecast":
            points = weather_forecast.weather_override(
                [issued + h * HOUR for h in range(1, cfg.steps + 1)], issued)
        series = fetch(issued, cfg, weather=weather, weather_points=points)
    except WeatherForecastError as e:
        logger.warning("기상 예보를 받지 못해 관측 기상으로 예측한다: %s", e)
        weather, points = "observed", None
        series = fetch(issued, cfg, weather=weather)
    window = _window(series, start, cfg)
    return _profile(series, window, start, issued, weather, "lstm", points)


def cached_latest_base(now: datetime | None = None) -> ScenarioProfile:
    """latest_base 를 시(時) 단위로 캐시한다. 못 만들면 ForecastUnavailableError (캐시하지 않음).

    결정 시각이 시 단위로만 바뀌므로 같은 시간 안의 호출은 결과가 같다. 대시보드는 MILP 를
    ESS 모드별로 여러 번 부르고 VSS 미리 계산도 같은 예측을 쓰므로, forecast_api 를 매번
    두 번씩 부르지 않도록 한 번 받은 예측을 같이 쓴다. 락으로 동시 호출을 한 번으로 묶는다.

    같은 계획일이면 그 계획일의 첫 기준 예측을 계속 쓴다. 결정 시점 이전 데이터가 늦게 들어오거나
    고쳐지면 같은 "11시까지 데이터" 라도 예측이 달라져, 1시간마다 다시 푸는 VSS 타일과 계획일마다
    한 번 푸는 Two-Stage 탭·MILP 가 서로 다른 숫자를 보였다 (12/4 계획: 11.83% vs 11.32%).
    서버를 다시 띄우면 그때 받은 예측이 새 첫 예측이 된다.
    """
    key = (now or datetime.now(KST)).astimezone(KST).replace(minute=0, second=0, microsecond=0)
    with _CACHE_LOCK:
        if key not in _CACHE:
            profile = latest_base(key)
            if profile.start in _PLAN_DAY:
                profile = _PLAN_DAY[profile.start]
            else:
                _PLAN_DAY.clear()  # 지난 계획일은 다시 쓰지 않는다
                _PLAN_DAY[profile.start] = profile
            _CACHE.clear()  # 지난 시간 예측은 다시 쓰지 않는다
            _CACHE[key] = profile
        return _CACHE[key]


def resolve_base(now: datetime | None = None) -> ScenarioProfile:
    """forecast_api 기준 예측. 쓸 수 없으면 config 의 base_profile (source="config")."""
    try:
        return cached_latest_base(now)
    except ForecastUnavailableError as e:
        logger.warning("forecast_api 기준 예측을 쓸 수 없어 base_profile 로 폴백한다: %s", e)
        return DEFAULT_BASE
