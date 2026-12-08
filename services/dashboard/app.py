"""dashboard — 통합 관제 대시보드 (Streamlit :8501).

화면만 그린다. 설정 로드·REST 호출·계산은 logic.py 에 있고, 판정 기준과 목업 설비값은
config/dashboard.yaml 에 있다.

페이지 구성:
    통합 관제      3D 전력망 한 화면 (page_vpp_view) — 수급 게이지·알람, Merit Order,
                   최적화 결과, 탄소 추이, ESS, 위기 시나리오 (CLAUDE.md 최종 결과물 4·기능 요구 10)
                   예전 2D 화면 page_overview 는 메뉴에서 뺐다 (코드만 남음)
    분석 상세      168h 예측·성능 지표, 최적화 상세, 위기 시나리오 게이지,
                   탄소 감축 방법·배출 내역·비용–탄소 Pareto(요청 시)
    시간대 데이터  KPX 실측, 출력 히트맵, 시간대 상세표·CSV
    Two-Stage 테스트 page_stochastic_test.py — RP·EV·EEV·WS 비교, VSS 판정
사이드바의 관측 시각·조정값은 앞의 세 페이지가 함께 쓴다 (main 에서 한 번 그린다).

데이터 출처 (모두 REST, 다른 서비스 코드는 import 하지 않는다):
    collector     GET  /data/{name}                    실측 수요·공급능력·발전원별 출력·SMP
                                                       (수요·공급능력·예비율 게이지,
                                                       Merit Order 실측 발전 믹스)
    forecast_api  GET  /health                         연결 상태
                  POST /api/v1/forecast                168h 수요 예측·90% PI (분석 상세)
    dispatch_api  GET  /health                         연결 상태
                  POST /api/v1/dispatch/milp           MILP 절감률·비용·제약 (cost 모드),
                                                       ESS 충방전·피크 감소 (peak_shaving 모드),
                                                       탄소 ESS 전/후·Rule-based 대비 (use_ess 끔),
                                                       탄소 감축 계획 (carbon_reduction 블록)
                  POST /api/v1/dispatch/pareto         비용–탄소 Pareto (분석 상세에서 요청 시)
                  GET  /api/v1/dispatch/stochastic/latest  VSS (미리 계산, StochasticLatest)
응답이 없거나 계약이 아직 없는 패널은 목업으로 그린다. 서비스 응답을 쓴 패널에는 LIVE,
목업으로 그린 패널에는 목업 태그를 단다 (ui.source_tag, ui.mock_tag).

위기 시나리오는 collector 실측 하루(수요·공급능력·태양광)에 시나리오를 적용한 예비율이다
(시나리오별 재급전은 dispatch_api 에 아직 없다). 수급 게이지의 공급능력·예비율은 collector
power_demand 의 supply_mw 실측을 쓰고, collector 가 supply_mw 를 주지 않으면 목업으로 돌아간다.
MILP 계획은 forecast_api Day-ahead 예측(못 받으면 수집 데이터의 최신 연속 24h) 기준이라 관측
시각과 다른 날일 수 있어 실시간 게이지에 바로 쓰지 않았다. 어느 수요로 풀었는지는 최적화 상세에
적는다.
"""

from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
import streamlit.components.v1 as components
from pandas.io.formats.style import Styler
from plotly.subplots import make_subplots
from streamlit.delta_generator import DeltaGenerator

import analysis_view
import logic
import page_analysis_view as an_page
import page_stochastic_test
import page_vpp_view as vpp_page  # 같은 이름의 페이지 함수(page_vpp_view)와 겹치지 않게
import vpp_view
from logic import API_PREFIX, ApiResult, Settings
from ui import (
    C_BG,
    C_BLUE,
    C_BRIGHT,
    C_CARD,
    C_GREEN,
    C_INDIGO,
    C_ORANGE,
    C_RED,
    C_TEXT,
    C_YELLOW,
    CFG,
    HEAT_SCALE,
    badge,
    compact,
    fetch_health,
    gauge_label,
    get_settings,
    inject_custom_css,
    kpi_badge,
    mock_tag,
    panel_title,
    pw,
    source_tag,
    style_dark,
    ton,
    won,
)

# 발전원 코드 → 색 (logic 목업 설비와 같은 코드)
FUEL_COLOR = {
    "nuclear": "#a78bfa",
    "hydro": "#3b82f6",
    "solar": "#facc15",
    "wind": "#2dd4bf",
    "coal": "#64748b",
    "lng": "#fb923c",
}
# collector trading_by_fuel 의 발전원 코드 → 표시 이름
COLLECTOR_FUEL_KO = {
    "nuclear": "원자력", "bituminous_coal": "유연탄", "anthracite": "국내탄", "lng": "가스",
    "oil": "유류", "hydro": "수력", "pumped": "양수", "solar": "태양광", "wind": "풍력",
    "renewable": "신재생",
}
# collector trading_by_fuel 발전원 색 (실측 발전 믹스). 6종과 겹치는 건 FUEL_COLOR 와 같게
COLLECTOR_FUEL_COLOR = {
    "nuclear": FUEL_COLOR["nuclear"], "bituminous_coal": FUEL_COLOR["coal"],
    "anthracite": "#475569", "lng": FUEL_COLOR["lng"], "oil": "#f472b6",
    "hydro": FUEL_COLOR["hydro"], "pumped": "#93c5fd", "solar": FUEL_COLOR["solar"],
    "wind": FUEL_COLOR["wind"], "renewable": "#5eead4",
}
# MILP 계획 스택에만 있는 항목 (logic.milp_fuel_stack)
PLAN_EXTRA_KO = {"ess_discharge": "ESS 방전", "ess_charge": "ESS 충전", "unknown": "기타"}
PLAN_EXTRA_COLOR = {"ess_discharge": "#e879f9", "ess_charge": "#a21caf", "unknown": C_TEXT}


@dataclass(frozen=True)
class ChartStyle:
    """차트 계열 색·표기 묶음. 통합 관제는 OVERVIEW_STYLE, 나머지 페이지는 BASE_STYLE 로 그린다."""

    fuel_ramp: tuple[str, str] | None  # (어두운 끝, 밝은 끝). None 이면 발전원마다 정해진 색
    ess_discharge: str    # Merit Order 스택의 ESS 방전
    ess_charge: str       # Merit Order 스택의 ESS 충전
    carbon: str           # 탄소 주 계열
    bar_discharge: str    # ESS 차트 방전 막대
    bar_charge: str       # ESS 차트 충전 막대
    soc: str              # ESS 차트 SoC 선
    charge_hatch: bool    # 충전을 빗금으로 구분 (방전과 같은 색일 때)
    smooth: bool          # 선을 곡선으로 (False 면 값 사이를 직선으로 잇는다)
    gradient: bool        # 선 아래를 그라데이션으로 (False 면 옅은 단색)
    legend_stacked: bool  # Merit Order 범례를 막대가 쌓인 순서(위 → 아래)로
    short_tags: bool      # MILP 태그에서 계획 날짜를 뺀다 (화면 제목 줄에 기준 시각이 있을 때)


BASE_STYLE = ChartStyle(
    fuel_ramp=None, ess_discharge=PLAN_EXTRA_COLOR["ess_discharge"],
    ess_charge=PLAN_EXTRA_COLOR["ess_charge"], carbon=C_ORANGE, bar_discharge=C_BLUE,
    bar_charge=C_ORANGE, soc=C_INDIGO, charge_hatch=False, smooth=True, gradient=True,
    legend_stacked=False, short_tags=False,
)
# 통합 관제: Merit Order 는 발전원마다 정해진 색 (ESS 는 LNG 주황과 겹치지 않게 BASE 와 같은 자홍),
# ESS 차트만 주황. 선은 직선, 채움은 단색
OVERVIEW_STYLE = ChartStyle(
    fuel_ramp=None, ess_discharge=PLAN_EXTRA_COLOR["ess_discharge"],
    ess_charge=PLAN_EXTRA_COLOR["ess_charge"], carbon=C_ORANGE, bar_discharge=C_ORANGE,
    bar_charge=C_ORANGE, soc=C_BRIGHT, charge_hatch=True, smooth=False, gradient=False,
    legend_stacked=True, short_tags=True,
)
_CHART = {"style": BASE_STYLE}


@contextmanager
def chart_style(style: ChartStyle) -> Iterator[None]:
    """블록 안에서 그리는 차트의 계열 색을 바꾼다 (끝나면 되돌린다)."""
    prev, _CHART["style"] = _CHART["style"], style
    try:
        yield
    finally:
        _CHART["style"] = prev
# 실측 발전원 → 아이콘 (gen_icon 은 6종만 있다)
REAL_ICON = {
    "nuclear": "nuclear", "bituminous_coal": "coal", "anthracite": "coal", "lng": "lng",
    "hydro": "hydro", "solar": "solar", "wind": "wind",
}
STATUS_COLOR = {"ok": C_GREEN, "warn": C_YELLOW, "critical": C_RED}
# collector 수집 주기 (services/collector/main.py INTERVAL_SEC=300). 바꾸면 같이 바꾼다.
COLLECTOR_INTERVAL_MIN = 5
# 한 화면 배치를 위한 차트 높이 (1080p 기준 스크롤 없음)
H_MERIT, H_SMALL = 310, 232
NO_BAR = {"displayModeBar": False}


# 발전원 아이콘 (인라인 SVG — 외부 이미지 파일 의존 없음)
_ICON_SVG = {
    "nuclear": (
        '<circle cx="12" cy="12" r="2.1" fill="{c}" stroke="none"/>'
        '<ellipse cx="12" cy="12" rx="9.6" ry="4.1"/>'
        '<ellipse cx="12" cy="12" rx="9.6" ry="4.1" transform="rotate(60 12 12)"/>'
        '<ellipse cx="12" cy="12" rx="9.6" ry="4.1" transform="rotate(120 12 12)"/>'
    ),
    "hydro": (
        '<path d="M12 2.8s-6.6 7.3-6.6 11.3a6.6 6.6 0 0 0 13.2 0C18.6 10.1 12 2.8 12 2.8Z"/>'
        '<path d="M8.6 14.6c1.1-1 2.3-1 3.4 0s2.3 1 3.4 0"/>'
    ),
    "solar": (
        '<circle cx="12" cy="12" r="4"/>'
        '<path d="M12 1.8v2.6M12 19.6v2.6M1.8 12h2.6M19.6 12h2.6'
        'M4.8 4.8l1.9 1.9M17.3 17.3l1.9 1.9M19.2 4.8l-1.9 1.9M6.7 17.3l-1.9 1.9"/>'
    ),
    "wind": (
        '<path d="M12 13.1V21.6M9.4 21.6h5.2"/>'
        '<circle cx="12" cy="11.6" r="1.5" fill="{c}" stroke="none"/>'
        '<path d="M12 10.1V2.6M13.4 12.4l6.4 3.7M10.6 12.4l-6.4 3.7"/>'
    ),
    "coal": (
        '<path d="M2.6 20.6v-8.2l5.4 3.1v-3.1l5.4 3.1v-3.1l5.4 3.1v5.1Z"/>'
        '<path d="M6.2 9.2V5.6h2.8v4.9"/>'
    ),
    "lng": (
        '<path d="M12 21.4c3.5 0 6.1-2.4 6.1-5.7 0-3.5-2.6-5.3-3.8-8.2-.6 2.1-1.7 2.9-2.7 3.7'
        ".2-2.6-.8-5.3-2.6-7.4-.4 2.9-2.3 4.3-3.5 6.4-.8 1.5-1.2 3.1-1.2 4.9 0 3.5 2.7 6.3 "
        '7.7 6.3Z"/>'
    ),
}


@dataclass
class Context:
    """한 번의 실행에서 여러 페이지가 함께 쓰는 값 (사이드바 조정 반영)."""

    settings: Settings
    urls: dict[str, str]
    health: dict[str, ApiResult]
    hour: int
    adjust: logic.Adjust
    base: pd.DataFrame      # 오늘 기본값 시계열 (조정 비교용)
    df: pd.DataFrame        # 오늘 조정 반영 시계열
    now: pd.Series          # 관측 시각 행
    period: pd.DataFrame    # 분석 기간 시계열 (탄소·ESS, 조정 반영)
    start: date
    end: date
    real: RealMix | None = None  # collector 실측 하루 (발전 믹스·탄소·이용률). 없으면 목업

    @property
    def prev(self) -> pd.Series:
        """관측 시각 한 시간 전 행 (0시면 23시)."""
        return self.df.loc[self.df.hour == (self.hour - 1) % 24].iloc[0]

    @property
    def days(self) -> int:
        """분석 기간 일수."""
        return (self.end - self.start).days + 1

    @property
    def period_label(self) -> str:
        """분석 기간 표시 (예: 09/25–10/01 · 7일)."""
        if self.days == 1:
            return f"{self.start:%m/%d} 하루"
        return f"{self.start:%m/%d}–{self.end:%m/%d} · {self.days}일"


# ── 데이터 가져오기 (캐시) ───────────────────────────────────────────────────


@st.cache_data(ttl=CFG.cache_ttl_s, show_spinner=False)
def fetch_collector(base_url: str, name: str, limit: int) -> ApiResult:
    """collector 데이터셋의 최근 limit 행."""
    return logic.call_api("GET", f"{base_url}/data/{name}", params={"limit": limit},
                          timeout=CFG.api.timeout_short_s)


@st.cache_data(ttl=CFG.cache_ttl_s, show_spinner=False)
def fetch_dispatch_base(base_url: str) -> ApiResult:
    """GET /dispatch/base. MILP 가 쓴 기준 예측 (dispatch_api 가 시 단위로 캐시한다)."""
    return logic.call_api("GET", f"{base_url}{API_PREFIX}/dispatch/base",
                          timeout=CFG.api.timeout_short_s)


@st.cache_data(ttl=CFG.cache_ttl_s, show_spinner=False)
def fetch_stochastic_latest(base_url: str) -> ApiResult:
    """GET /dispatch/stochastic/latest. dispatch_api 가 미리 계산해 둔 결과라 바로 온다."""
    return logic.call_api("GET", f"{base_url}{API_PREFIX}/dispatch/stochastic/latest",
                          timeout=CFG.api.timeout_short_s)


@st.cache_data(ttl=CFG.api.ttl_range_s, show_spinner=False)
def fetch_collector_range(base_url: str, name: str, start: str, end: str) -> ApiResult:
    """collector 데이터셋의 start~end 구간 (시간 컬럼 기준, 양 끝 포함)."""
    return logic.call_api("GET", f"{base_url}/data/{name}",
                          params={"start": start, "end": end}, timeout=CFG.api.timeout_short_s)


