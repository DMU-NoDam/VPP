"""전날 기상 예보(dispatch_api/weather_forecast.py). Open-Meteo·collector HTTP 는 가짜로 바꾼다."""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest

DISPATCH_DIR = Path(__file__).resolve().parents[1] / "services" / "dispatch_api"
if str(DISPATCH_DIR) not in sys.path:
    sys.path.insert(0, str(DISPATCH_DIR))
_spec = importlib.util.spec_from_file_location("weather_forecast",
                                               DISPATCH_DIR / "weather_forecast.py")
wf = importlib.util.module_from_spec(_spec)
sys.modules["weather_forecast"] = wf
_spec.loader.exec_module(wf)

KST = timezone(timedelta(hours=9))
# 지점 1·2 는 좌표가 있고 3 은 없다. 일사량은 지점 1 만, 풍력은 지점 1·3 (3 은 좌표 없음)
CFG = wf.WeatherConfig(url="http://fake", lead_days=2, timeout_s=1.0,
                       stations={1: (37.0, 127.0), 2: (35.0, 129.0)},
                       temperature_stations=(1, 2, 3), irradiance_stations=(1,), offset_days=2,
                       retries=3, retry_wait_s=0.5, wind_stations=(1, 3))


def _locations(first: str, hours: int, temps: list[float], rads: list[float],
               winds: tuple[float, ...] = (5.0, 9.0)) -> list[dict]:
    times = list(pd.date_range(first, periods=hours, freq="h").strftime("%Y-%m-%dT%H:%M"))
    return [{"hourly": {"time": times, "temperature_2m_previous_day2": [t] * hours,
                        "shortwave_radiation_previous_day2": [r] * hours,
                        "wind_speed_10m_previous_day2": [w] * hours}}
            for t, r, w in zip(temps, rads, winds)]


def test_repo_config_loads() -> None:
    cfg = wf.load_config()
    assert cfg.lead_days == 2 and len(cfg.temperature_stations) == 13
    assert set(cfg.irradiance_stations) <= set(cfg.stations)  # 일사량 지점은 모두 좌표가 있다
    assert {216, 185, 188}.isdisjoint(cfg.stations)          # 태백·고산·성산은 좌표 없음
    assert cfg.wind_stations == (100, 216, 277, 185, 188, 252)  # forecast_api WIND_STATIONS


def test_fetch_forecast_converts_radiation(monkeypatch) -> None:
    seen = []

    def get_json(url, params, timeout_s):
        seen.append(params)
        return _locations("2026-11-03 00:00", 24, [10.0, 20.0], [500.0, 0.0])

    monkeypatch.setattr(wf, "_get_json", get_json)
    out = wf.fetch_forecast(datetime(2026, 11, 3), datetime(2026, 11, 3, 23), CFG)
    assert seen[0]["latitude"] == "37.0,35.0" and "previous_day2" in seen[0]["hourly"]
    assert "wind_speed_10m_previous_day2" in seen[0]["hourly"]
    assert seen[0]["wind_speed_unit"] == "ms"
    assert out[(2, "wind_speed")].iloc[0] == 9.0
    assert out[(1, "irradiance")].iloc[0] == pytest.approx(1.8)  # 500 W/m² x 1h = 1.8 MJ/m²
    assert out[(2, "temperature_c")].iloc[5] == 20.0


