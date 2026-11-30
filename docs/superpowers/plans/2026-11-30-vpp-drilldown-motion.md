# 한눈에 보기 — 카드 확대(드릴다운) 모션 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 한눈에 보기 탭의 카드 6종(아래 줄 5장 + 위기 목록)을 누르면 제자리에서 가운데로 커지며 그 숫자를 이루는 실제 값을 움직이는 그래픽으로 보여 주고, 닫으면 제자리로 돌아오게 한다.

**Architecture:** Python(`vpp_view.build_view`)이 확대 화면에 필요한 값(위기별 발전기 부하, 연료별 시각 출력, 한계 발전원, 실측 예비율 12시간 추이, 배출계수, VSS 의 EEV·RP)을 view model 에 더한다. `vpp_scene.html` 에 공통 확대 틀(FLIP 전환·어두운 층·ESC·떠 있는 시간 조작·값 트윈)과 카드별 그리기 함수를 넣는다. 모두 한 iframe 안이라 Streamlit 재실행이 없다.

**Tech Stack:** Python 3.12, pandas, Streamlit 1.64 (`st.iframe`), three.js r128(vendor), 직접 그린 SVG + CSS transition / `requestAnimationFrame` 트윈, pytest.

**Spec:** `docs/superpowers/specs/2026-11-30-vpp-drilldown-motion-design.md` (앞 설계 `2026-11-27-vpp-3d-overview-design.md`)

## Global Constraints

- 새 API·새 계산식 금지. 값은 이미 쓰는 API 응답에서 꺼낸다 (실측 추이만 collector `power_demand` 를 더 긴 범위로 한 번 더 부른다).
- 차트 라이브러리 추가 금지, 인터넷 없이 동작 (`<script src=` 금지).
- 3D·위기·Merit Order·탄소·최적화는 MILP 계획 기준, 실시간 수급은 collector 실측. 위기 확대 화면만 위기 값을 쓰고, 나머지 확대 화면은 위기가 켜져 있으면 "계획 기준 · 위기 미반영" 칩.
- 알람·기준 판정은 Python 결과(`level`, `*_ok`)를 그대로 쓴다.
- 전환 약 0.45초, 안쪽 등장 전체 1초 안. `prefers-reduced-motion` 이면 전환·카운트업 끔.
- 확대 화면 숫자 = 닫힌 카드 숫자 (같은 view 값).
- 커밋은 사용자가 요청할 때만 (작업 트리에 사용자 미커밋 수정이 섞여 있음 — 이전 계획과 같은 판정).
- 코드 스타일: 기존 dashboard 모듈처럼 한국어 docstring/주석, 타입 힌트, ruff(100자) 통과.

## Review Focus

1. 계획이 없는(`no_plan`) 상태에서 카드를 누를 때 → 확대가 열리지 않거나 "급전 계획 없음" 만 보이고 오류가 없다 (Task 3 테스트 + 미리보기).
2. 실측(`realtime`)·ESS 계획(`ess_plan`)·VSS 가 없을 때 → 해당 확대 화면이 "응답 없음/계산 결과 없음" 을 보이고 다른 카드는 정상 (Task 1 테스트 + Task 4 미리보기).
3. 위기 확대 화면의 계산식 숫자로 직접 계산하면 화면 % 와 같다 (ESS·부하차단이 있는 시각 포함) (Task 1 `test_build_view_crisis_has_load_for_formula`).
4. 확대 중 슬라이더를 끝까지 움직이거나 재생할 때 → 패널이 다시 만들어지지 않고 값만 이동, 콘솔 오류 없음 (Task 4·5 미리보기).
5. 위기 확대 후 닫으면 3D 캔버스가 원래 크기·자리로 돌아오고 카메라 비율이 맞다 (Task 5 미리보기 2장: 확대 중, 닫은 뒤).

---

## File Structure

| 파일 | 책임 |
|---|---|
| `services/dashboard/logic.py` (수정) | `supply_trend(result, step_min)` — collector power_demand 행 → 시각별 예비율 추이 |
| `services/dashboard/vpp_view.py` (수정) | 확대 화면 값: 위기 `load_mw`, `fuel_mw`, `hours[].marginal`, `realtime.trend`, `co2_factor`, `optimization.eev_won/rp_won` |
| `services/dashboard/app.py` (수정) | `page_vpp_view`: power_demand 145행 추가 호출, 배출계수(캐시), 새 인자 전달 |
| `services/dashboard/vpp_scene.html` (수정) | 확대 틀 + 카드 6종 그리기 |
| `tests/test_dashboard.py` (수정) | 위 전부 |