@dataclass
class RealMix:
    """실측 발전 믹스 하루치 (Merit Order 패널)."""

    day: date
    mix: pd.DataFrame       # hour, fuel, mw, demand_mw (logic.real_mix)
    order: list[str]        # 연료비 순 발전원 코드
    co2: dict[str, float]   # 연료별 배출계수 (generators.yaml)
    latency_s: float | None
    balance: pd.DataFrame | None = None  # 같은 날 시간별 수급 (logic.real_balance). 없으면 None

    @property
    def tag(self) -> str:
        """패널 제목 옆 실측 태그."""
        return real_tag(f"실측 {self.day:%m/%d}")


def real_mix(collector_url: str) -> RealMix | None:
    """collector 실측으로 가장 최근 하루치 발전 믹스와 같은 날 수요. 없으면 None.

    trading_by_fuel 은 10개 발전원 x 시간이라 최근 5일치(1200행)에서 완전한 날을 찾는다.
    """
    trading_res = fetch_collector(collector_url, "trading_by_fuel", 1200)
    trading = logic.rows_frame(trading_res, ("trade_mwh",))
    day = logic.latest_full_day(trading)
    if day is None:
        return None
    demand = logic.rows_frame(
        fetch_collector_range(collector_url, "power_demand", f"{day} 00:00:00", f"{day} 23:59:59"),
        ("demand_mw", "supply_mw"),
    )
    fuel_cost = logic.rows_frame(fetch_collector(collector_url, "fuel_cost", 60),
                                 ("cost_won_per_kwh",))
    mix = logic.real_mix(trading, demand, day)
    order = logic.merit_fuel_order(sorted(mix.fuel.unique()), fuel_cost)
    return RealMix(day=day, mix=mix, order=order, co2=fuel_co2(),
                   latency_s=trading_res.latency_s, balance=logic.real_balance(demand, mix))


@st.cache_data(show_spinner=False)
def fuel_co2() -> dict[str, float]:
    """연료별 배출계수 (config/generators.yaml, C 담당)."""
    return logic.load_fuel_co2()


def real_tag(text: str) -> str:
    """실측 태그 (LIVE 와 같은 모양, 기준 시각을 함께 쓴다)."""
    return f'<span class="vpp-src live">{text}</span>'


@st.cache_data(ttl=CFG.api.ttl_range_s, show_spinner="수요 예측 호출 중…")
def fetch_forecast(base_url: str, timeout: float) -> ApiResult:
    """POST /forecast (수요·태양광·풍력). 기간·horizon 은 config 의 forecast_request."""
    today = date.today()
    payload = {
        "start_date": (today - timedelta(days=CFG.forecast_history_days)).isoformat(),
        "end_date": today.isoformat(),
        "target": "all",
        "horizon_hours": CFG.forecast_horizon_h,
    }
    return logic.call_api("POST", f"{base_url}{API_PREFIX}/forecast", payload=payload,
                          timeout=timeout)


def forecast_result(ctx: Context) -> tuple[pd.DataFrame, dict, bool, float | None]:
    """(예측 시계열, 지표, LIVE 여부, 지연시간). 서비스가 없거나 응답이 깨지면 목업."""
    res = (
        fetch_forecast(ctx.urls["forecast_api"], ctx.settings.timeout_s)
        if ctx.health["forecast_api"].ok
        else ApiResult(error="forecast_api down")
    )
    try:
        if res.ok:
            fc, metrics = logic.parse_forecast(res.data)
            return fc, metrics, True, res.latency_s
    except (KeyError, TypeError, ValueError, IndexError):
        pass
    fc = logic.sample_forecast(ctx.settings)
    return fc, logic.forecast_metrics(fc, ctx.settings), False, None


def stochastic_result(ctx: Context, label: str = "") -> tuple[dict, str]:
    """(VSS 요약, 출처 태그). dispatch_api 의 미리 계산 결과를 쓰고, 없으면 목업.

    결과에는 계산 조건(예비율·계산 시각·시나리오 생성기)이 같이 들어 있다
    (logic.parse_stochastic_latest).
    """
    prefix = f"{label} " if label else ""
    res = (
        fetch_stochastic_latest(ctx.urls["dispatch_api"])
        if ctx.health["dispatch_api"].ok
        else ApiResult(error="dispatch_api down")
    )
    parsed = None
    try:
        if res.ok:
            parsed = logic.parse_stochastic_latest(res.data)
    except (KeyError, TypeError, ValueError):
        parsed = None
    if parsed is not None:
        at = parsed["computed_at"]
        return parsed, real_tag(f"{prefix}계산 {at:%m/%d %H:%M}" if at else f"{prefix}LIVE")
    mock = logic.parse_stochastic(logic.sample_stochastic())
    if res.ok and res.data.get("state") in ("pending", "running"):
        return mock, mock_tag(f"{prefix}계산 중 · 목업")
    return mock, mock_tag(f"{prefix}목업")


class _FailedError(Exception):
    """캐시 함수 안에서 실패 응답을 밖으로 내보낸다 (st.cache_data 는 예외를 캐시하지 않는다)."""

    def __init__(self, result: ApiResult) -> None:
        super().__init__(result.error)
        self.result = result


@st.cache_data(ttl=CFG.api.ttl_range_s, show_spinner="MILP 급전 계획 계산 중…")
def _fetch_milp_ok(base_url: str, payload_items: tuple, timeout: float) -> ApiResult:
    """성공한 MILP 응답만 캐시한다. 실패는 _FailedError 로 올린다."""
    res = logic.call_api("POST", f"{base_url}{API_PREFIX}/dispatch/milp",
                         payload=dict(payload_items), timeout=timeout)
    if not res.ok:
        raise _FailedError(res)
    return res


def fetch_milp(base_url: str, ess_mode: str | None, timeout: float,
               use_ess: bool = True, include_units: bool = False,
               carbon_reduction: bool = False) -> ApiResult:
    """POST /dispatch/milp. 수요를 주지 않으면 dispatch_api 가 forecast_api Day-ahead 예측을 쓰고,
    예측을 못 받으면 수집 데이터의 최신 연속 24h 로 대신한다 (응답 demand_source).

    ess_mode None 은 config/ess.yaml 기본(cost). 유닛 x 시간 급전값(응답 ~70KB)과 탄소 감축
    계획(solve 1회 추가)은 화면이 실제로 쓰는 기본 계획에서만 받는다 — ESS 피크용·ESS 전후
    비교용 호출까지 켜면 같은 화면에서 solve 가 3번 더 돈다. 실패(시간 초과 등)는 캐시하지
    않아 서버가 풀리면 다음 새로고침에 바로 다시 부른다.
    """
    payload: dict = {"include_units": include_units,
                     "include_carbon_reduction": carbon_reduction}
    if ess_mode:
        payload["ess_mode"] = ess_mode
    if not use_ess:
        payload["use_ess"] = False
    try:
        return _fetch_milp_ok(base_url, tuple(sorted(payload.items())), timeout)
    except _FailedError as e:
        return e.result


def milp_result(ctx: Context, ess_mode: str | None = None, use_ess: bool = True) -> dict | None:
    """MILP 요약 (logic.parse_milp). 서비스가 없거나 해가 없으면 None — 호출한 쪽이 목업을 쓴다.

    비용 비교는 기본 모드(cost), ESS 피크 감소 KPI 는 peak_shaving 으로 잰다
    (formulation.md 5.3: cost 모드는 피크 감소를 보장하지 않는다). use_ess=False 는 탄소의
    ESS 전/후 비교용이다.
    """
    if not ctx.health["dispatch_api"].ok:
        return None
    # 기본 계획(cost 모드 + ESS)만 유닛 출력과 탄소 감축 계획을 받는다
    # — 같은 인자라야 캐시를 같이 쓴다
    primary = ess_mode is None and use_ess
    res = fetch_milp(ctx.urls["dispatch_api"], ess_mode, ctx.settings.timeout_s, use_ess,
                     primary, primary)
    try:
        return logic.parse_milp(res.data, res.latency_s) if res.ok else None
    except (KeyError, TypeError, ValueError):
        return None


def milp_carbon_pair(ctx: Context) -> tuple[dict, dict] | None:
    """(MILP+ESS, MILP ESS 없음) — 같은 날 cost 모드 두 번. 하나라도 없으면 None."""
    with_ess = milp_result(ctx)
    no_ess = milp_result(ctx, use_ess=False) if with_ess else None
    return (with_ess, no_ess) if with_ess and no_ess else None


def milp_tag(milp: dict, label: str = "MILP") -> str:
    """MILP 계획 태그. 계획 날짜(응답 timestamps 의 첫날)를 같이 쓴다."""
    if _CHART["style"].short_tags:
        return real_tag(label)
    return real_tag(f"{label} {milp['day']:%m/%d} 계획")


# ── 작은 그리기 도구 ─────────────────────────────────────────────────────────


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    """'#rrggbb' → (r, g, b)."""
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgba(hex_color: str, alpha: float) -> str:
    """'#rrggbb' + 투명도 → 'rgba(r,g,b,a)'."""
    r, g, b = _hex_to_rgb(hex_color)
    return f"rgba({r},{g},{b},{alpha:g})"


def _ramp(dark: str, light: str, n: int) -> list[str]:
    """두 색 사이를 n 단계로 나눈 색 목록 (어두움 → 밝음)."""
    a, b = _hex_to_rgb(dark), _hex_to_rgb(light)
    steps = [0.0] if n <= 1 else [i / (n - 1) for i in range(n)]
    return [
        "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(a, b, strict=True))
        for t in steps
    ]


def _fuel_colors(codes: list[str], base: dict[str, str]) -> dict[str, str]:
    """발전원 코드(연료비 낮은 순) → 색. base 는 발전원마다 정해진 기존 색.

    fuel_ramp 를 준 스타일에서는 한 색의 농담으로 칠한다 — 연료비가 쌀수록 어둡고, ESS 만
    포인트 색이다.
    """
    style = _CHART["style"]
    ess = {"ess_discharge": style.ess_discharge, "ess_charge": style.ess_charge}
    if style.fuel_ramp is None:
        return {c: ess.get(c, base.get(c, C_TEXT)) for c in codes}
    fuels = [c for c in codes if c not in ess]
    shades = dict(zip(fuels, _ramp(*style.fuel_ramp, len(fuels)), strict=True))
    return {c: ess.get(c) or shades[c] for c in codes}


def _finish_stack(fig: go.Figure) -> go.Figure:
    """쌓은 막대 마무리. 농담으로 칠할 때는 칸 사이에 카드색 틈을 두고 ESS 충전에 빗금을 넣는다."""
    style = _CHART["style"]
    fig.update_traces(marker_line_width=1 if style.fuel_ramp else 0, marker_line_color=C_CARD,
                      selector=dict(type="bar"))
    if style.charge_hatch:
        fig.update_traces(marker_pattern=CHARGE_HATCH,
                          selector=dict(type="bar", name=PLAN_EXTRA_KO["ess_charge"]))
    if style.legend_stacked:
        # 범례를 뒤집어 그리므로(_legend_right) 순위가 낮을수록 아래다:
        # 0 아래로 쌓이는 ESS 충전은 발전원 밑, 수요선은 맨 밑
        fig.update_traces(legendrank=2, selector=dict(type="bar", name=PLAN_EXTRA_KO["ess_charge"]))
        fig.update_traces(legendrank=1, selector=dict(type="scatter"))
    return fig


def _merit_caption(extra: str = "") -> str:
    """Merit Order 카드 머리글 오른쪽의 범례 설명."""
    order = "아래부터 연료비 순" if _CHART["style"].legend_stacked else "범례 = 연료비 낮은 순"
    return f"<small>{order}{extra}</small>"


# 충전 막대 빗금 (방전과 같은 색일 때 구분용)
CHARGE_HATCH = dict(shape="/", size=5, solidity=0.4)


def _line_shape() -> str:
    """선 모양: 곡선(spline) 또는 직선(linear)."""
    return "spline" if _CHART["style"].smooth else "linear"


def _carbon_main(fig: go.Figure, x: object, y: object, name: str) -> None:
    """탄소 주 계열: 선과 그 아래 채움 (그라데이션 또는 옅은 단색)."""
    style = _CHART["style"]
    fill = (
        dict(fillgradient=dict(type="vertical", colorscale=[[0, _rgba(style.carbon, 0)],
                                                           [1, _rgba(style.carbon, 0.35)]]))
        if style.gradient else dict(fillcolor=_rgba(style.carbon, 0.12))
    )
    fig.add_scatter(x=x, y=y, mode="lines", name=name, fill="tozeroy",
                    line=dict(color=style.carbon, width=2.5, shape=_line_shape()), **fill)


def _carbon_ref(fig: go.Figure, x: object, y: object, name: str) -> None:
    """탄소 비교 계열 (ESS 없음): 회색 점선."""
    fig.add_scatter(x=x, y=y, mode="lines", name=name,
                    line=dict(color=C_TEXT, width=1.4, dash="dot", shape=_line_shape()))


def gen_icon(code: str, size: int = 24) -> str:
    """발전원 아이콘 SVG를 해당 발전원 색상으로 렌더한다."""
    color = FUEL_COLOR[code]
    return (
        f'<svg width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" '
        f'stroke="{color}" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
        f'style="flex:none">'
        f"{_ICON_SVG[code].format(c=color)}</svg>"
    )


def html(text: str) -> None:
    """HTML 조각 출력."""
    st.markdown(text, unsafe_allow_html=True)


def _pct_change(a: float, b: float) -> float:
    """b 대비 a 의 변화율 (%)."""
    return (a - b) / b * 100 if b else 0.0


def _delta(value: float, unit: str = "%") -> str:
    """전 시간 대비 변화 HTML (↑ 초록 / ↓ 빨강)."""
    direction = "up" if value >= 0 else "down"
    return f'<span class="vpp-kpi-delta {direction}">{abs(value):.1f}{unit}</span>'


def _gauge_figure(
    value: float, value_max: float, suffix: str = "",
    steps: list[dict] | None = None, value_min: float = 0.0,
    show_number: bool = True, height: int = 215, bar_color: str = C_BLUE,
) -> go.Figure:
    """게이지 도형만 그린다.

    라벨을 plotly title로 넣으면 패널 폭이 넓어질 때(사이드바 접힘 등) 아크가
    커지면서 상단 여백 밖으로 밀려 잘린다. 라벨은 HTML 로 따로 붙인다.
    """
    fig = go.Figure(
        go.Indicator(
            mode="gauge+number" if show_number else "gauge",
            value=value,
            number={"suffix": suffix, "font": {"color": C_BRIGHT, "size": 26}},
            gauge={
                "axis": {
                    "range": [value_min, value_max],
                    "tickvals": [value_min, value_max],
                    "showticklabels": show_number,  # 작은 게이지는 폭이 좁아 눈금 숫자가 잘린다
                    "tickcolor": "rgba(0,0,0,0)",
                    "tickfont": {"size": 11, "color": C_TEXT},
                },
                "bar": {"color": bar_color, "thickness": 0.42},
                "bgcolor": "rgba(255,255,255,.06)",
                "borderwidth": 0,
                "steps": steps or [],
            },
        )
    )
    fig = style_dark(fig, height=height)
    fig.update_layout(margin=dict(l=24, r=24, t=10, b=4))
    return fig


