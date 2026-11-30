"""한눈에 보기 페이지 — MILP 급전 계획을 3D 전력망 하나로 보여 준다.

설계: docs/superpowers/specs/2026-11-27-vpp-3d-overview-design.md
패널·슬라이더·3D·팝업·위기 버튼은 모두 한 화면(vpp_scene.html) 안에서 움직인다. 슬라이더를 움직여도
Streamlit 이 다시 그리지 않게 24시간 값을 미리 묶어 넘긴다 (vpp_view.build_view). 데이터 수집은
app.page_vpp_view 가 한다.
"""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st

import page_stochastic_test as two_stage

SCENE = Path(__file__).with_name("vpp_scene.html")
APP_HEIGHT = 978  # vpp_scene.html 의 #app 높이(958) + 여백


@st.cache_data
def scene_template() -> str:
    return two_stage.inline_vendor(SCENE.read_text(encoding="utf-8"))


def scene_html(view: dict) -> str:
    """화면 HTML 에 값을 넣는다. "</" 를 막아 값이 script 태그를 닫지 못하게 한다."""
    data = json.dumps(view, ensure_ascii=False).replace("</", "<\\/")
    return scene_template().replace("__DATA__", data)


def render(view: dict) -> None:
    # alt 인자는 Streamlit 1.67+ 에만 있다 → 쓰지 않는다
    st.iframe(scene_html(view), height=APP_HEIGHT)