테스트: 레포 루트에서 `D:/Nodam_VPP/venv/Scripts/python.exe -m pytest tests/test_dashboard.py -q -p no:cacheprovider --no-cov` (현재 143 passed). lint: `... -m ruff check services/dashboard/ tests/test_dashboard.py`.
미리보기: scratchpad 의 `preview.py` (실서비스 → `p14.html` 등) + Chrome headless 스크린샷. 페이드가 느리게 잡히면 `k = Math.min(1, dt * 2.6)` → `k = 1` 로 바꾼 사본으로 확인.

---

### Task 1: view model — 확대 화면 값

**Files:** Modify `services/dashboard/logic.py`, `services/dashboard/vpp_view.py`; Test `tests/test_dashboard.py`

**Interfaces — Produces:**
- `logic.supply_trend(result: ApiResult, step_min: int = 10) -> list[dict]` — `[{"time": "HH:MM", "reserve_pct": float}]` 오래된 → 최신, `step_min` 분 간격으로 솎음. 행이 없으면 `[]`. 예비율 식은 `latest_supply` 와 같다.
- `vpp_view.plan_crisis(...)` 결과에 `"load_mw"` (= `load_mw + extra`) 추가. `build_view` 의 `hours[].crisis[]` 에도 그대로.
- `hours[].load_mw` (평시 발전기 부하 = 순수요 − 부하차단 − ESS 순출력).
- `view["fuel_mw"]: dict[str, list[float]]` — MILP 연료 코드(merit 의 `fuel`) → 시각별 출력 합 (units 를 `specs` 의 연료로 묶음).
- `view["merit"]` 항목에 `"fuel"` 키 추가 (재생 칸은 `"renew"`).
- `hours[].marginal: str | None` — 그 시각 출력 > 0 인 MILP 연료 중 merit 순위가 가장 뒤(비싼) 것. 없으면 None.
- `view["co2_factor"]: dict[str, float]` — build_view 새 kw `co2: dict[str, float] | None = None` 그대로 (None → `{}`).
- `view["realtime"]["trend"]` — build_view 새 kw `trend: list[dict] | None = None` (None → `[]`). realtime 이 None 이면 그대로 None.
- `view["optimization"]` 에 `"eev_won"`, `"rp_won"` (vss 없으면 None).

- [ ] **Step 1: 실패하는 테스트**