def _reserve_steps(settings: Settings, value_min: float = 0.0) -> list[dict]:
    """예비율 게이지 색 구간 (Critical / Warning / Normal)."""
    crit, warn = settings.reserve_critical_pct, settings.reserve_warning_pct
    return [
        {"range": [value_min, crit], "color": "rgba(248,113,113,.30)"},
        {"range": [crit, warn], "color": "rgba(250,204,21,.28)"},
        {"range": [warn, 30], "color": "rgba(34,197,94,.16)"},
    ]


def _melt_by_fuel(settings: Settings, df: pd.DataFrame) -> pd.DataFrame:
    """시간 x 발전원 긴 표 (hour, 발전원, mw)."""
    names = {f"{f.code}_mw": f.name for f in settings.fleet}
    melted = df.melt(id_vars=["hour"], value_vars=list(names), var_name="g", value_name="mw")
    melted["발전원"] = melted["g"].map(names)
    return melted


def _comma_table(table: pd.DataFrame) -> Styler:
    """큰 숫자 열(최댓값 1,000 이상)에 천 단위 쉼표를 붙인 표.

    나머지 숫자 열은 값 그대로 (0.91, 0) 보여 준다 — Styler 기본은 소수 6자리다.
    """
    numeric = list(table.select_dtypes("number").columns)
    big = [c for c in numeric if table[c].abs().max() >= 1000]
    small = [c for c in numeric if c not in big]
    return (table.style.format("{:,.0f}", subset=big, na_rep="")
            .format("{:g}", subset=small, na_rep=""))


def _legend_right(fig: go.Figure) -> go.Figure:
    """범례를 차트 오른쪽에 세로로 (항목이 많은 Merit Order 용).

    위 → 아래 = 연료비 낮은 순. 통합 관제 스타일(legend_stacked)에서는 막대가 쌓인 순서다.
    """
    order = "reversed" if _CHART["style"].legend_stacked else "normal"
    fig.update_layout(
        legend=dict(orientation="v", x=1.01, xanchor="left", y=1, yanchor="top",
                    font=dict(size=12), traceorder=order),
        margin=dict(l=4, r=4, t=8, b=4),
    )
    return fig


def _compact_chart(fig: go.Figure, height: int, y_unit: str = "", x_unit: str = "") -> go.Figure:
    """한 화면용 작은 차트: 범례는 위 오른쪽, 축 제목 없음, 여백 최소.

    축 제목 자리가 없어 단위는 눈금에 붙인다. y_unit 은 맨 위 눈금에만 (예: "90k MW"),
    x_unit 은 모든 눈금에 (예: "5시").
    """
    fig = style_dark(fig, height=height)
    fig.update_layout(
        margin=dict(l=4, r=4, t=22, b=4),
        legend=dict(orientation="h", x=1, xanchor="right", y=1.12, font=dict(size=12)),
    )
    fig.update_xaxes(title=None, tickfont=dict(size=11))
    fig.update_yaxes(title=None, tickfont=dict(size=11))
    if y_unit:
        # showexponent 를 같이 적지 않으면 plotly 가 "k" 도 맨 위 눈금에만 붙인다
        fig.update_yaxes(ticksuffix=f" {y_unit}", showticksuffix="last", showexponent="all")
    if x_unit:
        fig.update_xaxes(ticksuffix=x_unit)
    return fig


# ── 사이드바 (모든 관제 페이지 공용) ─────────────────────────────────────────


def _adjust_defaults(settings: Settings) -> dict[str, float]:
    """조정 위젯 key → 기본값. 되돌리기 버튼이 이 값으로 되돌린다."""
    ess = settings.ess
    return {
        "adj_demand": 100, "adj_solar": 100, "adj_wind": 100, "adj_outage": 0,
        "adj_ess_power": int(ess.power_mw), "adj_ess_energy": int(ess.energy_mwh),
        "adj_ess_rte": int(round(ess.round_trip_efficiency * 100)),
    }


def _changed_adjust(settings: Settings) -> list[str]:
    """기본값과 다른 조정 위젯 key 목록."""
    defaults = _adjust_defaults(settings)
    return [k for k, v in defaults.items() if st.session_state.get(k, v) != v]


def _reset_adjust(defaults: dict[str, float]) -> None:
    """되돌리기 버튼 콜백."""
    for key, value in defaults.items():
        st.session_state[key] = value


def _heat_demand_pct(settings: Settings) -> float:
    """위기 시나리오 중 수요를 키우는 것(폭염)의 수요 배율 (%)."""
    return next(sc.demand_mult for sc in settings.crisis if sc.demand_mult != 1.0) * 100


def render_adjust_controls(settings: Settings) -> logic.Adjust:
    """사이드바 what-if 조정 위젯. 모든 패널이 이 값으로 다시 계산된다."""
    defaults = _adjust_defaults(settings)
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)

    panel_title("시뮬레이션 조정")
    st.slider("수요 (%)", 80, 120, step=1, key="adj_demand",
              help=f"시간대별 수요 전체에 곱한다. 폭염 시나리오는 {_heat_demand_pct(settings):g}%.")
    st.slider("태양광 출력 (%)", 0, 150, step=5, key="adj_solar")
    st.slider("풍력 출력 (%)", 0, 150, step=5, key="adj_wind")
    st.slider("원자력 탈락 (MW)", 0, 6000, step=200, key="adj_outage",
              help="원자력 설비에서 빼고, 빠진 만큼 석탄·LNG가 대신 급전한다.")
    with st.expander("ESS 사양", expanded=False):
        st.slider("출력 (MW)", 0, 10000, step=250, key="adj_ess_power")
        st.slider("용량 (MWh)", 0, 40000, step=1000, key="adj_ess_energy")
        st.slider("왕복효율 (%)", 60, 100, step=1, key="adj_ess_rte")

    changed = _changed_adjust(settings)
    st.button(
        f"기본값으로 되돌리기 ({len(changed)}개 변경)" if changed else "기본값 그대로",
        on_click=_reset_adjust, args=(defaults,), disabled=not changed, width="stretch",
    )

    return _adjust_from_state()


def _adjust_from_state() -> logic.Adjust:
    """조정 위젯의 현재 값(세션 상태)으로 Adjust 를 만든다."""
    ss = st.session_state
    return logic.Adjust(
        demand_pct=ss.adj_demand, solar_pct=ss.adj_solar, wind_pct=ss.adj_wind,
        outage_mw=ss.adj_outage, ess_power_mw=ss.adj_ess_power,
        ess_energy_mwh=ss.adj_ess_energy, ess_rte=ss.adj_ess_rte / 100,
    )


def render_period_input(default: date | None = None) -> tuple[date, date]:
    """탄소·ESS 분석 기간 (최종 결과물 3: 대시보드에서 분석 기간 선택).

    default 는 처음 보여 줄 날 — 실측이 있는 가장 최근 날을 넘긴다 (없으면 오늘).
    """
    today = date.today()
    first = default or today
    picked = st.date_input(
        "분석 기간 (탄소 · ESS)", value=(first, first), key="period",
        min_value=today - timedelta(days=365), max_value=today, format="YYYY-MM-DD",
        help=f"시작·끝 날짜를 차례로 고른다. 최대 {logic.MAX_PERIOD_DAYS}일 "
             "(넘으면 끝 날짜 기준으로 자른다).",
    )
    # 범위를 고르는 도중에는 날짜가 하나만 온다
    days = list(picked) if isinstance(picked, (tuple, list)) else [picked]
    if not days:
        return first, first
    return logic.clamp_period(days[0], days[-1])


def render_sidebar(
    settings: Settings, health: dict[str, ApiResult], default_day: date | None = None,
) -> tuple[int, tuple[date, date], logic.Adjust]:
    """관측 시각·분석 기간·보기 설정·조정 위젯·서비스 상태. (시각, 기간, 조정값)을 돌려준다."""
    with st.sidebar:
        panel_title("관측 설정")
        hour = st.slider("관측 시각 (시)", 0, 23, 19)
        period = render_period_input(default_day)
        st.toggle("큰 단위로 보기 (GW · 억원 · 천t)", value=True, key="compact_units")

        adjust = render_adjust_controls(settings)
        _render_service_status(settings, health)
    return hour, period, adjust


def _render_service_status(settings: Settings, health: dict[str, ApiResult],
                           alarm_note: bool = True) -> None:
    """사이드바 아래쪽: 서비스 연결 상태 · 다시 불러오기 · 알람 기준(alarm_note)."""
    panel_title("서비스 연결 (REST /health)")
    html("".join(
        badge(f"{name} · {res.latency_s:.2f}s" if res.ok else f"{name} · {res.error}",
              "ok" if res.ok else "critical")
        for name, res in health.items()
    ))
    if st.button("다시 불러오기", width="stretch"):
        st.cache_data.clear()
        st.rerun()

    if not alarm_note:
        return
    st.caption(
        f"알람 기준: 예비율 {settings.reserve_warning_pct:g}% 미만 Warning, "
        f"{settings.reserve_critical_pct:g}% 미만 Critical (config/dashboard.yaml)"
    )


def build_context(overview: bool | None = None) -> Context:
    """설정·서비스 상태·사이드바 입력을 모아 시계열을 계산한다.

    overview 는 통합 관제용이다 — 사이드바에는 분석 기간과 서비스 상태만 두고,
    관측 시각·조정값은 세션 값에서 읽는다 (위젯은 위기 시나리오 카드 안에 있다).
    None 이면 _run_pages 가 고른 페이지에 맞춰 세션에 둔 값(vpp_overview)을 쓴다.
    """
    if overview is None:
        overview = bool(st.session_state.get("vpp_overview", False))
    settings = get_settings()
    urls = logic.service_urls()
    health = {name: fetch_health(url) for name, url in urls.items()}
    real = real_mix(urls["collector"]) if health["collector"].ok else None
    default_day = real.day if real else None
    if overview:
        start, end = render_overview_sidebar(
            settings, health, default_day, st.session_state.get("vpp_show_period", True))
        hour, adjust = _overview_assumptions(settings)
    else:
        hour, (start, end), adjust = render_sidebar(settings, health, default_day)
    today = date.today()
    df = logic.sample_day(settings, today, adjust)
    period = (
        df if start == end == today else logic.sample_period(settings, start, end, adjust)
    )
    return Context(
        settings=settings, urls=urls, health=health, hour=hour, adjust=adjust,
        base=logic.sample_day(settings, today), df=df,
        now=df.loc[df.hour == hour].iloc[0], period=period, start=start, end=end,
        real=real,
    )


def _ctx() -> Context:
    """main 에서 만든 Context."""
    return st.session_state["vpp_ctx"]


# ── 통합 관제 (한 화면) ──────────────────────────────────────────────────────


def render_adjust_notice(ctx: Context) -> None:
    """조정값이 기본값과 다르면 적용 중인 항목과 비교표(접힘)를 보여준다."""
    changed = _changed_adjust(ctx.settings)
    if not changed:
        return
    ss = st.session_state
    labels = {
        "adj_demand": f"수요 {ss.adj_demand}%", "adj_solar": f"태양광 {ss.adj_solar}%",
        "adj_wind": f"풍력 {ss.adj_wind}%", "adj_outage": f"원자력 탈락 {ss.adj_outage:,}MW",
        "adj_ess_power": f"ESS 출력 {ss.adj_ess_power:,}MW",
        "adj_ess_energy": f"ESS 용량 {ss.adj_ess_energy:,}MWh",
        "adj_ess_rte": f"ESS 효율 {ss.adj_ess_rte}%",
    }
    shed = ctx.df.shed_mw.sum()
    parts = [labels[k] for k in changed]
    if shed > 0:
        parts.append(f"⚠ 공급 부족 {logic.fmt_energy(shed, compact())}")
    # 한 줄로 접어 둔다 — 펼치면 기본값 대비 비교표
    with st.expander(f"**조정 적용 중** · {' · '.join(parts)} — 기본값 대비 비교"):
        render_compare_table(ctx)


def render_compare_table(ctx: Context) -> None:
    """조정 결과 vs 기본값 비교표."""
    table = logic.compare_table(ctx.settings, ctx.base, ctx.df, compact())

    def color_verdict(v: str) -> str:
        if v.startswith("✓"):
            return f"color:{C_GREEN};font-weight:600"
        if v.startswith("✗"):
            return f"color:{C_RED};font-weight:600"
        return ""

    st.dataframe(
        table.style.map(color_verdict, subset=["판정"]), hide_index=True, width="stretch"
    )


def card(stretch: bool = True, key: str | None = None) -> DeltaGenerator:
    """한 화면용 카드. stretch 면 같은 줄의 카드끼리 높이를 맞춘다.

    한 칸 안에 세로로 쌓는 카드는 stretch=False (내용 높이). key 를 주면 CSS 로 꾸밀 수 있다
    (.st-key-<key>).
    """
    if stretch:
        return st.container(border=True, height="stretch", key=key)
    return st.container(border=True, key=key)


def _bullet(
    value: float, vmax: float, color: str, ticks: list[float],
    zones: list[tuple[float, float, str]] | None = None,
    marker: float | None = None, vmin: float = 0.0, stripe_from: float | None = None,
) -> str:
    """가로 불릿 게이지 HTML.

    배경 구간(zones) 위에 현재값 막대를 채우고, 비교값(marker)을 세로선으로 표시한다.
    stripe_from 을 주면 그 값부터 막대 끝까지를 줄무늬로 칠한다 (공급능력의 예비력 구간).
    범위를 벗어난 값은 양 끝에 붙인다 (숫자는 카드 큰 값으로 따로 보인다).
    """

    def pos(v: float) -> float:
        return min(max((v - vmin) / (vmax - vmin), 0.0), 1.0) * 100

    bands = "".join(
        f'<i class="zone" style="left:{pos(a):.2f}%;width:{pos(b) - pos(a):.2f}%;'
        f'background:{c}"></i>'
        for a, b, c in zones or []
    )
    fill = (f'<i class="fill" style="width:{pos(value):.2f}%;'
            f'background:linear-gradient(90deg,{color}55,{color})"></i>')
    if stripe_from is not None and value > stripe_from:
        fill += (f'<i class="stripe" style="left:{pos(stripe_from):.2f}%;'
                 f'width:{pos(value) - pos(stripe_from):.2f}%"></i>')
    mark = f'<b class="mark" style="left:{pos(marker):.2f}%"></b>' if marker is not None else ""
    tick = "".join(f'<span style="left:{pos(t):.2f}%">{t:g}</span>' for t in ticks)
    return (f'<div class="vpp-bullet"><div class="track">{bands}{fill}{mark}</div>'
            f'<div class="ticks">{tick}</div></div>')


# 예비율 링의 최대값 (%). 넘는 값은 링을 가득 채운다
RESERVE_RING_MAX = 20.0


