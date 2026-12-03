"""forecast_api 연동(dispatch_api/forecast_client.py) 단위 테스트. HTTP 는 가짜로 바꾼다."""

import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shared.schemas import ScenarioProfile

DISPATCH_DIR = Path(__file__).resolve().parents[1] / "services" / "dispatch_api"


def _load(name: str):
    if str(DISPATCH_DIR) not in sys.path:
        sys.path.insert(0, str(DISPATCH_DIR))
    spec = importlib.util.spec_from_file_location(name, DISPATCH_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fc = _load("forecast_client")
CFG = fc.ForecastConfig(history_days=365, horizon_h=24, lead_h=13, timeout_s=1.0,
                        weather_input="observed", plan_day_basis="all", renewable_model="lightgbm")
VALUES = {"demand": 50000.0, "solar": -2.0, "wind": 300.0}
MARGIN = {"demand": 4000.0, "solar": 500.0, "wind": 200.0}


def fake_forecast_api(
    data_end: dict[str, datetime], seen: list | None = None, n: int | None = None
):
    """forecast_api 흉내: target 마다 min(end_date, 데이터 끝) + 1h 부터 horizon_hours 시간."""

    def post(payload, timeout_s):
        if seen is not None:
            seen.append(payload)
        end = datetime.fromisoformat(payload["end_date"])
        out = {}
        for t in fc.TARGETS:
            first = min(end, data_end[t]) + timedelta(hours=1)
            out[t] = {"points": [
                {"datetime": (first + timedelta(hours=h)).isoformat(), "predicted": VALUES[t],
                 "lower_bound": max(VALUES[t] - MARGIN[t], 0.0),
                 "upper_bound": VALUES[t] + MARGIN[t]}
                for h in range(n or payload["horizon_hours"])
            ]}
        return {"forecasts": out}

    return post


def test_day_ahead_window_from_latest_common_data(monkeypatch) -> None:
    # 수요는 11/2 오전까지, 태양광·풍력은 9/27 23시까지 데이터가 있는 상황
    ends = {"demand": datetime(2026, 11, 2, 9), "solar": datetime(2026, 9, 27, 23),
            "wind": datetime(2026, 9, 27, 23)}
    seen = []
    monkeypatch.setattr(fc, "_post", fake_forecast_api(ends, seen))
    base = fc.latest_base(datetime(2026, 11, 3, 10, 30, tzinfo=fc.KST), CFG)

    assert [p["end_date"] for p in seen] == ["2026-11-03 10:00:00", "2026-09-27 11:00:00"]
    assert seen[-1]["horizon_hours"] == 36 and seen[-1]["start_date"] == "2025-09-27"
    assert base.issued_at == datetime(2026, 9, 27, 11, tzinfo=fc.KST)  # 전날 11시 데이터로
    assert base.start == datetime(2026, 9, 28, 0, tzinfo=fc.KST)       # 13~36시간 뒤 = 9/28 하루
    assert base.source == "forecast_api" and len(base.demand_mw) == 24
    assert base.demand_margin_mw == [4000.0] * 24
    assert base.solar_margin_mw == [500.0] * 24  # lower 가 0 에서 잘려도 반폭은 upper - 예측
    assert min(base.solar_mw) == 0.0             # 음수 예측은 0


def test_decision_time_rolls_back_a_day() -> None:
    assert fc.decision_time(datetime(2026, 9, 27, 23), 13) == datetime(2026, 9, 27, 11)
    assert fc.decision_time(datetime(2026, 9, 27, 11), 13) == datetime(2026, 9, 27, 11)
    assert fc.decision_time(datetime(2026, 9, 27, 10), 13) == datetime(2026, 9, 26, 11)
    assert fc.decision_time(datetime(2026, 9, 27, 5), 24) == datetime(2026, 9, 27, 0)


def test_misaligned_or_short_raises(monkeypatch) -> None:
    ends = {t: datetime(2026, 9, 27, 23) for t in fc.TARGETS}
    now = datetime(2026, 9, 28, 12, tzinfo=fc.KST)
    monkeypatch.setattr(fc, "_post", fake_forecast_api(ends, n=10))  # 36시간보다 짧다
    with pytest.raises(fc.ForecastUnavailableError):
        fc.latest_base(now, CFG)

    def drifting(payload, timeout_s):  # 다시 불러도 태양광만 하루 늦게 시작한다
        body = fake_forecast_api(ends)(payload, timeout_s)
        for p in body["forecasts"]["solar"]["points"]:
            p["datetime"] = (datetime.fromisoformat(p["datetime"]) + timedelta(days=1)).isoformat()
        return body

    monkeypatch.setattr(fc, "_post", drifting)
    with pytest.raises(fc.ForecastUnavailableError):
        fc.latest_base(now, CFG)
    monkeypatch.setattr(fc, "_post", lambda p, t: {"forecasts": {}})
    with pytest.raises(fc.ForecastUnavailableError):
        fc.latest_base(now, CFG)


def test_resolve_base_falls_back_to_config(monkeypatch) -> None:
    monkeypatch.setenv("FORECAST_URL", "http://127.0.0.1:9")  # 닫힌 포트
    base = fc.resolve_base(datetime(2026, 11, 2, tzinfo=fc.KST))
    assert base.source == "config" and base.start is None and base.demand_margin_mw is None
    assert base.demand_mw == fc.DEFAULT_BASE.demand_mw


def test_repo_config() -> None:
    cfg = fc.load_config()
    assert cfg.horizon_h == 24 and cfg.lead_h == 13 and cfg.steps == 36
    assert cfg.history_days >= 365 and cfg.timeout_s > 0


# ── 예측 구간 기상 (weather_input) ───────────────────────────────────────────


def _echo_weather_api(seen: list, honor: bool = True):
    """weather_override 를 받으면 수요에 weather_input="forecast" 를 적어 돌려주는 forecast_api.

    honor=False 면 옛 forecast_api 처럼 모르는 필드를 버린다 (weather_input 없음).
    """
    ends = {t: datetime(2026, 11, 2, 11) for t in fc.TARGETS}
    inner = fake_forecast_api(ends, seen)

    def post(payload, timeout_s):
        body = inner(payload, timeout_s)
        if honor:
            for t, f in body["forecasts"].items():
                used = "weather_override" in payload  # 지점별 예보가 다 있으면 세 target 모두 쓴다
                f["weather_input"] = "forecast" if used else "observed"
        return body

    return post


def test_forecast_weather_is_sent_with_horizon_times(monkeypatch) -> None:
    from dataclasses import replace

    seen, asked = [], []

    def override(times, decision):
        asked.append((times, decision))
        return [{"datetime": t.isoformat(), "temperature_c": 10.0, "irradiance": 0.0}
                for t in times]

    monkeypatch.setattr(fc.weather_forecast, "weather_override", override)
    monkeypatch.setattr(fc, "_post", _echo_weather_api(seen))
    base = fc.latest_base(datetime(2026, 11, 2, 12, tzinfo=fc.KST),
                          replace(CFG, weather_input="forecast"))
    assert base.weather_input == "forecast"
    assert "weather_override" not in seen[0]  # 데이터 끝을 알아내는 첫 호출에는 안 보낸다
    times, decision = asked[-1]
    assert decision == datetime(2026, 11, 2, 11, tzinfo=fc.KST)
    assert times[0] == decision + fc.HOUR and len(times) == CFG.steps  # 결정 시각 + 1h 부터 36시간
    assert len(seen[-1]["weather_override"]) == CFG.steps
    assert base.temperature_c == [10.0] * CFG.horizon_h  # 시나리오 v4 기온 무게용


@pytest.mark.parametrize("honor", [True, False], ids=["no-forecast", "old-forecast-api"])
def test_forecast_weather_falls_back_to_observed(monkeypatch, honor) -> None:
    """예보를 못 받거나, forecast_api 가 예보를 안 썼으면 관측 기상으로 다시 받고 그렇게 적는다."""
    from dataclasses import replace

    seen = []

    def override(times, decision):
        if honor:
            raise fc.WeatherForecastError("Open-Meteo 응답 없음")
        return [{"datetime": t.isoformat(), "temperature_c": 10.0} for t in times]

    monkeypatch.setattr(fc.weather_forecast, "weather_override", override)
    monkeypatch.setattr(fc, "_post", _echo_weather_api(seen, honor=honor))
    base = fc.latest_base(datetime(2026, 11, 2, 12, tzinfo=fc.KST),
                          replace(CFG, weather_input="forecast"))
    assert base.weather_input == "observed"
    assert "weather_override" not in seen[-1]
    assert base.temperature_c is None  # 전날 예보 기온이 없다


def test_fetch_passes_model_asof(monkeypatch) -> None:
    """백테스트 모델(model_asof)을 지정하면 요청에 싣는다. 안 주면 싣지 않는다 (서빙 모델)."""
    seen = []
    ends = {t: datetime(2026, 11, 2, 11) for t in fc.TARGETS}
    monkeypatch.setattr(fc, "_post", fake_forecast_api(ends, seen))
    end = datetime(2026, 11, 2, 11, tzinfo=fc.KST)
    fc.fetch(end, CFG, targets=("demand",), model_asof="2026-11")
    fc.fetch(end, CFG, targets=("demand",))
    assert seen[0]["model_asof"] == "2026-11" and "model_asof" not in seen[1]



# ── 실시간 Day-ahead (plan_day_basis: demand) ────────────────────────────────


def _realtime_api(seen: list, fail_target: str | None = None):
    """수요는 오늘 오전까지, 태양광·풍력은 한 달 전까지 데이터가 있는 forecast_api.

    start_at_end_date 면 데이터 끝과 상관없이 end_date + 1h 부터 예측하고, weather_override 를
    받으면 그 target 의 weather_input 을 forecast 로 적는다.
    """
    ends = {"demand": datetime(2026, 12, 3, 12), "solar": datetime(2026, 11, 4, 23),
            "wind": datetime(2026, 11, 4, 23)}

    def post(payload, timeout_s):
        seen.append(payload)
        if fail_target and payload["target"] == fail_target:
            raise OSError("HTTP Error 500")
        end = datetime.fromisoformat(payload["end_date"])
        out = {}
        for t in fc.TARGETS:
            first = (end if payload.get("start_at_end_date") else min(end, ends[t])) + fc.HOUR
            out[t] = {"weather_input": "forecast" if "weather_override" in payload else "observed",
                      "points": [
                          {"datetime": (first + h * fc.HOUR).isoformat(), "predicted": VALUES[t],
                           "lower_bound": max(VALUES[t] - MARGIN[t], 0.0),
                           "upper_bound": VALUES[t] + MARGIN[t]}
                          for h in range(payload["horizon_hours"])]}
        return {"forecasts": out}

    return post


def test_realtime_base_plans_tomorrow_from_demand_data(monkeypatch) -> None:
    """계획일은 수요 데이터 기준 (내일). 태양광·풍력은 실측 없이 LightGBM + 전날 예보로 받는다."""
    from dataclasses import replace

    seen, built = [], []

    def override(times, decision):
        built.append(decision)
        return [{"datetime": t.isoformat(), "temperature_c": t.day * 100.0 + t.hour}
                for t in times]

    monkeypatch.setattr(fc.weather_forecast, "weather_override", override)
    monkeypatch.setattr(fc, "_post", _realtime_api(seen))
    cfg = replace(CFG, weather_input="forecast", plan_day_basis="demand")
    base = fc.latest_base(datetime(2026, 12, 3, 14, tzinfo=fc.KST), cfg)

    assert base.issued_at == datetime(2026, 12, 3, 11, tzinfo=fc.KST)
    assert base.start == datetime(2026, 12, 4, 0, tzinfo=fc.KST)  # 오늘 11시 결정 → 내일 계획
    assert base.weather_input == "forecast" and base.renewable_model == "lightgbm"
    renew = [p for p in seen if p["target"] in ("solar", "wind")]
    assert {p["target"] for p in renew} == {"solar", "wind"}
    assert all(p["model"] == "lightgbm" and p["start_at_end_date"] for p in renew)
    assert all("weather_override" in p for p in renew)
    assert built == [base.issued_at]  # 예보는 한 번만 받아 세 target 이 같이 쓴다
    assert base.temperature_c == [400.0 + h for h in range(24)]  # 계획일 12/4 0~23시


def test_realtime_base_falls_back_to_common_basis(monkeypatch) -> None:
    """태양광·풍력을 못 받으면 예전처럼 세 target 공통 데이터 기준 (계획일이 늦어진다)."""
    from dataclasses import replace

    seen = []
    monkeypatch.setattr(fc.weather_forecast, "weather_override",
                        lambda times, decision: [{"datetime": t.isoformat()} for t in times])
    monkeypatch.setattr(fc, "_post", _realtime_api(seen, fail_target="wind"))
    cfg = replace(CFG, weather_input="forecast", plan_day_basis="demand")
    base = fc.latest_base(datetime(2026, 12, 3, 14, tzinfo=fc.KST), cfg)
    assert base.start == datetime(2026, 11, 5, 0, tzinfo=fc.KST)  # 태양광·풍력 데이터 끝 기준
    assert base.renewable_model == "lstm"


def test_cached_latest_base_keeps_first_forecast_per_plan_day(monkeypatch) -> None:
    """Day-ahead 결정은 계획일마다 한 번.

    같은 계획일이면 늦게 들어온 데이터로 예측이 바뀌어도 처음 기준 예측을 그대로 쓴다
    (MILP·VSS 타일·Two-Stage 탭이 같은 숫자를 보게).
    """
    def profile(day: int, demand: float) -> ScenarioProfile:
        return ScenarioProfile(demand_mw=[demand] * 24, solar_mw=[0.0] * 24, wind_mw=[0.0] * 24,
                               start=datetime(2026, 12, day, tzinfo=fc.KST),
                               source="forecast_api")

    answers = iter([profile(4, 100.0), profile(4, 120.0), profile(5, 130.0)])
    monkeypatch.setattr(fc, "latest_base", lambda now: next(answers))
    monkeypatch.setattr(fc, "_CACHE", {})
    monkeypatch.setattr(fc, "_PLAN_DAY", {})
    at = datetime(2026, 12, 3, 11, 30, tzinfo=fc.KST)
    assert fc.cached_latest_base(at).demand_mw[0] == 100.0
    assert fc.cached_latest_base(at + timedelta(hours=1)).demand_mw[0] == 100.0  # 같은 계획일
    nxt = fc.cached_latest_base(at + timedelta(days=1))
    assert nxt.demand_mw[0] == 130.0 and nxt.start.day == 5  # 계획일이 바뀌면 새 예측