```python
def test_supply_trend_thins_to_step() -> None:
    rows = [{"ts": f"2026-11-30 10:{m:02d}:00", "demand_mw": 60_000.0, "supply_mw": 66_000.0 + m}
            for m in range(0, 60, 5)]
    trend = logic.supply_trend(logic.ApiResult(data={"rows": rows}), step_min=10)  # collector /data 응답 모양
    assert [p["time"] for p in trend] == ["10:00", "10:10", "10:20", "10:30", "10:40", "10:50"]
    assert trend[0]["reserve_pct"] == pytest.approx(10.0)
    assert logic.supply_trend(logic.ApiResult(data={"rows": []})) == []


def test_build_view_crisis_has_load_for_formula(settings) -> None:
    # 계산식 (공급 능력′ − 발전기 부하′) ÷ 발전기 부하′ 가 화면 % 와 같아야 한다 (0시: ESS 충전 500)
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0)
    h0 = view["hours"][0]
    assert h0["load_mw"] == pytest.approx(50_500.0)
    for c in h0["crisis"]:
        assert (c["cap_mw"] - c["load_mw"]) / c["load_mw"] * 100 == pytest.approx(c["reserve_pct"])


def test_build_view_fuel_mw_and_marginal(settings) -> None:
    specs = {"nuclear_1": ("nuclear", 30_000.0), "lng_1": ("lng", 25_000.0)}
    data = _milp_response()
    data["merit_order"] = [{"rank": 1, "fuel": "nuclear"}, {"rank": 2, "fuel": "lng"}]
    for u in data["units"]:  # 7시에는 LNG 정지 → 한계 발전원 = 원자력
        if u["timestamp"].startswith("2026-09-17T07") and u["unit_id"] == "lng_1":
            u["on"], u["p_mw"] = False, 0.0
    view = _vpp_view().build_view(logic.parse_milp(data), pd.DataFrame(), specs, settings,
                                  smp=None, now_hour=0, co2={"lng": 0.4})
    assert view["fuel_mw"]["lng"][5] == 20_000.0 and view["fuel_mw"]["lng"][7] == 0.0
    assert view["hours"][5]["marginal"] == "lng" and view["hours"][7]["marginal"] == "nuclear"
    assert [m["fuel"] for m in view["merit"]] == ["renew", "nuclear", "lng"]
    assert view["co2_factor"] == {"lng": 0.4}


def test_build_view_realtime_trend_and_vss_parts(settings) -> None:
    rt = {"ts": pd.Timestamp("2026-11-30 10:00"), "demand_mw": 60_000.0, "supply_mw": 66_000.0,
          "reserve_pct": 10.0}
    trend = [{"time": "09:50", "reserve_pct": 9.5}]
    vss = {"vss_pct": 3.5, "n_scenarios": 10, "eev_won": 100.0, "rp_won": 96.5}
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0,
                                  realtime=rt, trend=trend, vss=vss)
    assert view["realtime"]["trend"] == trend
    assert view["optimization"]["eev_won"] == 100.0 and view["optimization"]["rp_won"] == 96.5
    plain = _vpp_view().build_view(_plan_milp(), pd.DataFrame(), {}, settings, smp=None, now_hour=0)
    assert plain["optimization"]["eev_won"] is None and plain["co2_factor"] == {}
    json.dumps(view, allow_nan=False)
```
- [ ] **Step 2: 실패 확인** — `-k "supply_trend or load_for_formula or fuel_mw_and_marginal or trend_and_vss"` → FAIL (AttributeError / KeyError)
- [ ] **Step 3: 구현** — 위 Interfaces 그대로. `supply_trend` 는 `rows_frame(result, ("demand_mw","supply_mw"))` 로 `latest_supply` 와 같은 정리 후 `ts.dt.minute % step_min == 0` 인 행만. `fuel_mw` 는 `_groups` 와 같은 시각 인덱스 계산을 쓰되 `specs` 연료 그대로 묶는다(새 헬퍼 `_fuel_mw(milp, specs)`). `marginal` 은 `milp["fuel_order"]` 를 뒤에서부터 보며 `fuel_mw[f][h] > 0` 인 첫 연료.
- [ ] **Step 4: 전체 통과** — 전체 테스트 → 147 passed, ruff 통과

---

### Task 2: app.py 연결

**Files:** Modify `services/dashboard/app.py` (`page_vpp_view`); Test `tests/test_dashboard.py` (`test_vpp_view_page`)

**Interfaces — Consumes:** Task 1 `logic.supply_trend`, `build_view(..., trend=, co2=)`. `logic.load_fuel_co2()` 는 `@st.cache_data` 함수 `fuel_co2()` 로 감싼다 (`unit_specs()` 옆).

- [ ] **Step 1: 실패하는 테스트** — `test_vpp_view_page` 의 `milp=True` 분기에 추가:
```python
        assert "co2_factor" in view and view["co2_factor"]  # generators.yaml 배출계수
        assert "fuel_mw" in view
```
그리고 공통으로 `assert view["realtime"] is None` 은 유지 (collector 가 없으므로 trend 도 없음).
- [ ] **Step 2: 실패 확인** → FAIL (KeyError: co2_factor)
- [ ] **Step 3: 구현** — `trend = logic.supply_trend(fetch_collector(ctx.urls["collector"], "power_demand", 145))` (fetch_collector 는 캐시됨), `co2=fuel_co2()`, `trend=trend` 전달. realtime 이 None 이어도 호출은 괜찮다(빈 결과 → `[]`).
- [ ] **Step 4: 전체 통과** — 147 passed, ruff 통과

---

### Task 3: 확대 틀 (FLIP 전환 · 어두운 층 · 닫기 · 떠 있는 시간 조작 · 트윈)

**Files:** Modify `services/dashboard/vpp_scene.html`; Test `tests/test_dashboard.py`