def _reserve_ring(value: float, color: str, label: str, css_class: str,
                  crit: float, warn: float) -> str:
    """예비율 링 게이지 HTML. 링 위의 눈금 두 개가 Critical·Warning 기준이다."""
    frac = min(max(value / RESERVE_RING_MAX, 0.0), 1.0)
    ticks = "".join(
        f'<i class="tick" style="transform:rotate({t / RESERVE_RING_MAX * 360:.1f}deg)"></i>'
        for t in (crit, warn)
    )
    return (
        f'<div class="vpp-ring" style="--p:{frac * 100:.1f};--c:{color}">{ticks}'
        f'<div class="in"><b style="color:{color}">{value:.1f}<small>%</small></b>'
        f"{badge(label, css_class)}</div></div>"
    )


MERIT_PLAN, MERIT_REAL = "MILP 계획", "KPX 실측"


def render_merit_order(ctx: Context, height: int = H_MERIT) -> None:
    """시간대별 발전원 스택 (연료비 순) + 수요선.

    MILP 계획과 collector 실측이 둘 다 있으면 카드 안에서 고른다 (기본 MILP 계획).
    하나만 있으면 그것, 둘 다 없으면 목업. height 는 카드 안 차트 영역의 높이.
    """
    plan = milp_result(ctx)
    if plan is not None and not plan["units"]:
        plan = None
    sources = [name for name, ok in ((MERIT_PLAN, plan), (MERIT_REAL, ctx.real)) if ok]
    if sources:
        with card():
            head = st.empty()  # 제목은 고른 출처에 따라 달라서 토글 뒤에 채운다
            choice = sources[0]
            if len(sources) > 1:
                choice = st.segmented_control(
                    "Merit Order 출처", sources, default=sources[0], key="merit_source",
                    label_visibility="collapsed",
                ) or sources[0]
            chart_h = height - (40 if len(sources) > 1 else 0)
            if choice == MERIT_PLAN:
                _render_plan_mix(head, plan, chart_h)
            else:
                _render_real_mix(head, ctx.real, chart_h)
        return
    s, df = ctx.settings, ctx.df
    fleet = sorted(s.fleet, key=lambda f: f.fuel_cost_won_per_kwh)
    colors = _fuel_colors([f.code for f in fleet], FUEL_COLOR)
    with card():
        html(f'<div class="vpp-kpi-head"><span>Merit Order 스택{mock_tag()}</span>'
             f"{_merit_caption()}</div>")
        fig = px.bar(
            _melt_by_fuel(s, df), x="hour", y="mw", color="발전원",
            category_orders={"발전원": [f.name for f in fleet]},
            color_discrete_map={f.name: colors[f.code] for f in fleet},
            labels={"hour": "시간", "mw": "MW", "발전원": ""},
        )
        fig.add_scatter(
            x=df["hour"], y=df["demand_mw"], mode="lines", name="수요",
            line=dict(color=C_BRIGHT, width=2, dash="dot"),
        )
        fig.add_vline(x=ctx.hour, line=dict(color="rgba(255,255,255,.35)", width=1))
        _finish_stack(fig)
        fig.update_layout(barmode="stack", bargap=0.22)
        st.plotly_chart(_legend_right(_compact_chart(fig, height, "MW", "시")), width="stretch",
                        key="c_merit", config=NO_BAR)


@st.cache_data(show_spinner=False)
def unit_fuels() -> dict[str, str]:
    """유닛 id → 연료 코드 (config/generators.yaml, C 담당)."""
    return logic.load_unit_fuels()


def _render_plan_mix(head: DeltaGenerator, plan: dict, height: int) -> None:
    """MILP 계획의 발전원별 출력을 merit order(연료비 순)로 쌓고 순수요선.

    ESS 는 방전을 위(+), 충전을 아래(−)로 쌓는다. 태양광·풍력은 순수요에서 이미 빠져 있다.
    """
    stack = logic.milp_fuel_stack(plan, unit_fuels())
    codes = list(dict.fromkeys(stack["fuel"]))
    ko = {**COLLECTOR_FUEL_KO, **PLAN_EXTRA_KO}
    colors = _fuel_colors(codes, {**COLLECTOR_FUEL_COLOR, **PLAN_EXTRA_COLOR})
    names = [ko.get(f, f) for f in codes]
    with head.container():
        html(f'<div class="vpp-kpi-head"><span>Merit Order 스택{milp_tag(plan)}</span>'
             f"{_merit_caption()}</div>")
    fig = px.bar(
        stack.assign(발전원=stack.fuel.map(lambda f: ko.get(f, f))),
        x="hour", y="mw", color="발전원",
        category_orders={"발전원": names},
        color_discrete_map={ko.get(f, f): colors[f] for f in codes},
        labels={"hour": "시간", "mw": "MW", "발전원": ""},
    )
    fig.add_scatter(
        x=list(range(len(plan["demand_mw"]))), y=plan["demand_mw"], mode="lines",
        name="순수요", line=dict(color=C_BRIGHT, width=2, dash="dot"),
    )
    _finish_stack(fig)
    fig.update_layout(barmode="relative", bargap=0.22)
    st.plotly_chart(_legend_right(_compact_chart(fig, height, "MW", "시")), width="stretch",
                    key="c_merit", config=NO_BAR)


def _render_real_mix(head: DeltaGenerator, real: RealMix, height: int) -> None:
    """실측 발전 믹스 (collector trading_by_fuel) 를 연료비 순으로 쌓고 같은 날 실측 수요선."""
    names = [COLLECTOR_FUEL_KO.get(f, f) for f in real.order]
    mix = real.mix.assign(발전원=real.mix.fuel.map(lambda f: COLLECTOR_FUEL_KO.get(f, f)))
    demand = mix.groupby("hour")["demand_mw"].first()
    colors = _fuel_colors(list(real.order), COLLECTOR_FUEL_COLOR)
    with head.container():
        html(f'<div class="vpp-kpi-head"><span>Merit Order 스택{real.tag}</span>'
             f"{_merit_caption()}</div>")
    fig = px.bar(
        mix, x="hour", y="mw", color="발전원",
        category_orders={"발전원": names},
        color_discrete_map={COLLECTOR_FUEL_KO.get(f, f): colors[f] for f in real.order},
        labels={"hour": "시간", "mw": "MW", "발전원": ""},
    )
    if demand.notna().any():
        fig.add_scatter(
            x=demand.index, y=demand.values, mode="lines", name="수요",
            line=dict(color=C_BRIGHT, width=2, dash="dot"),
        )
    _finish_stack(fig)
    fig.update_layout(barmode="stack", bargap=0.22)
    st.plotly_chart(_legend_right(_compact_chart(fig, height, "MW", "시")), width="stretch",
                    key="c_merit", config=NO_BAR)


def render_optimization(ctx: Context) -> None:
    """최적화 결과 — MILP 절감률·비용·응답·탄소 감축·제약 + Two-Stage VSS.

    dispatch_api 가 없으면 목업. 탄소 감축 타일은 MILP 응답의 carbon_reduction 블록이
    있을 때만 그린다 (목업에는 없다).
    절감률 아래 막대는 기준까지의 거리다 (세로선 = 기준).
    """
    s = ctx.settings
    live = milp_result(ctx)
    milp = live or logic.sample_dispatch_summary(ctx.df, ctx.settings)
    tag = milp_tag(live) if live else mock_tag("MILP 목업")
    latency_sub = f'풀이 {live["solve_s"]:.1f}초' if live else "MILP 풀이 시간"
    vss, vss_tag = stochastic_result(ctx)
    ok_saving = logic.meets(s, "milp_saving_pct", milp["saving_pct"])
    constraints = milp["constraints"]
    n_ok = sum(constraints.values())
    all_ok = n_ok == len(constraints)
    tip_rows = "".join(
        f'<span class="{"ok" if ok else "bad"}">{"✓" if ok else "✗"} {name}</span>'
        for name, ok in constraints.items()
    )
    def chip(key: str, value: float) -> str:
        """기준 충족 칩 (초록 ✓ / 빨강 ✗)."""
        ok = logic.meets(s, key, value)
        return (f'<em class="vpp-chk {"ok" if ok else "bad"}">'
                f'{logic.target_text(s, key)} {"✓" if ok else "✗"}</em>')

    def tile(label: str, value: str, sub: str, key: str | None = None, raw: float = 0) -> str:
        badge_html = chip(key, raw) if key else ""
        return (f'<div class="vpp-tile opt"><div><span>{label}</span><small>{sub}</small></div>'
                f"<div><b>{value}</b>{badge_html}</div></div>")

    target = s.targets["milp_saving_pct"]
    vmax = max(target, milp["saving_pct"]) * SAVING_BAR_SCALE
    saving_bar = _bullet(milp["saving_pct"], vmax, C_GREEN if ok_saving else C_RED,
                         [0, target, vmax], marker=target)

    # 탄소 감축 계획 (같은 응답의 부가 블록). 기본 계획은 비용 최소 해 그대로다.
    red = live["carbon_reduction"] if live else None
    carbon_tile = ""
    if red and red["valid"]:
        sub = f'운영비 {red["cost_increase_pct"]:+.1f}%'
        if red["cost_reduction_pct"] is not None:
            sub += f' · 감축 후 절감 {red["cost_reduction_pct"]:.1f}%'
        carbon_tile = tile("탄소 감축", f'{red["reduction_pct"]:.1f}%', sub,
                           "carbon_cut_pct", red["reduction_pct"])
    elif red:
        detail = (f'최대 {red["max_reduction_pct"]:.1f}% 가능'
                  if red["max_reduction_pct"] is not None else f'풀이 {red["status"]}')
        carbon_tile = tile("탄소 감축", "미달", f'목표 {red["target_pct"]:g}% · {detail}')

    with card(key="vpp-opt"):
        html(
            '<div class="vpp-kpi-head">'
            f"<span>최적화 결과{tag}</span></div>"
            '<div class="vpp-kpi-row">'
            f'<span class="vpp-kpi-value" style="color:{C_GREEN if ok_saving else C_RED}">'
            f'{milp["saving_pct"]:.1f}<span class="u">%</span></span>'
            '<span class="vpp-hero-sub">비용 절감'
            f'{chip("milp_saving_pct", milp["saving_pct"])}</span></div>'
            f"{saving_bar}"
            '<div class="vpp-tiles">'
            + tile("MILP 비용" if live else "MILP 연료비", won(milp["milp_cost_won"]),
                   f'Rule-based {won(milp["rule_cost_won"])}')
            + tile("API 응답", f'{milp["latency_s"]:.1f}초', latency_sub,
                   "milp_latency_s", milp["latency_s"])
            + tile(f"VSS{vss_tag}", f'{vss["vss_pct"]:.1f}%',
                   f'시나리오 {vss["n_scenarios"]}개',
                   "vss_pct", vss["vss_pct"])
            + carbon_tile
            + "</div>"
        )
        html(
            f'<div class="vpp-checktip {"ok" if all_ok else "bad"}" tabindex="0">'
            f'<span class="ic">{"✓" if all_ok else "✗"}</span>'
            f"<span>제약 조건 {n_ok}/{len(constraints)}</span>"
            f'<div class="tip"><b>MILP 제약 조건</b>{tip_rows}</div></div>'
        )


def _scenario_reserve(row: pd.Series, scenario: logic.CrisisScenario) -> float:
    """시나리오 반영 예비율 (%)."""
    demand, capacity = logic.apply_scenario(row, scenario)
    return (capacity - demand) / demand * 100


def _crisis_basis(ctx: Context) -> tuple[pd.DataFrame, pd.Series, str]:
    """위기 시나리오를 적용할 (하루 시계열, 관측 시각 행, 출처 태그).

    collector 실측 수급(같은 날 수요·공급능력·태양광)이 있으면 그것, 없으면 목업 하루.
    """
    real = ctx.real
    if real is not None and real.balance is not None:
        day = real.balance
        return day, day.loc[day.hour == ctx.hour].iloc[0], real.tag
    return ctx.df, ctx.now, mock_tag()


def _render_crisis(ctx: Context) -> None:
    """위기 시나리오 시뮬레이션 — 선택 시나리오 적용 결과 + 3종 하루 최저 예비율.

    위기 시나리오 카드 안에서 그린다 (render_crisis_card).
    """
    s = ctx.settings
    day, now, tag = _crisis_basis(ctx)
    names = [sc.name for sc in s.crisis]
    # 바로 아래가 위젯이라 Streamlit 마크다운의 음수 하단 여백(-1rem)을 메운다
    html('<div class="vpp-kpi-head vpp-divider" style="margin-bottom:1.65rem">'
         f"<span>위기 시나리오{tag}</span></div>")
    choice = st.selectbox("시나리오", ["없음", *names], key="crisis_scenario",
                          label_visibility="collapsed")
    base = now.reserve_pct
    new = base if choice == "없음" else _scenario_reserve(now, s.crisis[names.index(choice)])
    label, css_class = logic.reserve_status(s, new)
    html(
        '<div class="vpp-kpi-row">'
        f'<span class="vpp-kpi-sub">{ctx.hour}시 평시 {base:.1f}% →</span>'
        f'<span class="vpp-kpi-value" style="color:{STATUS_COLOR[css_class]}">'
        f'{new:.1f}<span class="u">%</span></span>{badge(label, css_class)}</div>'
    )

    lo, hi, crit = -10.0, 30.0, s.targets["crisis_reserve_pct"]

    def pos(v: float) -> float:
        return min(max((v - lo) / (hi - lo), 0.0), 1.0) * 100

    rows = []
    for _, r in logic.crisis_table(day, s).iterrows():
        v, ok = r["최저 예비율(%)"], bool(r[logic.crisis_ok_column(s)])
        color = C_GREEN if ok else C_RED
        rows.append(
            f'<div class="vpp-crisis-row"><span class="n">{r["시나리오"]}</span>'
            f'<span class="bar"><i style="width:{pos(v):.1f}%;background:{color}"></i>'
            f'<em style="left:{pos(crit):.1f}%"></em></span>'
            f'<b style="color:{color}">{v:.1f}%</b></div>'
        )
    html(f'<div class="vpp-crisis-cap">하루 중 최저 예비율 (세로선 = {crit:g}%)</div>'
         + "".join(rows))


def _period_x(ctx: Context) -> pd.Series:
    """기간 차트 x축: 하루면 시(0~23), 여러 날이면 시각."""
    return ctx.period.hour if ctx.days == 1 else ctx.period.ts


