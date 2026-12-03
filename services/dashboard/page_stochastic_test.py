"""Two-Stage · VSS 페이지 — 발전원 조합 15개 중 하나를 누르면 그 조합대로 발전 단지에 불이 켜진다.

문제 (formulation.md 7·8장)
    내일 수요를 시나리오 10개(API 와 같은 생성기 — v4: 예측 + u x 90% 구간 반폭, u·확률은 과거
    예측 오차 분포)로 나누고, 전날 어떤 발전기를 켜 둘지 정한다. 출력은 당일 실제 수요를 보고
    정하며, 화면의 출력은 10개 시나리오 출력의 기대값이다. 태양광·풍력은 날씨로 예측한 값 그대로
    들어오는 공급이다 (켜고 끄지 않는다). 계획일은 계산할 때의 최신 계획일 (VSS 타일과 같다).

결과는 dispatch_api 가 계획일마다 계산해 둔 GET /api/v1/dispatch/stochastic/mix/latest 를 먼저 읽고,
없으면 (서버가 아직 계산 전이거나 응답하지 않으면) 저장소 스냅샷 vss_mix.json 을 읽는다.

조합 목록·3D 단지·지표 패널은 한 화면(scene3d.html)에 넣는다. 조합·시간대·수요를 눌러도 페이지를
다시 그리지 않고 화면 안에서 불이 서서히 켜지고 꺼지게 하려고, 15 조합의 값을 미리 묶어 넘긴다
(vss_mix.view_model). 결과는 scripts/measure_vss_mix.py 가 미리 계산한 vss_mix.json 이다.
"""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st
import vss_mix as mix

import logic

SCENE = Path(__file__).with_name("scene3d.html")
# three.js r128 (MIT). CDN 대신 이 파일들을 HTML 에 넣어 인터넷 없이도 3D 가 뜨게 한다
VENDOR = Path(__file__).with_name("vendor")
VENDOR_FILES = ("three.min.js", "OrbitControls.js")
APP_HEIGHT = 860  # scene3d.html 의 #app 높이(840) + 여백


SETTINGS = logic.load_settings()


@st.cache_data(ttl=SETTINGS.cache_ttl_s, show_spinner=False)
def fetch_live() -> dict | None:
    """서버가 미리 계산한 조합별 VSS (StochasticMixLatest). 응답이 없으면 None."""
    url = (f"{logic.service_urls()['dispatch_api']}{logic.API_PREFIX}"
           "/dispatch/stochastic/mix/latest")
    res = logic.call_api("GET", url, timeout=SETTINGS.api.timeout_short_s)
    return res.data if res.ok else None


@st.cache_data(ttl=600)
def load_snapshot() -> dict | None:
    """저장소 스냅샷 (파일이 바뀌면 10분 안에 다시 읽는다)."""
    return mix.load()


def load_data() -> tuple[dict | None, dict]:
    """(결과, 출처). 서버 결과 → 없으면 스냅샷."""
    return mix.pick_source(fetch_live(), load_snapshot())


def source_text(src: dict) -> str:
    """캡션용 출처 한 줄."""
    if src["kind"] != "live":
        return "저장소 스냅샷 (서버 결과 없음 — scripts/measure_vss_mix.py 로 만든 vss_mix.json)"
    at = src.get("computed_at")
    when = f"{at[5:10].replace('-', '/')} {at[11:16]}" if at else "-"
    state = {"running": " · 새 계획일 계산 중",
             "error": " · 마지막 계산 실패"}.get(src["state"], "")
    return f"서버 계산 ({when}){state}"


def inline_vendor(html: str) -> str:
    """HTML 의 /*__VENDOR:파일__*/ 자리에 vendor JS 를 넣는다 (한눈에 보기 탭도 같이 쓴다)."""
    for name in VENDOR_FILES:
        html = html.replace(f"/*__VENDOR:{name}__*/", (VENDOR / name).read_text(encoding="utf-8"))
    return html


@st.cache_data
def scene_template() -> str:
    return inline_vendor(SCENE.read_text(encoding="utf-8"))


def scene_html(payload: dict) -> str:
    """화면 HTML 에 값을 넣는다. "</" 를 막아 값이 script 태그를 닫지 못하게 한다."""
    data = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    return scene_template().replace("__DATA__", data)


def render_comparison(data: dict) -> None:
    """15 조합 비교표 (펼쳐 둔다)."""
    frame = mix.comparison_frame(data)
    high, low = mix.extremes(frame)
    base_key = " + ".join(mix.GROUP_ORDER)

    def vs_base(r) -> str:
        return "기준" if r["조합"] == base_key else f"기준 대비 {r['기준 대비(%p)']:+.1f}%p"

    with st.expander("발전원 조합 15개 비교표", icon=":material/table_chart:", expanded=True):
        if high is not None:
            st.markdown(
                "공급이 정상인 조합 중\n"
                f"- VSS **가장 높은** 조합: **{high['조합']}** "
                f"({high['VSS(%)']:.2f}%, {vs_base(high)})\n"
                f"- VSS **가장 낮은** 조합: **{low['조합']}** "
                f"({low['VSS(%)']:.2f}%, {vs_base(low)})"
            )
        st.dataframe(
            frame, hide_index=True,
            column_config={
                "설비(GW)": st.column_config.NumberColumn(format="%.1f"),
                "VSS(%)": st.column_config.NumberColumn(format="%.2f"),
                "기준 대비(%p)": st.column_config.NumberColumn(format="%+.2f"),
                "기대 비용(억원)": st.column_config.NumberColumn(format="%,.0f"),
                "비용 차이(억원)": st.column_config.NumberColumn(format="%+,.0f"),
            },
        )
        st.caption("공급 부족 조합은 설비가 내일 최대 순수요보다 작아 VSS 가 정전 비용에서 나온다. "
                   "발전원을 빼서 비용이 줄지는 않는다 (모델이 안 켜는 쪽을 고를 수 있으므로).")


def render() -> None:
    data, src = load_data()
    if data is None:
        st.warning("서버 결과도 측정 결과(vss_mix.json)도 없습니다. "
                   "dispatch_api 가 계산을 끝낼 때까지 "
                   "기다리거나, 레포 루트에서 "
                   "`python scripts/measure_vss_mix.py --json services/dashboard/vss_mix.json` "
                   "을 실행하세요.", icon=":material/hourglass_empty:")
        return

    # alt 인자는 Streamlit 1.67+ 에만 있다 (requirements 는 >=1.35) → 쓰지 않는다
    st.iframe(scene_html(mix.view_model(data)), height=APP_HEIGHT)
    render_comparison(data)
    st.caption(
        f"계획일 {data['plan_day']} (forecast_api Day-ahead, "
        f"데이터 {data['base_issued_at']} 까지) · "
        f"{mix.scenario_caption(data)} · 태양광·풍력은 날씨 예측값 · "
        f"전날 켜고 끄기를 정하고 출력은 시나리오 기대값 · {source_text(src)}"
    )