**Interfaces — Produces (HTML 안 JS):**
- `#focus` (확대 패널, 가운데 열 2~3행 자리, 처음엔 숨김), `#dim` (어두운 층, 왼·오른쪽 열 위), 머리글 `#focusHead`(제목 · 시각 · 위기 미반영 칩 · ✕), 몸통 `#focusBody`.
- `openFocus(kind: "realtime"|"merit"|"ess"|"carbon"|"opt"|"crisis", fromEl: Element)` — FLIP: `fromEl` 의 `getBoundingClientRect()` 에서 패널 자리로 transform 전환(0.45s). 이미 열려 있으면 내용만 바꾼다. `no_plan` 이면 realtime 만 연다.
- `closeFocus()` — 거꾸로 `fromEl` 자리로 줄어든 뒤 숨김. ✕, ESC, `#dim` 클릭.
- `FOCUS = { realtime: fn, merit: fn, ess: fn, carbon: fn, opt: fn, crisis: fn }` — 각 `fn(body, state, first)` 가 패널 안을 그린다. `first` 면 등장 애니메이션(차례로), 아니면 값만 이동.
- `tween(el, to, fmt, ms = 600)` — 숫자 카운트업/이동 (`el.dataset.v` 에 현재값). reduced-motion 이면 바로 값.
- `update()` 끝에 열린 확대 화면이 있으면 `FOCUS[kind](body, state, false)` 호출.
- 확대 중 `#controls`(시간 슬라이더·재생)는 패널 아래 가장자리 위에 뜬다 (z-index, 위치 이동).
- 아래 줄 카드 5장(`#bottom .panel`)과 위기 목록 항목(평시 제외)에 클릭 → `openFocus`. 위기 항목은 지금처럼 위기 적용 후 연다.

- [ ] **Step 1: 실패하는 테스트**
```python
def test_vpp_scene_has_focus_frame() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ('id="focus"', 'id="dim"', "function openFocus(", "function closeFocus(",
                 "function tween(", "prefers-reduced-motion", '"Escape"', "const FOCUS = {"):
        assert text in html, text
```
- [ ] **Step 2: 실패 확인** → FAIL
- [ ] **Step 3: 구현** — 위 Interfaces. 카드별 `FOCUS[kind]` 는 이 Task 에선 제목 + "준비 중" 한 줄만 (Task 4·5 가 채운다).
- [ ] **Step 4: 미리보기** — `p14` 사본에 `setTimeout(() => document.querySelectorAll("#bottom .panel")[1].click(), 400)` 를 넣어 스크린샷: 패널이 가운데 열 2~3행을 덮고 양옆이 어둡다, 시간 조작이 패널 아래에 떠 있다, 콘솔 오류 없음. 닫힌 상태 스크린샷이 이전과 같다.
- [ ] **Step 5: 전체 통과** — 148 passed, ruff 통과

---

### Task 4: 확대 내용 ① 실시간 수급 · ESS · 최적화

**Files:** Modify `services/dashboard/vpp_scene.html`; Test `tests/test_dashboard.py`

**Interfaces — Consumes:** Task 1 view (`realtime.trend`, `ess_plan`, `optimization.eev_won/rp_won`), Task 3 `FOCUS`, `tween`.

내용 (spec 6장, 7장 8·9·10):
- `realtime`: 큰 배터리(SVG) — 크기 = 공급 능력, 차오른 수위 = 수요(아래에서 차오르는 애니메이션), 빈 칸 = 예비력(빗금), 7%·5% 경보선. 예비율 카운트업, 기준 시각 "실측 MM/DD HH:MM". 아래 12시간 예비율 추이 선(왼쪽부터 그려짐) + 7%·5% 선. 실측이 없으면 "collector 응답 없음".
- `ess`: 큰 배터리 SoC(시각 슬라이더에 따라 수위 이동), 24시간 충·방전 막대(차례로 자람) + 지금 시각 표시, "최대 부하 65.4 → 62.1 GW · 피크 감소 x.x% ✓/✗", 머리에 "피크 감소 운전 계획 기준". `ess_plan` 없으면 "계획 없음".
- `opt`: 가운데 큰 식 세 줄이 차례로 — `절감률 = (규칙 − MILP) ÷ 규칙` → `= (637억 − 633억) ÷ 637억` → `= 0.6%  ✗ 기준 10% 이상`. 아래 응답 시간 ✓/✗, 제약 n/n(충족 칩 목록, 펼친 상태), VSS = (EEV − RP) ÷ EEV 에 실제 값 (없으면 "계산 결과 없음").