def _period_axis(fig: go.Figure, ctx: Context) -> go.Figure:
    """여러 날이면 x축을 날짜 눈금으로."""
    if ctx.days > 1:
        fig.update_xaxes(tickformat="%m/%d", dtick=86400000 * max(1, ctx.days // 7))
    return fig


def _render_real_carbon(real: RealMix) -> None:
    """실측 하루의 시간대별 탄소 배출량 = 발전원별 실측 출력 x 배출계수."""
    carbon = logic.real_carbon_by_hour(real.mix, real.co2)
    with card():
        html(
            f'<div class="vpp-kpi-head"><span>탄소 배출량 추이{real.tag}</span>'
            "</div>"
            '<div class="vpp-kpi-row">'
            f'<span class="vpp-kpi-value sm">{ton(carbon.sum())}</span>'
            '<span class="vpp-kpi-sub">일간 · 실제 계통 (ESS 비교 없음)</span></div>'
        )
        fig = go.Figure()
        _carbon_main(fig, carbon.index, carbon.values, "실측")
        st.plotly_chart(_compact_chart(fig, H_SMALL, "tCO2", "시"), width="stretch",
                        key="c_carbon", config=NO_BAR)


def _signed_pct(value: float) -> str:
    """증감률을 색과 부호를 붙여 표시한다 (배출이 늘면 빨강)."""
    return (f'<b style="color:{C_RED if value > 0 else C_GREEN}">'
            f'{"+" if value > 0 else ""}{value:.2f}%</b>')


def _render_milp_carbon(with_ess: dict, no_ess: dict) -> None:
    """MILP 계획 하루의 시간대별 배출 (ESS 연계 / ESS 없음 / 탄소 감축 계획).

    감축 계획은 같은 MILP 응답의 carbon_reduction 블록이다. 제약 재검증을 통과한
    계획만 그린다.
    """
    t = logic.carbon_tradeoff(with_ess, no_ess)
    red = with_ess["carbon_reduction"]
    cut = red if red and red["valid"] else None
    hours = list(range(len(with_ess["carbon_hourly_ton"])))
    with card():
        html(
            f'<div class="vpp-kpi-head"><span>탄소 배출량 추이{milp_tag(with_ess)}</span>'
            "</div>"
            '<div class="vpp-kpi-row">'
            f'<span class="vpp-kpi-value sm">{ton(t["with_ess_ton"])}</span>'
            f'<span class="vpp-kpi-sub">일간 · ESS 연계 {_signed_pct(t["ess_pct"])}'
            f' · Rule-based 대비 {_signed_pct(t["rule_pct"])}'
            + (f' · 감축 계획 {_signed_pct(-cut["reduction_pct"])}' if cut else "")
            + "</span></div>"
        )
        fig = go.Figure()
        _carbon_main(fig, hours, with_ess["carbon_hourly_ton"], "ESS 연계")
        _carbon_ref(fig, hours, no_ess["carbon_hourly_ton"], "ESS 없음")
        if cut:
            fig.add_scatter(
                x=hours, y=cut["hourly_ton"], mode="lines",
                name=f'탄소 감축 {cut["target_pct"]:g}%',
                line=dict(color=C_GREEN, width=2, shape="spline"),
            )
        st.plotly_chart(_compact_chart(fig, H_SMALL, "tCO2", "시"), width="stretch",
                        key="c_carbon", config=NO_BAR)


def render_carbon(ctx: Context) -> None:
    """시간대별 탄소 배출량.

    우선순위: MILP 계획(ESS 연계 / ESS 없음 / 탄소 감축 계획) → collector 실측 하루
    → 분석 기간 목업.
    """
    pair = milp_carbon_pair(ctx)
    if pair is not None:
        _render_milp_carbon(*pair)
        return
    if ctx.real is not None:
        _render_real_carbon(ctx.real)
        return
    df, x = ctx.period, _period_x(ctx)
    total, base = df.carbon_ton.sum(), df.carbon_no_ess_ton.sum()
    diff = total - base
    with card():
        html(
            f'<div class="vpp-kpi-head"><span>탄소 배출량 추이{mock_tag()}</span>'
            f'<small>{ctx.period_label}</small></div>'
            '<div class="vpp-kpi-row">'
            f'<span class="vpp-kpi-value sm">{ton(total)}</span>'
            f'<span class="vpp-kpi-sub">{"일간" if ctx.days == 1 else "기간 합계"} · ESS 연계 '
            f'<b style="color:{C_RED if diff > 0 else C_GREEN}">'
            f'{"+" if diff > 0 else ""}{diff / base * 100:.2f}%</b></span></div>'
        )
        fig = go.Figure()
        _carbon_main(fig, x, df.carbon_ton, "ESS 연계")
        _carbon_ref(fig, x, df.carbon_no_ess_ton, "ESS 없음")
        fig = _compact_chart(fig, H_SMALL, "tCO2", "시" if ctx.days == 1 else "")
        st.plotly_chart(_period_axis(fig, ctx), width="stretch", key="c_carbon",
                        config=NO_BAR)


def render_ess(ctx: Context) -> None:
    """ESS 충/방전·SoC 와 피크 감소율.

    dispatch_api 가 있으면 MILP(peak_shaving) 계획 하루치, 없으면 분석 기간 목업
    (기간 최대 피크 기준).
    """
    s = ctx.settings
    live = milp_result(ctx, "peak_shaving")
    planned = bool(live and live["ess"])
    if planned:
        ess = live["ess"]
        df = logic.milp_ess_frame(ess)
        x = df["hour"]
        before, after = ess["peak_before_mw"], ess["peak_after_mw"]
        cut_pct = ess["peak_reduction_pct"]
        tag, period = milp_tag(live, "MILP·peak"), ""  # 계획 날짜는 화면 제목 줄에 있다
    else:
        df, x = ctx.period, _period_x(ctx)
        before, after, cut_pct = logic.peak_reduction(df)
        tag, period = mock_tag(), ctx.period_label
    ok = logic.meets(s, "ess_peak_cut_pct", cut_pct)
    with card():
        html(
            f'<div class="vpp-kpi-head"><span>ESS 충/방전 · SoC{tag}</span>'
            f'<small>{period}{" · " if period else ""}'
            f'{logic.target_text(s, "ess_peak_cut_pct")}</small></div>'
            '<div class="vpp-kpi-row">'
            f'<span class="vpp-kpi-value sm" style="color:{C_GREEN if ok else C_RED}">'
            f'{cut_pct:.1f}%</span>'
            f'<span class="vpp-kpi-sub">피크 감소 {pw(before)} → {pw(after)}</span></div>'
        )
        style = _CHART["style"]
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        fig.add_bar(x=x, y=df["ess_discharge_mw"], name="방전", marker_color=style.bar_discharge)
        fig.add_bar(x=x, y=-df["ess_charge_mw"], name="충전", marker_color=style.bar_charge,
                    marker_pattern=CHARGE_HATCH if style.charge_hatch else None)
        fig.add_scatter(
            x=x, y=df["ess_soc_pct"], name="SoC", showlegend=False,  # 오른쪽 축 제목으로 알린다
            line=dict(color=style.soc, width=2, shape=_line_shape()), secondary_y=True,
        )
        fig.update_traces(marker_line_width=0, marker_cornerradius=3, selector=dict(type="bar"))
        fig.update_layout(barmode="relative", bargap=0.2 if planned or ctx.days == 1 else 0)
        fig = _compact_chart(fig, H_SMALL, "MW", "시" if planned or ctx.days == 1 else "")
        if not planned:
            fig = _period_axis(fig, ctx)
        # 오른쪽 축 = SoC (%). 선과 같은 색 눈금으로 어느 축인지 알리고, 맨 위 눈금 자리에
        # 축 이름을 적는다 (주석으로 넣으면 좁은 카드에서 여백 밖으로 잘린다)
        fig.update_yaxes(range=[0, 100], secondary_y=True, gridcolor="rgba(0,0,0,0)",
                         tickvals=[25, 50, 75, 100], ticktext=["25%", "50%", "75%", "SoC"],
                         tickfont=dict(size=11, color=style.soc))
        # 범례(방전·충전)는 왼쪽 위로 옮겨 오른쪽 위의 축 이름 "SoC" 와 붙지 않게 한다
        fig.update_layout(legend=dict(x=0, xanchor="left"))
        st.plotly_chart(fig, width="stretch", key="c_ess", config=NO_BAR)


# 통합 관제는 과제 원문이 요구한 것만, 같은 출처끼리 한 줄에 둔다.

OVERVIEW_HOUR_DEFAULT = 19  # 다른 페이지 사이드바의 '관측 시각' 기본값과 같다
SAVING_BAR_SCALE = 1.5  # 절감률 막대의 눈금 끝 = 기준의 1.5배 (기준선이 막대 2/3 지점에 온다)

# 이 페이지를 그릴 때만 들어가는 CSS (다른 페이지에는 영향이 없다)
OVERVIEW_CSS = """
<style>
/* 실시간 수급 한 줄: 예비율 링 · 수요 · 공급 능력 · SMP. 칸 사이는 1px 선 */
.vpp-d-flow {
    display: grid; align-items: center; gap: 0 2rem;
    grid-template-columns: auto minmax(0, 1fr) minmax(0, 1fr) auto;
    padding-bottom: .6rem;  /* 마크다운 음수 하단 여백 보정 */
}
.vpp-d-flow .g + .g { border-left: 1px solid var(--vpp-line); padding-left: 2rem; }
.vpp-d-flow .ringbox { display: flex; align-items: center; gap: 1.1rem; }
.vpp-d-flow .vpp-ring { width: 116px; margin: 0; }
.vpp-d-flow .vpp-ring::before { inset: 10px; }
.vpp-d-flow .vpp-ring .tick { height: 15px; transform-origin: 1px 61px; }
.vpp-d-flow .vpp-ring .in b { font-size: 1.65rem; }
.vpp-d-flow .vpp-ring .in b small { font-size: .8rem; }
.vpp-d-flow .lb { font-size: .85rem; color: var(--vpp-muted); }
.vpp-d-flow .v {
    display: flex; align-items: baseline; gap: .6rem; white-space: nowrap;
    font-size: 1.7rem; font-weight: 700; line-height: 1.2; color: var(--vpp-text);
    font-variant-numeric: tabular-nums;
}
.vpp-d-flow .v small {
    font-size: .85rem; font-weight: 500; color: var(--vpp-muted); margin-left: -.35rem;
}
.vpp-d-flow .sub { font-size: .78rem; color: var(--vpp-muted); margin-top: .15rem; }
.vpp-d-flow .sub b { color: var(--vpp-text); font-weight: 600; }
.vpp-d-flow .vpp-bullet { margin: .45rem 0 0; }
.vpp-d-flow .vpp-legend { margin-top: .5rem; flex-direction: column; gap: .15rem; }
/* 큰 숫자는 흰색으로 둔다. 색은 상태(정상·경고·위험)와 발전원 구분에만 쓴다 */
.vpp-kpi-value { color: var(--vpp-text); }
/* 출처 태그(실측 · MILP 계획)도 중립색 — 초록은 상태(Normal · 기준 충족)에만 쓴다 */
.vpp-src.live { color: var(--vpp-text); background: rgba(148,163,184,.16); font-weight: 600; }
/* 화면 제목 한 줄: 이름 + 데이터 기준 시각 */
.vpp-d-title { display: flex; align-items: baseline; flex-wrap: wrap; gap: .2rem .9rem; }
.vpp-d-title h1 {
    margin: 0; padding: 0; font-size: 1.35rem; font-weight: 700; color: var(--vpp-text);
}
.vpp-d-title [data-testid="stHeaderActionElements"] { display: none; }
.vpp-d-title small { font-size: .8rem; color: var(--vpp-muted); }
/* 절감률 막대는 큰 값과 타일 사이에 끼므로 위아래 여백을 줄인다 */
.st-key-vpp-opt .vpp-bullet { margin: .7rem 0 .2rem; }
/* 위기 시나리오가 자기 카드를 가지므로 위쪽 구획선을 지운다 */
.st-key-vpp-d-crisis .vpp-divider { border-top: none; padding-top: 0; margin-top: 0; }
/* 좁은 화면에서도 Merit Order 를 넓게 둔다 (기존 2 x 2 규칙을 이 페이지에서만 덮는다) */
@media (max-width: 1500px) {
    div[data-testid="stHorizontalBlock"]:has(.st-key-vpp-opt)
        > div[data-testid="stColumn"]:first-child { flex: 2.2 1 60% !important; }
    div[data-testid="stHorizontalBlock"]:has(.st-key-vpp-opt)
        > div[data-testid="stColumn"]:last-child { flex: 1 1 30% !important; }
}
</style>
"""


def render_overview_sidebar(
    settings: Settings, health: dict[str, ApiResult], default_day: date | None = None,
    show_period: bool = True,
) -> tuple[date, date]:
    """통합 관제 사이드바: 분석 기간 · 보기 설정 · 서비스 상태만 둔다. 분석 기간을 돌려준다.

    show_period=False 면 분석 기간을 그리지 않고 (default_day, default_day) 를 돌려준다 —
    지금 메뉴의 분석 기간은 분석 페이지 안에 있다.
    """
    with st.sidebar:
        first = default_day or date.today()
        period = render_period_input(default_day) if show_period else (first, first)
        st.toggle("큰 단위로 보기 (GW · 억원 · 천t)", value=True, key="compact_units")
        # 알람 기준은 예비율 링 옆 범례에 이미 있다
        _render_service_status(settings, health, alarm_note=False)
    return period


def _overview_assumptions(settings: Settings) -> tuple[int, logic.Adjust]:
    """통합 관제의 관측 시각·조정값. 위젯(위기 시나리오 카드 안)보다 먼저 세션 값에서 읽는다."""
    ss = st.session_state
    ss.setdefault("overview_hour", OVERVIEW_HOUR_DEFAULT)
    for key, value in _adjust_defaults(settings).items():
        ss.setdefault(key, value)
    return ss.overview_hour, _adjust_from_state()


def render_title(ctx: Context) -> None:
    """화면 제목 한 줄: 화면 이름과 아래 카드들이 쓰는 데이터의 기준 시각."""
    real = logic.latest_supply(fetch_collector(ctx.urls["collector"], "power_demand", 13))
    plan = milp_result(ctx)
    basis = " · ".join([
        f'실시간 수급 {real["ts"]:%m/%d %H:%M} 실측' if real else "실시간 수급 목업",
        f'급전 계획 {plan["day"]:%m/%d} 하루 (MILP)' if plan else "급전 계획 목업",
    ])
    html(f'<div class="vpp-d-title"><h1>통합 관제</h1><small>{basis}</small></div>')


def render_balance(ctx: Context) -> None:
    """실시간 전력 수급 한 줄 (기능 요구 10): 예비율 · 수요 · 공급 능력 게이지와 SMP.

    세 게이지를 collector 실측 한 번(같은 시각)에서 만든다 — 카드마다 따로 읽으면 한 화면의
    숫자가 서로 다른 시각일 수 있다. 실측이 없으면 관측 시각의 목업.
    """
    s, now, prev = ctx.settings, ctx.now, ctx.prev
    res = fetch_collector(ctx.urls["collector"], "power_demand", 13)
    real = logic.latest_supply(res)
    if real:
        last = logic.latest_demand(res)
        supply, demand, reserve = real["supply_mw"], real["demand_mw"], real["reserve_pct"]
        demand_prev = last["prev_mw"] if last and last["ts"] == real["ts"] else None
        d_supply = _pct_change(supply, real["prev_supply_mw"]) if real["prev_supply_mw"] else None
        d_demand = _pct_change(demand, demand_prev) if demand_prev else None
        d_reserve = (None if real["prev_reserve_pct"] is None
                     else reserve - real["prev_reserve_pct"])
        tag, since = real_tag("실측"), "1시간 전 대비"  # 기준 시각은 화면 제목 줄에 있다
    else:
        supply, demand, reserve = now.available_capacity_mw, now.demand_mw, now.reserve_pct
        d_supply = _pct_change(supply, prev.available_capacity_mw)
        d_demand = _pct_change(demand, prev.demand_mw)
        d_reserve = reserve - prev.reserve_pct
        tag, since = mock_tag(), "전 시간 대비"

    def change(value: float | None, unit: str = "%") -> str:
        return "" if value is None else _delta(value, unit)  # 비교 기준은 머리글에 한 번만

    label, css_class = logic.reserve_status(s, reserve)
    crit, warn = s.reserve_critical_pct, s.reserve_warning_pct
    scale = 1000 if compact() else 1
    gmax = 110000 / scale  # 기존 수요·공급 게이지와 같은 눈금
    ticks = [0, 55000 / scale, gmax]
    d_value, d_unit = pw(demand).split(" ")
    s_value, s_unit = pw(supply).split(" ")
    demand_bar = _bullet(demand / scale, gmax, C_BLUE, ticks)
    supply_bar = _bullet(supply / scale, gmax, C_BLUE, ticks, marker=demand / scale,
                         stripe_from=demand / scale)

    smp_res = fetch_collector(ctx.urls["collector"], "smp", 1)
    smp = logic.latest_row(smp_res) if smp_res.ok else None
    if smp and smp.get("smp_won_per_kwh") is not None:
        smp_cell = (f'<div class="v">{smp["smp_won_per_kwh"]:,.1f}<small>원/kWh</small></div>'
                    '<div class="sub">계통한계가격</div>')
    else:
        smp_cell = '<div class="v">–</div><div class="sub">collector 응답 없음</div>'

    with card(stretch=False, key="vpp-d-balance"):
        html(
            f'<div class="vpp-kpi-head"><span>실시간 전력 수급{tag}</span>'
            f'<small>증감 = {since}</small></div>'
            '<div class="vpp-d-flow vpp-alarm">'
            '<div class="g ringbox">'
            f"{_reserve_ring(reserve, STATUS_COLOR[css_class], label, css_class, crit, warn)}"
            f'<div><div class="lb">예비율</div><div class="sub">{change(d_reserve, "%p")}</div>'
            '<div class="vpp-legend sub">'
            f'<span><i style="background:{C_RED}"></i>Critical &lt;{crit:g}%</span>'
            f'<span><i style="background:{C_YELLOW}"></i>Warning &lt;{warn:g}%</span>'
            "</div></div></div>"
            f'<div class="g"><div class="lb">전력 수요</div>'
            f'<div class="v">{d_value}<small>{d_unit}</small></div>'
            f'{demand_bar}<div class="sub">{change(d_demand)}</div></div>'
            f'<div class="g"><div class="lb">공급 능력</div>'
            f'<div class="v">{s_value}<small>{s_unit}</small></div>{supply_bar}'
            f'<div class="sub">빗금 = 예비력 <b>{pw(supply - demand)}</b> · '
            f"{change(d_supply)}</div></div>"
            f'<div class="g"><div class="lb">SMP</div>{smp_cell}</div>'
            "</div>"
        )


def render_crisis_card(ctx: Context) -> None:
    """위기 시나리오를 자기 카드에 둔다. 이 카드에만 먹는 가정 조정도 여기서 연다."""
    with card(key="vpp-d-crisis"):
        _render_crisis(ctx)
        # 빈 칸: Streamlit 마크다운의 음수 하단 여백(-1rem) 때문에 위아래 요소가 겹친다
        html('<div style="height:1.6rem"></div>')
        # 수요·태양광 등 조정값은 목업 시계열에만 먹는다. 실측 기준일 때는 시각만 고른다
        mock = ctx.real is None or ctx.real.balance is None
        with st.popover("가정 조정" if mock else "관측 시각", width="stretch"):
            st.slider("관측 시각 (시)", 0, 23, key="overview_hour")
            if mock:
                render_adjust_controls(ctx.settings)


def page_overview() -> None:
    """통합 관제 — 과제 원문이 요구한 여섯 가지만, 같은 출처끼리 한 줄에 둔다.

    1줄 실시간 수급(실측) · 2줄 급전 계획(MILP) · 3줄 탄소 · ESS · 위기 시나리오.
    """
    ctx = _ctx()
    render_title(ctx)
    render_adjust_notice(ctx)
    render_balance(ctx)

    with chart_style(OVERVIEW_STYLE):  # 차트 색·표기는 이 페이지에서만 바꾼다
        merit, opt = st.columns([2.6, 1])
        with merit:
            render_merit_order(ctx)
        with opt:
            render_optimization(ctx)

        c1, c2, c3 = st.columns(3)
        with c1:
            render_carbon(ctx)
        with c2:
            render_ess(ctx)
        with c3:
            render_crisis_card(ctx)
    html(OVERVIEW_CSS)  # 맨 끝에 둔다 — 맨 위에 두면 빈 요소가 카드 간격만큼 자리를 차지한다


# ── 통합 관제 (3D) ───────────────────────────────────────────────────────────


@st.cache_data
def unit_specs() -> dict[str, tuple[str, float]]:
    """generators.yaml 유닛 사양 (발전원별 전체 기수)."""
    return logic.load_unit_specs()


def live_vss(ctx: Context) -> dict | None:
    """dispatch_api 가 미리 계산한 Two-Stage 결과. 없거나 계산 중이면 None (목업 금지)."""
    if not ctx.health["dispatch_api"].ok:
        return None
    res = fetch_stochastic_latest(ctx.urls["dispatch_api"])
    try:
        return logic.parse_stochastic_latest(res.data) if res.ok else None
    except (KeyError, TypeError, ValueError):
        return None


def page_vpp_view() -> None:
    """통합 관제 (3D) — MILP 급전 계획을 3D 전력망으로 + 과제가 요구하는 나머지 화면 (vpp_view).

    3D·위기는 계획 기준, 실시간 수급 게이지는 collector 실측(통합 관제와 같은 값)이다. MILP 는 통합
    관제와 같은 호출(기본 계획 + peak_shaving)이라 캐시를 같이 쓴다. 목업은 쓰지 않는다:
    계획·예측이 없으면 화면이 비어 있다고 말한다.
    """
    ctx = _ctx()
    # 태양광·풍력은 MILP 계획이 쓴 기준 예측 그대로 (dispatch_api). forecast_api 를 따로 부르면
    # 실시간 계획일과 날짜가 어긋난다 (태양광·풍력 실측이 4주쯤 늦어 예측 시작이 다르다)
    renew = logic.parse_base_renewables({})
    if ctx.health["dispatch_api"].ok:
        res = fetch_dispatch_base(ctx.urls["dispatch_api"])
        try:
            if res.ok:
                renew = logic.parse_base_renewables(res.data)
        except (KeyError, TypeError, ValueError):
            pass
    smp_res = fetch_collector(ctx.urls["collector"], "smp", 1)
    smp = logic.latest_row(smp_res) if smp_res.ok else None
    realtime = logic.latest_supply(fetch_collector(ctx.urls["collector"], "power_demand", 13))
    # 실시간 수급 확대 화면: 최근 12시간 (5분 x 145행) 실측 예비율을 10분 간격으로
    trend = logic.supply_trend(fetch_collector(ctx.urls["collector"], "power_demand", 145))
    view = vpp_view.build_view(milp_result(ctx), renew, unit_specs(), ctx.settings,
                               (smp or {}).get("smp_won_per_kwh"), ctx.hour,
                               realtime=realtime, peak=milp_result(ctx, "peak_shaving"),
                               vss=live_vss(ctx), trend=trend, co2=fuel_co2())
    vpp_page.render(view)


# ── 분석 (탄소·ESS 기간 분석) ────────────────────────────────────────────────


@st.cache_data(ttl=CFG.api.ttl_period_s, show_spinner=False)
def fetch_milp_period(
    base_url: str, net: tuple[float, ...], start: str,
) -> tuple[ApiResult, ApiResult]:
    """POST /dispatch/milp 두 번 — 분석 기간의 실측 순수요를 ESS 있음·없음으로 다시 푼다.

    ESS 는 peak_shaving (피크 감소 KPI 를 재는 모드). ESS 없음은 탄소 비교용. 7일이면 한 번에
    40초 안팎이라 두 호출을 동시에 보낸다.
    """
    def solve(use_ess: bool) -> ApiResult:
        payload: dict = {"horizon_h": len(net), "net_demand_mw": list(net), "start": start,
                         "include_units": False, "ess_mode": "peak_shaving", "use_ess": use_ess}
        return logic.call_api("POST", f"{base_url}{API_PREFIX}/dispatch/milp", payload=payload,
                              timeout=CFG.api.timeout_period_s)

    with ThreadPoolExecutor(max_workers=2) as pool:
        with_ess, without_ess = pool.map(solve, (True, False))
    return with_ess, without_ess


def _period_label(start: date, end: date) -> str:
    days = (end - start).days + 1
    return f"{start:%m/%d} 하루" if days == 1 else f"{start:%m/%d}–{end:%m/%d} · {days}일"


def render_analysis_period(last_day: date | None) -> tuple[date, date]:
    """분석 기간 (과제 모듈 3 입력 "대시보드에서 분석 기간 선택"). 최대 7일, 실측이 있는 날까지."""
    today = date.today()
    last = last_day or today
    picked = st.date_input(
        "분석 기간 (탄소 · ESS)", value=(last, last), key="analysis_period",
        min_value=today - timedelta(days=365), max_value=last, format="YYYY-MM-DD",
        help=f"시작·끝 날짜를 차례로 고른다. 최대 {logic.ANALYSIS_MAX_DAYS}일 — MILP 는 한 번에 "
             "168시간까지 푼다 (넘으면 끝 날짜 기준으로 자른다). "
             "실측이 있는 날까지만 고를 수 있다.",
    )
    days = list(picked) if isinstance(picked, (tuple, list)) else [picked]
    if not days:  # 범위를 고르는 도중
        return last, last
    return logic.clamp_period(days[0], days[-1], logic.ANALYSIS_MAX_DAYS)


def period_analysis(ctx: Context, start: date, end: date) -> dict:
    """그 기간 실측 순수요로 MILP 를 ESS 있음(peak_shaving)·없음 두 번 풀어 탄소·ESS 를 비교한다."""
    label, settings = _period_label(start, end), ctx.settings
    if not ctx.health["collector"].ok:
        return analysis_view.build_period(settings, label, [], None, None, "collector 응답 없음")
    if not ctx.health["dispatch_api"].ok:
        return analysis_view.build_period(settings, label, [], None, None, "dispatch_api 응답 없음")
    url, span = ctx.urls["collector"], (f"{start} 00:00:00", f"{end} 23:59:59")
    demand = logic.rows_frame(fetch_collector_range(url, "power_demand", *span), ("demand_mw",))
    trading = logic.rows_frame(fetch_collector_range(url, "trading_by_fuel", *span),
                               ("trade_mwh",))
    net = logic.period_net_demand(demand, trading, start, (end - start).days + 1)
    if net is None:
        return analysis_view.build_period(
            settings, label, [], None, None,
            "그 기간 실측에 빈 시간이 있어 MILP 에 넣을 수 없습니다 — 다른 기간을 골라 주세요")
    values, ts = net
    with st.spinner(f"{label} 실측 수요로 MILP 재계획 중 (ESS 있음·없음 두 번, "
                    "7일이면 1분 남짓 — 같은 기간은 다음부터 바로)"):
        results = fetch_milp_period(ctx.urls["dispatch_api"], tuple(values), ts[0].isoformat())
    plans = []
    for res in results:
        try:
            plans.append(logic.parse_milp(res.data, res.latency_s) if res.ok else None)
        except (KeyError, TypeError, ValueError):
            plans.append(None)
        if plans[-1] is None:
            return analysis_view.build_period(settings, label, [], None, None,
                                              f"MILP 재계획 실패 ({res.error or '해 없음'})")
    return analysis_view.build_period(settings, label, ts, plans[0], plans[1],
                                      names=COLLECTOR_FUEL_KO)


def page_analysis_view() -> None:
    """분석 — 탄소·ESS 기간 분석 (과제 모듈 3: 분석 기간 → 시간대별 탄소, ESS 충·방전, 피크 감소).

    목업은 쓰지 않는다: 서비스가 없으면 화면이 그 자리에 "응답 없음" 과 이유를 쓴다.
    """
    ctx = _ctx()
    start, end = render_analysis_period(ctx.real.day if ctx.real else None)
    an_page.render(period_analysis(ctx, start, end))


# ── 분석 상세 ────────────────────────────────────────────────────────────────


def render_forecast(ctx: Context) -> None:
    """168h 수요 예측 + 90% PI 와 예측 성능 지표. forecast_api 가 없으면 목업."""
    settings = ctx.settings
    fc, metrics, live, latency = forecast_result(ctx)
    panel_title("수요 예측 · 90% 예측구간 (168h)", source_tag(live, latency))

    fig = go.Figure()
    fig.add_scatter(
        x=fc.hour, y=fc.demand_hi_mw, mode="lines", line=dict(width=0),
        showlegend=False, hoverinfo="skip",
    )
    fig.add_scatter(
        x=fc.hour, y=fc.demand_lo_mw, mode="lines", line=dict(width=0), fill="tonexty",
        fillcolor="rgba(56,189,248,.12)", name="90% PI",
    )
    fig.add_scatter(x=fc.hour, y=fc.demand_fc_mw, mode="lines", name="예측",
                    line=dict(color=C_BLUE, width=2.5, shape="spline"))
    if "demand_actual_mw" in fc:  # 목업만 실측이 있다 (forecast_api 는 미래 예측)
        fig.add_scatter(x=fc.hour, y=fc.demand_actual_mw, mode="lines", name="실측",
                        line=dict(color=C_ORANGE, width=1.6, shape="spline"))
    fig.add_vline(x=23.5, line=dict(color="rgba(255,255,255,.35)", dash="dash"))
    fig.update_layout(legend=dict(orientation="h", y=-0.2),
                      xaxis_title="예측 시점 (h ahead)", yaxis_title="MW")
    st.plotly_chart(style_dark(fig, height=300), width="stretch", key="c_forecast")

    if not live:
        html(
            kpi_badge(settings, "mape_24h_pct", "MAPE 24h", metrics["mape_24h_pct"])
            + kpi_badge(settings, "mape_168h_pct", "MAPE 168h", metrics["mape_168h_pct"])
            + kpi_badge(settings, "pi_coverage_pct", "PI Coverage", metrics["pi_coverage_pct"])
            + kpi_badge(settings, "nmae_solar_pct", "태양광 nMAE", metrics["nmae_solar_pct"])
            + kpi_badge(settings, "nmae_wind_pct", "풍력 nMAE", metrics["nmae_wind_pct"])
        )
        st.caption("목업 — forecast_api 응답 없음. nMAE 는 설비용량 기준 정규화. "
                   "점선 왼쪽이 24h ahead 구간.")
        return

    # forecast_api 지표는 시험 구간에서 API 와 같은 방식으로 잰 성적이다 (logic.parse_forecast)
    horizon = metrics["mape_horizon"]
    badges = kpi_badge(settings, f"mape_{horizon}_pct", f"MAPE {horizon}",
                       metrics[f"mape_{horizon}_pct"])
    badges += kpi_badge(settings, "pi_coverage_pct", "PI Coverage", metrics["pi_coverage_pct"])
    for code, label in (("solar", "태양광"), ("wind", "풍력")):
        if f"nmae_{code}_pct" in metrics:
            badges += kpi_badge(settings, f"nmae_{code}_pct", f"{label} nMAE",
                                metrics[f"nmae_{code}_pct"])
    html(badges)
    re_start = metrics.get("solar_start")
    st.caption(
        f"{metrics['model']} · 예측 시작 {fc.ts.iloc[0]:%m/%d %H}시 (수요 데이터 끝 다음 시각). "
        f"지표는 forecast_api 가 학습에 안 쓴 시험 구간(2주)에서 {horizon} 를 실제로 이어서 "
        "예측해 잰 값이다. nMAE 는 설비용량 기준, Coverage 는 같은 시험 구간의 90% 구간 적중률."
        + (f" 태양광·풍력 예측은 {re_start:%m/%d}부터 (발전원 데이터 끝)." if re_start else "")
    )


def render_optimization_detail(ctx: Context) -> None:
    """MILP 비용·제약과 Two-Stage RP/EV/EEV."""
    s = ctx.settings
    live = milp_result(ctx)
    milp = live or logic.sample_dispatch_summary(ctx.df, ctx.settings)
    tag = milp_tag(live) if live else mock_tag("MILP 목업")
    vss, vss_tag = stochastic_result(ctx, "VSS")
    panel_title("최적화 상세 (MILP · Two-Stage)", tag + vss_tag)
    c1, c2, c3 = st.columns(3)
    c1.metric("MILP 비용 (일간)" if live else "MILP 연료비 (일간)", won(milp["milp_cost_won"]))
    c2.metric("Rule-based 비용" if live else "Rule-based 연료비", won(milp["rule_cost_won"]))
    c3.metric("불확실성 시나리오", f"{vss['n_scenarios']}개")  # Two-Stage 시나리오 수
    c4, c5, c6 = st.columns(3)
    c4.metric("EV", won(vss["ev_won"]))
    c5.metric("EEV", won(vss["eev_won"]))
    c6.metric("RP", won(vss["rp_won"]))
    html(
        kpi_badge(s, "milp_saving_pct", "절감률", milp["saving_pct"])
        + kpi_badge(s, "milp_latency_s", "응답", milp["latency_s"])
        + kpi_badge(s, "vss_pct", "VSS", vss["vss_pct"])
    )
    limit_s = vss.get("time_limit_s")
    limit = "제한 없음" if limit_s is None else f"문제당 제한 {limit_s:.0f}초"
    base = {"forecast_api": "forecast_api 예측", "config": "기본 예측(base_profile)"}.get(
        vss.get("base_source"), "알 수 없음"
    )
    window = f'{vss["start"]:%Y-%m-%d %H시}부터 24시간, ' if vss.get("start") is not None else ""
    gen = {"v4": "v4: 예측구간 x 과거 오차 분포", "v3": "v3: 예측 수요 ±단계, 균등 확률"}.get(
        vss.get("scenario_generator"), "생성기 알 수 없음"
    )
    cond = (
        f" 계산 조건: {window}기준 {base}, "
        f'시나리오 {vss["n_scenarios"]}개 ({gen}), '
        f'{logic.reserve_text(vss["reserve_ratio"], vss["reserve_mw"])}, '
        f'풀이 {vss["status"]} {vss["solve_time_s"]:.0f}초 '
        f"({limit})."
        if "reserve_ratio" in vss else ""
    )
    st.caption(
        "VSS = EEV − RP, VSS% = VSS / EEV. EEV 는 평균 시나리오(EV) 해의 1단계를 고정하고 "
        "전 시나리오로 평가한 기대비용 (docs/formulation.md 3장)." + cond
    )
    if live:
        # 어느 수요로 풀었는지 + dispatch_api 가 남긴 모델링 선택·가정 (예측 대신 사유 포함)
        notes = " · ".join(live["notes"])
        st.caption(f"MILP 수요: {logic.demand_source_text(live)}."
                   + (f" 조건: {notes}" if notes else ""))


def render_crisis_detail(ctx: Context) -> None:
    """시나리오 3종을 관측 시각에 적용한 게이지 + 하루 최저 예비율 표."""
    s = ctx.settings
    day, now, tag = _crisis_basis(ctx)
    panel_title(f"위기 시나리오 상세 ({ctx.hour}시 적용)", tag)
    # 게이지 눈금 범위는 모두 같게 둔다 — 다르면 같은 값도 바늘 위치가 달라 보인다.
    steps = _reserve_steps(s, value_min=-30)
    cols = st.columns(len(s.crisis) + 1)
    items = [("평시", now.reserve_pct)] + [
        (sc.name, _scenario_reserve(now, sc)) for sc in s.crisis
    ]
    for i, (col, (name, value)) in enumerate(zip(cols, items, strict=True)):
        with col:
            gauge_label(name)
            st.plotly_chart(
                _gauge_figure(value, 30, suffix="%", steps=steps, value_min=-30,
                              bar_color=STATUS_COLOR[logic.reserve_status(s, value)[1]]),
                width="stretch", key=f"g_crisis_{i}",
            )
    st.dataframe(logic.crisis_table(day, s), hide_index=True, width="stretch")


def _real_period(ctx: Context) -> pd.DataFrame:
    """분석 기간의 실측 발전원별 출력 (logic.real_period). 응답이 없으면 빈 표."""
    res = fetch_collector_range(ctx.urls["collector"], "trading_by_fuel",
                                f"{ctx.start} 00:00:00", f"{ctx.end} 23:59:59")
    return logic.real_period(logic.rows_frame(res, ("trade_mwh",)), ctx.start, ctx.end)


def _render_real_period_carbon(ctx: Context, real: RealMix) -> None:
    """사이드바 분석 기간의 실측 탄소: 시간대별 추이, 발전원별 내역, 여러 날이면 일별 표."""
    period = _real_period(ctx)
    label = ctx.period_label
    if period.empty:  # 고른 기간에 실측이 없으면 가장 최근 실측 하루를 보여 준다
        hours = pd.to_timedelta(real.mix.hour, unit="h")
        period = real.mix.assign(ts=pd.Timestamp(real.day) + hours, date=real.day)
        label = f"{real.day:%m/%d} 하루 · 고른 기간에 실측 없음"
    panel_title(f"탄소 분석 ({label})", real_tag("실측"))
    hourly = logic.real_period_carbon(period, real.co2)
    one_day = period.date.nunique() == 1
    fig = go.Figure()
    _carbon_main(fig, hourly.index.hour if one_day else hourly.index, hourly.values, "실측")
    fig = _compact_chart(fig, H_SMALL, "tCO2", "시" if one_day else "")
    st.plotly_chart(fig.update_layout(showlegend=False), width="stretch",
                    key="c_carbon_period", config=NO_BAR)
    table = logic.real_carbon_by_fuel(period, real.co2, COLLECTOR_FUEL_KO, real.order)
    st.dataframe(_comma_table(table), hide_index=True, width="stretch")
    if not one_day:
        st.dataframe(
            _comma_table(logic.real_daily_carbon(period, real.co2)), hide_index=True,
            width="stretch",
            column_config={"날짜": st.column_config.DateColumn(format="MM/DD (ddd)")},
        )
    st.caption(
        f"사이드바 분석 기간의 실측 발전량 x 배출계수. 합계 {ton(table['배출량(tCO2)'].sum())}. "
        "배출계수는 config/generators.yaml (IAEA 2022 전과정 기준, 유류·국내탄은 출처 없는 "
        "가정값). 태양광·풍력·기타 재생·양수는 0 으로 본다. ESS 비교는 위 MILP 계획 하루에만 있다."
    )


PARETO_PLAN_KO = {
    "cost_reference": "기준: 비용 최소",
    "minimum_carbon": "탄소 최소",
    "minimum_carbon_cost_tiebreak": "탄소 최소 · 비용 비교 완료",
}


def pareto_plan_label(label: str) -> str:
    """/dispatch/pareto 의 계획 식별자를 화면 설명으로 바꾼다."""
    if label.startswith("target_"):
        return f"감축 목표 {label[7:-3]}%"
    if label.startswith("frontier_"):
        return f"중간 감축 계획 {label[9:]}"
    return PARETO_PLAN_KO.get(label, label)


def _render_carbon_reduction(ctx: Context, milp: dict) -> None:
    """탄소를 어떻게 줄였는지 — 발전원 전환·유닛 운전 변화·감축 비용.

    MILP 응답의 carbon_reduction 블록만 쓴다 (추가 호출 없음). 제약 재검증을
    통과하지 못한 계획은 숫자 대신 상태와 최대 감축 가능률을 보여 준다.
    """
    red = milp["carbon_reduction"]
    if red is None:
        return
    panel_title(f'탄소 감축 (목표 {red["target_pct"]:g}%)', milp_tag(milp))
    if not red["valid"]:
        limit = (f' 현재 설비·수요 조건의 최대 감축 가능률은 {red["max_reduction_pct"]:.2f}% 다.'
                 if red["max_reduction_pct"] is not None else "")
        st.warning(f'목표 {red["target_pct"]:g}% 감축 계획을 확보하지 못했다 '
                   f'(풀이 상태 {red["status"]}).{limit}')
        if red["notes"]:
            st.caption(" · ".join(red["notes"]))
        return
    cut_ton = red["reference_ton"] - red["plan_ton"]
    c1, c2, c3 = st.columns(3)
    c1.metric("탄소 감축", f'{red["reduction_pct"]:.2f}%', f"−{ton(cut_ton)}", delta_color="off")
    c2.metric("운영비 증가", f'{red["cost_increase_pct"]:+.2f}%',
              won(red["plan_cost_won"] - red["reference_cost_won"]), delta_color="off")
    c3.metric("감축 비용", f'{red["abatement_cost_krw_per_ton"]:,.0f} 원/tCO2'
              if red["abatement_cost_krw_per_ton"] is not None else "—")
    badges = kpi_badge(ctx.settings, "carbon_cut_pct", "탄소 감축", red["reduction_pct"])
    if red["cost_reduction_pct"] is not None:
        badges += kpi_badge(ctx.settings, "milp_saving_pct", "감축 후 절감률",
                            red["cost_reduction_pct"])
    html(badges)
    st.dataframe(
        logic.carbon_reduction_by_fuel(red, COLLECTOR_FUEL_KO), hide_index=True,
        width="stretch",
        column_config={
            "발전량 변화(MWh)": st.column_config.NumberColumn(format="%+d"),
            "배출량 변화(tCO2)": st.column_config.NumberColumn(format="%+d"),
        },
    )
    units = logic.carbon_reduction_units(red, COLLECTOR_FUEL_KO)
    if not units.empty:
        st.dataframe(
            units, hide_index=True, width="stretch",
            column_config={
                "발전량 변화(MWh)": st.column_config.NumberColumn(format="%+d"),
                "가동 시간 변화(h)": st.column_config.NumberColumn(format="%+d"),
                "기동 횟수 변화": st.column_config.NumberColumn(format="%+d"),
            },
        )
    failed = [name for name, ok in red["checks"].items() if not ok]
    st.caption(
        f'같은 수요·예비율·ESS 조건에서 배출 상한 {red["cap_ton"]:,.0f} tCO2 를 걸고 다시 푼 '
        f'계획이다 (풀이 {red["status"]}, {red["elapsed_s"]:.1f}초). 연료비가 싼 석탄을 줄이고 '
        "LNG 로 옮기는 것이 감축 수단이라 운영비가 오른다 — 비용·탄소 trade-off "
        "(docs/formulation.md 6.2). 기본 급전 계획과 비용 절감률 KPI 는 비용 최소 해를 "
        "그대로 쓴다. 제약 재검증 "
        + ("전 항목 통과." if not failed else f'위반: {", ".join(failed)}.')
    )


@st.cache_data(ttl=CFG.api.ttl_range_s, show_spinner="비용–탄소 Pareto 계산 중…")
def fetch_pareto(base_url: str, targets: tuple[float, ...], use_ess: bool,
                 timeout: float) -> ApiResult:
    """POST /dispatch/pareto. 사용자가 요청할 때만 부른다 (여러 번 푸는 분석이다)."""
    return logic.call_api(
        "POST", f"{base_url}{API_PREFIX}/dispatch/pareto",
        payload={"reduction_targets_pct": list(targets), "use_ess": use_ess,
                 "ess_mode": "cost", "carbon_accounting": "configured",
                 "include_units": False},
        timeout=timeout,
    )


def _render_carbon_pareto(ctx: Context) -> None:
    """비용–탄소 Pareto 표본 (보너스). 접힌 채로 두고 버튼을 눌렀을 때만 호출한다."""
    with st.expander("비용–탄소 Pareto 곡선 (여러 감축 목표 비교)"):
        st.caption(
            "같은 수요·예비율·ESS 조건에서 감축 목표별로 MILP 를 다시 풀어 배출량과 운영비를 "
            "비교한다 (POST /dispatch/pareto). 여러 번 푸는 분석이라 요청할 때만 계산한다."
        )
        with st.form("carbon_pareto"):
            targets = st.multiselect("감축 목표 (%)", [1, 3, 5, 10, 20], default=[5, 10])
            use_ess = st.checkbox("ESS 사용", value=True)
            submitted = st.form_submit_button("Pareto 계산")
        if submitted:
            if not ctx.health["dispatch_api"].ok:
                st.error("dispatch_api 응답이 없어 계산할 수 없다.")
                return
            res = fetch_pareto(ctx.urls["dispatch_api"], tuple(float(t) for t in targets),
                               use_ess, ctx.settings.api.timeout_pareto_s)
            if not res.ok:
                st.session_state.pop("vpp_pareto", None)
                st.error(f"Pareto 분석을 완료하지 못했다: {res.error}")
            else:
                st.session_state["vpp_pareto"] = res.data
        data = st.session_state.get("vpp_pareto")
        if not data:
            return
        st.caption(f'마지막 실행 · {data["timestamps"][0]} ~ {data["timestamps"][-1]} · '
                   f'{data["elapsed_s"]:.1f}초 · 상태 {data["state"]}')
        if data["state"] != "complete":
            st.warning("일부 계획의 계산 또는 검증이 끝나지 않았다. 상태 열을 확인하라.")
        st.dataframe(pd.DataFrame([{
            "계획": pareto_plan_label(p["label"]), "상태": p["status"], "검증 통과": p["valid"],
            "배출량(tCO2)": p["carbon_ton"], "운영비(원)": p["operating_cost_krw"],
            "탄소 감축(%)": p["reduction_pct"], "비용 증가(%)": p["cost_increase_pct"],
            "계산 시간(초)": p["elapsed_s"],
        } for p in data["points"]]), hide_index=True, width="stretch")
        if data["maximum_reduction_pct"] is not None:
            st.caption(f'현재 조건의 최대 감축 가능률 {data["maximum_reduction_pct"]:.2f}%.')
        frontier = [p for p in data["frontier"] if p["carbon_ton"] is not None]
        if frontier:
            fig = go.Figure()
            fig.add_scatter(
                x=[p["carbon_ton"] for p in frontier],
                y=[p["operating_cost_krw"] for p in frontier],
                mode="lines+markers", name="비지배 표본",
                text=[pareto_plan_label(p["label"]) for p in frontier],
                hovertemplate="%{text}<br>%{x:,.0f} tCO2<br>%{y:,.0f} 원<extra></extra>",
                line=dict(color=C_GREEN, width=2),
                marker=dict(size=9, color=C_GREEN),
            )
            fig.update_xaxes(title_text="배출량(tCO2)")
            fig.update_yaxes(title_text="운영비(원)")
            st.plotly_chart(_compact_chart(fig, H_SMALL), width="stretch",
                            key="c_pareto", config=NO_BAR)
        st.caption("frontier 는 계산한 점 중 비지배 표본이며 전체 Pareto 집합이 아니다. "
                   "계수 기준: " + data["accounting_basis"])


def render_carbon_detail(ctx: Context) -> None:
    """비용-탄소 Trade-off·탄소 감축 방법·Pareto(요청 시) + 발전원별 배출 내역.

    배출 내역은 실측 하루, 없으면 분석 기간 목업이다.
    """
    pair = milp_carbon_pair(ctx)
    if pair is not None:
        with_ess, no_ess = pair
        t = logic.carbon_tradeoff(with_ess, no_ess)
        panel_title(f"비용-탄소 Trade-off ({with_ess['day']:%m/%d} 계획)", milp_tag(with_ess))
        st.dataframe(
            logic.carbon_plan_table(with_ess, no_ess), hide_index=True, width="stretch",
            column_config={
                "Rule-based 대비 배출": st.column_config.NumberColumn(format="%+.2f%%"),
                "Rule-based 대비 비용": st.column_config.NumberColumn(format="%+.2f%%"),
            },
        )
        st.dataframe(_comma_table(logic.milp_carbon_by_fuel(with_ess, no_ess, COLLECTOR_FUEL_KO)),
                     hide_index=True, width="stretch")
        st.caption(
            "같은 날·같은 수요로 푼 세 계획의 배출과 비용 (/dispatch/milp, cost 모드). "
            f"최적화(ESS 없음)는 Rule-based 대비 배출 {t['rule_pct']:+.2f}%, ESS 연계는 "
            f"{t['ess_pct']:+.2f}%. 연료비가 싼 석탄을 더 쓰면 비용은 줄고 배출은 늘 수 있고, "
            "ESS 는 왕복효율 손실만큼 추가 발전이 필요하다 (formulation.md 5.7). Rule-based 는 "
            "ESS 를 쓰지 않아 ESS 없는 MILP 와 같은 조건이다."
        )
        _render_carbon_reduction(ctx, with_ess)
        _render_carbon_pareto(ctx)
    if ctx.real is not None:
        _render_real_period_carbon(ctx, ctx.real)
        return
    panel_title(f"탄소 · ESS 분석 ({ctx.period_label})", mock_tag())
    st.dataframe(_comma_table(logic.carbon_by_fuel(ctx.period, ctx.settings)), hide_index=True,
                 width="stretch")
    if ctx.days > 1:
        st.dataframe(
            logic.daily_summary(ctx.period), hide_index=True, width="stretch",
            column_config={"날짜": st.column_config.DateColumn(format="MM/DD (ddd)")},
        )
    ess = ctx.adjust.ess_spec(ctx.settings.ess)
    st.caption(
        f"야간 충전분을 석탄({ctx.settings.fuel['coal'].co2_t_per_mwh:.2f})이 대고 "
        f"저녁 방전이 LNG({ctx.settings.fuel['lng'].co2_t_per_mwh:.2f})를 대체하면 "
        "피크는 줄어도 배출은 늘 수 있다 — 비용·탄소 Trade-off 의 한 예. "
        f"ESS {pw(ess.power_mw)} / {logic.fmt_energy(ess.energy_mwh, compact())}, "
        f"왕복효율 {ess.round_trip_efficiency:.0%} (가정값)."
    )


def page_analysis() -> None:
    """분석 상세 — 예측 성능, 최적화 수치, 위기 시나리오 게이지, 배출 내역."""
    ctx = _ctx()
    html('<div class="vpp-topbar"><div class="vpp-title">분석 상세</div>'
         '<div class="vpp-subtitle">예측 · 최적화 · 위기 시나리오 · 탄소 감축</div></div>')
    with st.container(border=True):
        render_forecast(ctx)
    c1, c2 = st.columns([1, 1])
    with c1, st.container(border=True, key="vpp-opt-detail"):  # key: 좁은 화면 배치 (ui.py)
        render_optimization_detail(ctx)
    with c2, st.container(border=True):
        render_carbon_detail(ctx)
    with st.container(border=True):
        render_crisis_detail(ctx)


# ── 시간대 데이터 ────────────────────────────────────────────────────────────


def render_realtime_mix(collector_url: str) -> None:
    """collector 최신 발전원별 출력."""
    mix = fetch_collector(collector_url, "trading_by_fuel", 20)
    panel_title("KPX 발전원별 시간대 거래량 (collector)",
                source_tag(True, mix.latency_s) if mix.ok else "")
    fuel_mw = logic.latest_mix(mix) if mix.ok else {}
    if not fuel_mw:
        st.caption(f"collector 응답 없음 ({mix.error or '데이터 없음'})")
        return
    mix_df = pd.DataFrame(
        {"발전원": [COLLECTOR_FUEL_KO.get(k, k) for k in fuel_mw], "MW": list(fuel_mw.values())}
    ).sort_values("MW")
    fig = px.bar(mix_df, x="MW", y="발전원", orientation="h")
    fig.update_traces(marker_color=C_BLUE, marker_line_width=0, marker_cornerradius=6)
    fig.update_yaxes(title=None)
    st.plotly_chart(style_dark(fig, height=260), width="stretch", key="c_mix")


def render_generation_heatmap(
    settings: Settings, df: pd.DataFrame, real: RealMix | None = None,
) -> None:
    """발전원 x 시간 출력 히트맵. real 이 있으면 실측 하루."""
    if real is not None:
        panel_title("발전원별 시간대 출력 히트맵", real.tag)
        names = [COLLECTOR_FUEL_KO.get(f, f) for f in real.order]
        mix = real.mix.assign(발전원=real.mix.fuel.map(lambda f: COLLECTOR_FUEL_KO.get(f, f)))
        pivot = mix.pivot(index="발전원", columns="hour", values="mw").reindex(names[::-1])
        fig = px.imshow(
            pivot, aspect="auto", color_continuous_scale=HEAT_SCALE,
            labels={"x": "시간", "y": "발전원", "color": "MW"},
        )
        fig.update_coloraxes(colorbar=dict(outlinewidth=0, tickfont=dict(color=C_TEXT, size=11)))
        st.plotly_chart(style_dark(fig, height=260), width="stretch", key="c_heatmap")
        return
    panel_title("발전원별 시간대 출력 히트맵", mock_tag())
    order = [f.name for f in settings.fleet][::-1]
    pivot = _melt_by_fuel(settings, df).pivot(index="발전원", columns="hour", values="mw")
    fig = px.imshow(
        pivot.reindex(order), aspect="auto", color_continuous_scale=HEAT_SCALE,
        labels={"x": "시간", "y": "발전원", "color": "MW"},
    )
    fig.update_coloraxes(colorbar=dict(outlinewidth=0, tickfont=dict(color=C_TEXT, size=11)))
    st.plotly_chart(style_dark(fig, height=260), width="stretch", key="c_heatmap")


def _render_real_hourly_table(settings: Settings, real: RealMix) -> None:
    """실측 하루의 시간대 상세표와 CSV 내려받기."""
    panel_title("시간대 상세표", real.tag)
    table = logic.real_hourly_table(real.mix, real.balance, real.co2, COLLECTOR_FUEL_KO,
                                    list(real.order))
    crit, warn = settings.reserve_critical_pct, settings.reserve_warning_pct

    def color_reserve(v: float) -> str:
        if v < crit:
            return "background-color:rgba(248,113,113,.25)"
        if v < warn:
            return "background-color:rgba(250,204,21,.22)"
        return ""

    styled = table.style.format(
        "{:,.0f}", na_rep="–",
        subset=[c for c in table.columns if c.endswith("(MW)") or c == "배출(tCO2)"],
    )
    if "예비율(%)" in table:
        styled = (styled.map(color_reserve, subset=["예비율(%)"])
                  .format("{:.1f}", subset=["예비율(%)"], na_rep="–"))
    st.dataframe(styled, hide_index=True, width="stretch", height=420)
    st.download_button(
        "CSV 내려받기", table.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"real_hourly_{real.day:%Y%m%d}.csv", mime="text/csv",
    )


def render_hourly_table(settings: Settings, df: pd.DataFrame, real: RealMix | None = None) -> None:
    """시간대 상세표와 CSV 내려받기. real 이 있으면 실측 하루, 없으면 목업."""
    if real is not None:
        _render_real_hourly_table(settings, real)
        return
    panel_title("시간대 상세표", mock_tag())
    table = logic.hourly_table(settings, df)
    crit, warn = settings.reserve_critical_pct, settings.reserve_warning_pct

    def color_reserve(v: float) -> str:
        if v < crit:
            return "background-color:rgba(248,113,113,.25)"
        if v < warn:
            return "background-color:rgba(250,204,21,.22)"
        return ""

    styled = (
        table.style.map(color_reserve, subset=["예비율(%)"])
        .format("{:,.0f}", subset=[c for c in table.columns if c.endswith("(MW)")
                                   or c in ("배출(tCO2)", "ESS(MW, +방전)")])
        .format("{:.1f}", subset=["SoC(%)", "예비율(%)"])
        .format("{:,.2f}", subset=["연료비(억원)"])
    )
    st.dataframe(styled, hide_index=True, width="stretch", height=420)
    st.download_button(
        "CSV 내려받기", table.to_csv(index=False).encode("utf-8-sig"),
        file_name="dispatch_hourly.csv", mime="text/csv",
    )


def page_data() -> None:
    """시간대 데이터 — 실측, 히트맵, 상세표."""
    ctx = _ctx()
    html('<div class="vpp-topbar"><div class="vpp-title">시간대 데이터</div>'
         '<div class="vpp-subtitle">KPX 실측 · 발전원별 출력 · 24시간 상세표</div></div>')
    c1, c2 = st.columns([1, 1.6])
    with c1, st.container(border=True):
        render_realtime_mix(ctx.urls["collector"])
    with c2, st.container(border=True):
        render_generation_heatmap(ctx.settings, ctx.df, ctx.real)
    with st.container(border=True):
        render_hourly_table(ctx.settings, ctx.df, ctx.real)


LOADER_HTML = Path(__file__).with_name("loader.html")


def show_loader() -> DeltaGenerator | None:
    """세션 첫 실행에만 전체 화면 로딩 그림을 띄운다. 지울 자리(placeholder)를 돌려준다.

    첫 실행은 서비스 상태 확인·실측 데이터 호출로 몇 초 걸리는데, 그동안 빈 화면이 보이지
    않게 한다. 그림은 JS 로 그리므로 iframe(components.html)에 넣고, 그 iframe 을 감싼
    컨테이너(st-key-vpp-loader)를 화면 전체에 고정한다. 페이지가 다 그려지면 main 이 지운다.
    """
    if st.session_state.get("vpp_loaded") or not LOADER_HTML.exists():
        return None
    slot = st.empty()
    with slot.container(key="vpp-loader"):
        st.markdown(
            "<style>.st-key-vpp-loader{position:fixed;inset:0;z-index:1000000;"
            f"background:{C_BG}}}.st-key-vpp-loader iframe{{position:fixed;inset:0;"
            "width:100vw;height:100vh;border:0}</style>",
            unsafe_allow_html=True,
        )
        components.html(LOADER_HTML.read_text(encoding="utf-8"), height=600)
    return slot


def main() -> None:
    """페이지 설정·테마를 한 번 적용하고 페이지를 띄운다."""
    st.set_page_config(page_title="VPP 통합 관제 대시보드", page_icon="⚡", layout="wide")
    loader = show_loader()
    try:
        _run_pages()
    finally:
        # 페이지가 예외로 끝나도 로딩 그림이 오류를 가리지 않게 지운다
        if loader is not None:
            loader.empty()
            st.session_state["vpp_loaded"] = True


def _run_pages() -> None:
    """테마 CSS·내비게이션·공용 컨텍스트를 만들고 고른 페이지를 그린다."""
    inject_custom_css()
    nav = st.navigation([
        # 통합 관제 = 3D 화면. 예전 2D 통합 관제 화면은 메뉴에서 뺐다
        st.Page(page_vpp_view, title="통합 관제", icon=":material/monitoring:", default=True),
        # 탄소·ESS 기간 분석 (과제 모듈 3). 예전 분석 상세·시간대 데이터 탭을 대신한다
        st.Page(page_analysis_view, title="분석", icon=":material/insights:",
                url_path="analysis"),
        st.Page(
            page_stochastic_test.render, title="Two-Stage 테스트",
            icon=":material/science:", url_path="stochastic-test",
        ),
    ])
    # 메뉴의 페이지는 모두 간단한 사이드바(보기 설정·서비스 상태)를 쓴다.
    # 분석 기간은 분석 페이지 안에 있다
    st.session_state["vpp_overview"] = True
    st.session_state["vpp_show_period"] = False
    # 사이드바 조정은 페이지 밖(여기)에서 그려야 페이지를 옮겨도 값이 유지된다.
    if nav.url_path != "stochastic-test":
        st.session_state["vpp_ctx"] = build_context()
    nav.run()


if __name__ == "__main__":
    main()
