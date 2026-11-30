"""분석 페이지 — 탄소·ESS 기간 분석 (과제 모듈 3: 분석 기간 → 탄소·ESS 충·방전·피크 감소).

설계: docs/superpowers/specs/2026-11-30-forecast-data-page-design.md
통합 관제(3D)와 같은 모양이 되게 한 장의 HTML(analysis.html)로 그린다. 기간 선택은 iframe 위
Streamlit 위젯이고, 데이터 수집은 app.page_analysis_view 가 한다.
"""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st

PAGE = Path(__file__).with_name("analysis.html")
APP_HEIGHT = 880  # analysis.html 의 #app 높이(약 860) + 여백


@st.cache_data
def page_template() -> str:
    return PAGE.read_text(encoding="utf-8")


def page_html(period: dict) -> str:
    """화면 HTML 에 값을 넣는다. "</" 를 막아 값이 script 태그를 닫지 못하게 한다."""
    data = json.dumps(period, ensure_ascii=False).replace("</", "<\\/")
    return page_template().replace("__DATA__", data)


def render(period: dict) -> None:
    """period = analysis_view.build_period 결과."""
    st.iframe(page_html(period), height=APP_HEIGHT)