- [ ] **Step 1: 실패하는 테스트**
```python
def test_vpp_scene_focus_realtime_ess_opt() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ("FOCUS.realtime", "FOCUS.ess", "FOCUS.opt", "절감률 = (규칙 − MILP) ÷ 규칙",
                 "VSS = (EEV − RP) ÷ EEV", "피크 감소 운전 계획 기준"):
        assert text in html, text
```
(`FOCUS.realtime = ` 처럼 Task 3 의 자리 함수를 덮어쓰는 형태로 정의.)
- [ ] **Step 2: 실패 확인** → FAIL
- [ ] **Step 3: 구현**
- [ ] **Step 4: 미리보기** — 세 카드를 각각 연 스크린샷 3장(k=1 사본). 숫자가 닫힌 카드와 같다. 확대 중 슬라이더 이동(스크립트로 `#hour` 값 바꾸고 input 이벤트) 후 스크린샷 — ESS SoC 수위가 바뀌고 오류 없음.
- [ ] **Step 5: 전체 통과** — 149 passed, ruff 통과

---

### Task 5: 확대 내용 ② Merit Order · 탄소 · 위기(3D 함께)

**Files:** Modify `services/dashboard/vpp_scene.html`; Test `tests/test_dashboard.py`

**Interfaces — Consumes:** Task 1 (`fuel_mw`, `merit[].fuel`, `hours[].marginal`, `co2_factor`, `hours[].load_mw`, `crisis[].load_mw`), Task 3 틀. 3D 빌더 안에 `window.vppScene = { canvas, resize() }` 를 노출해 위기 확대 때 캔버스를 패널로 옮기고 크기를 갱신한다(카메라 aspect 포함). 닫으면 원래 `#stage` 맨 앞으로 되돌리고 `resize()`.

내용:
- `merit`: 연료비 순 막대가 왼쪽부터 차례로 자람(폭 = 설비용량, 안쪽 채움 = 그 시각 출력, 재생 칸은 그 시각 예측 출력), 높이 = 연료비, 수요선(순수요 + 태양광 + 풍력)이 오른쪽에서 밀려와 멈춤, 한계 발전원(`hours[h].marginal`) 막대가 맥박처럼 빛나며 "지금 가격을 정하는 발전원". 아래 표: 연료 · 단가(원/MWh) · 출력(GW) · 연료비/시(출력 × 단가, 억원). 위기 켜져 있으면 머리 칩.
- `carbon`: 발전원별 출력 × 배출계수 = 배출량 막대가 쌓이며 합이 그 시각 `co2_t` 로 카운트업(합이 `co2_t` 와 다르면 차이는 "기타" 로 표시하지 않고 그대로 두되 합계는 `co2_t` 를 쓴다), 하루 추이 선, 탄소 집약도 = co2_t ÷ (순수요 MWh). 굴뚝 연기 아이콘(SVG, 위로 흐르는 원 몇 개).
- `crisis`: 3D 캔버스가 패널 왼쪽 2/3 로 커짐. 오른쪽 1/3: 그 위기 예비율 카운트업 + 단계식
  `예비율 = (공급 능력′ − 발전기 부하′) ÷ 발전기 부하′` → 실제 값 대입 → 결과·단계. 위기가 바꾼 항목 강조(폭염: 수요 +15%, 탈락: 공급 −1,400MW·대상 발전소, 램프다운: 태양광 ×0.5). "발전기 부하 = 수요 − ESS 방전(+충전)" 한 줄. 아래 24시간 평시·위기 예비율 곡선 + 5% 선 + 지금 시각.

- [ ] **Step 1: 실패하는 테스트**
```python
def test_vpp_scene_focus_merit_carbon_crisis() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    for text in ("FOCUS.merit", "FOCUS.carbon", "FOCUS.crisis", "지금 가격을 정하는 발전원",
                 "예비율 = (공급 능력′ − 발전기 부하′) ÷ 발전기 부하′", "window.vppScene", "계획 기준 · 위기 미반영"):
        assert text in html, text
```
- [ ] **Step 2: 실패 확인** → FAIL
- [ ] **Step 3: 구현**
- [ ] **Step 4: 미리보기** — Merit·탄소·위기(폭염·탈락) 확대 스크린샷, 위기 확대 후 ESC 로 닫은 스크린샷(3D 가 원래 자리·비율). 위기 패널 식의 숫자로 손계산 = 화면 %.
- [ ] **Step 5: 전체 통과** — 150 passed, ruff 통과

---

### Task 6: 실제 서비스 확인

- [ ] **Step 1:** `docker compose up -d --build dashboard`, `/_stcore/health` 200.
- [ ] **Step 2:** 컨테이너 안 AppTest(이전과 같은 스크립트)로 view 에 `fuel_mw`, `co2_factor`, `realtime.trend`(collector 가 살아 있으므로 비어 있지 않음) 확인, 예외 없음.