def test_observed_offsets_use_only_past_observations(monkeypatch) -> None:
    seen = []

    def rows(url, name, start=None, end=None, limit=None):
        seen.append((name, start, end))
        out = []
        for h in range(48):
            ts = (datetime(2026, 11, 1) + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S")
            # 지점 3 은 지점 1·2 평균(11)보다 9 높다 → 13 지점 평균 - 좌표 지점 평균 = 14 - 11 = 3
            # 풍속: 좌표 없는 지점 3 은 좌표 있는 풍력 지점(1) 보다 2 m/s 세다
            out += [{"observed_at": ts, "station_id": "1", "temperature_c": 10.0,
                     "wind_speed_ms": 4.0},
                    {"observed_at": ts, "station_id": "2", "temperature_c": 12.0,
                     "wind_speed_ms": 1.0},
                    {"observed_at": ts, "station_id": "3", "temperature_c": 20.0,
                     "wind_speed_ms": 6.0}]
        out.append({"observed_at": "2026-11-01 05:00:00", "station_id": "3", "temperature_c": -99,
                    "wind_speed_ms": -99})
        return out

    monkeypatch.setattr(wf, "fetch_dataset", rows)
    temp, wind = wf.observed_offsets(datetime(2026, 11, 3), CFG)
    assert temp.tolist() == pytest.approx([3.0] * 24)  # -99 결측 코드는 버린다
    assert set(wind) == {3} and wind[3].tolist() == pytest.approx([2.0] * 24)
    assert seen[0][1] == "2026-11-01 00:00:00" and seen[0][2] == "2026-11-02 23:59:59"


def _offsets(temp: float, wind3: float):
    return lambda decision, cfg: (pd.Series([temp] * 24, index=range(24)),
                                  {3: pd.Series([wind3] * 24, index=range(24))})


def test_weather_override_combines_forecast_and_offset(monkeypatch) -> None:
    monkeypatch.setattr(wf, "_get_json", lambda url, params, timeout_s:
                        _locations("2026-11-02 12:00", 36, [10.0, 20.0], [100.0, 900.0]))
    monkeypatch.setattr(wf, "observed_offsets", _offsets(0.5, 2.0))
    times = [datetime(2026, 11, 2, 12, tzinfo=KST) + timedelta(hours=h) for h in range(36)]
    got = wf.weather_override(times, datetime(2026, 11, 2, 11, tzinfo=KST), CFG)
    assert len(got) == 36 and got[0]["datetime"] == "2026-11-02T12:00:00+09:00"
    assert got[0]["temperature_c"] == pytest.approx(15.5)  # (10 + 20) / 2 + 0.5
    assert got[0]["irradiance"] == pytest.approx(0.36)     # 지점 1 만: 100 W/m² → 0.36 MJ/m²
    assert got[0]["irradiance_1"] == pytest.approx(0.36)   # 태양광 지점별 (forecast_api 컬럼 이름)
    # 풍속: 지점 1 은 예보 5, 좌표 없는 지점 3 은 좌표 있는 풍력 지점 예보 평균(5) + 관측 차이 2
    assert got[0]["wind_speed_1"] == 5.0 and got[0]["wind_speed_3"] == pytest.approx(7.0)
    assert got[0]["wind_speed"] == pytest.approx(6.0)


def test_weather_override_rejects_missing_hours(monkeypatch) -> None:
    monkeypatch.setattr(wf, "_get_json", lambda url, params, timeout_s:
                        _locations("2026-11-02 12:00", 10, [10.0, 20.0], [0.0, 0.0]))
    monkeypatch.setattr(wf, "observed_offsets", _offsets(0.0, 0.0))
    times = [datetime(2026, 11, 2, 12, tzinfo=KST) + timedelta(hours=h) for h in range(36)]
    with pytest.raises(wf.WeatherForecastError, match="빈 시각"):
        wf.weather_override(times, datetime(2026, 11, 2, 11, tzinfo=KST), CFG)


def test_get_json_retries_after_timeout(monkeypatch) -> None:
    """Open-Meteo 가 한두 번 시간 초과돼도 다시 시도해 받는다 (365일 확률표 계산 중 실제로 났다)."""
    import io

    calls, waits = [], []

    def urlopen(url, timeout):
        calls.append(url)
        if len(calls) < 3:
            raise TimeoutError("The read operation timed out")
        return io.BytesIO(b'{"ok": 1}')

    monkeypatch.setattr(wf.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(wf.time, "sleep", waits.append)
    assert wf._get_json("http://fake", {"a": 1}, CFG) == {"ok": 1}
    assert len(calls) == 3 and waits == [0.5, 0.5]


def test_get_json_gives_up_after_retries(monkeypatch) -> None:
    calls = []

    def urlopen(url, timeout):
        calls.append(url)
        raise TimeoutError("timed out")

    monkeypatch.setattr(wf.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(wf.time, "sleep", lambda s: None)
    with pytest.raises(wf.WeatherForecastError, match="3번"):
        wf._get_json("http://fake", {}, CFG)
    assert len(calls) == 3
