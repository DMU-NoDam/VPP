# VPP 3D 한눈에 보기 탭 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 대시보드에 "한눈에 보기" 탭을 추가한다. MILP 급전 계획을 3D 전력망 디오라마(인더스트리얼 오렌지)로 보여 주고, 시간 슬라이더·클릭 팝업·위기 버튼은 페이지 재실행 없이 HTML 안에서 동작한다.

**Architecture:** app.py 의 얇은 페이지 함수가 기존 fetch/parse 함수로 MILP·forecast·SMP 를 읽고, 순수 모듈 `vpp_view.py` 가 24시간 × 전부를 JSON view model 하나로 만든다. `page_vpp_view.py` 가 그 JSON 과 vendor three.js 를 템플릿 `vpp_scene.html` 에 넣어 `st.iframe` 으로 띄운다 (Two-Stage 탭과 같은 패턴).

**Tech Stack:** Python 3.12, Streamlit 1.64(로컬)/≥1.35(requirements), pandas, three.js r128 + OrbitControls (레포 `services/dashboard/vendor/`), pytest + streamlit AppTest.

**Spec:** `docs/superpowers/specs/2026-11-27-vpp-3d-overview-design.md`

## Global Constraints

- 대시보드는 다른 서비스를 HTTP 로만 읽는다. 새 API 를 만들지 않고, 위기 시나리오로 MILP 를 다시 풀지 않는다.
- 이 탭의 게이지·알람·위기는 전부 MILP 계획 기준 (spec 5.1). 헤더에 "MM/DD 계획" 을 크게 표시.
- 알람 판정은 `logic.reserve_status(settings, pct)` 만 쓴다 (Warning < 7%, Critical < 5%, `config/dashboard.yaml`). 하드코딩 금지.
- three.js 는 `vendor/` 파일을 HTML 에 인라인한다. `<script src=` 금지 (인터넷 없이 떠야 한다).
- `st.iframe(..., alt=...)` 등 Streamlit 1.67+ 인자 금지.
- dispatch_api·forecast_api 가 없으면 목업 숫자를 쓰지 않는다 (spec 6-4, 6-9).
- 색: 바탕 차콜, 켜진 자원·전력선 주황 `#ff6a1a`, 정상/Warning/Critical = 초록 `#22c55e` / 노랑 `#f5b942` / 빨강 `#ff5d5d`.
- 화면 글은 팝업과 빈 상태 메시지 정도. 기존 "통합 관제" 탭은 바꾸지 않는다.
- 코드 스타일: 기존 dashboard 모듈처럼 한국어 docstring/주석, 타입 힌트, PEP 8.

## Review Focus

1. dispatch_api 응답이 없거나 해가 없을 때 → 탭이 예외 없이 "급전 계획을 불러오지 못했습니다" 만 보여 준다 (Task 2 `test_build_view_without_plan`, Task 5 `test_vpp_view_page[False-no_plan]`).
2. forecast_api 가 없거나 예측 시각이 계획일과 안 겹칠 때 → 태양광·풍력은 "예측 없음", 위기 계산은 재생 0 으로 (Task 1, 2 테스트).
3. 응답 문자열(예: notes, fuel 이름)에 `</script>` 가 들어 있을 때 → HTML 이 깨지지 않는다 (Task 3 테스트).
4. generators.yaml 에 없는 unit_id 가 MILP units 에 섞여 올 때 → 무시하고 나머지로 그린다 (Task 2 테스트).
5. 계획 시간 수가 24 가 아닐 때(짧은 horizon) → 슬라이더 범위가 실제 시간 수를 따른다 (Task 2 `test_build_view_follows_short_horizon_and_hides_nan`).

---

## File Structure

| 파일 | 책임 |
|---|---|
| `services/dashboard/logic.py` (수정) | `parse_milp` 에 시간별 공급·예비율·merit 상세 추가, `load_unit_specs`, `parse_renewables` |
| `services/dashboard/vpp_view.py` (신규) | 순수 함수: 계획 기준 위기 예비율, view model 조립. Streamlit 의존 없음 |
| `services/dashboard/page_vpp_view.py` (신규) | 템플릿 + vendor + JSON → HTML, `st.iframe` |
| `services/dashboard/vpp_scene.html` (신규) | 화면 전체 (패널·슬라이더·3D·팝업·위기 버튼) |
| `services/dashboard/page_stochastic_test.py` (수정) | vendor 인라인을 `inline_vendor(html)` 로 꺼내 두 페이지가 같이 쓴다 |
| `services/dashboard/app.py` (수정) | `page_vpp_view()` 데이터 수집 + 내비게이션 등록 |
| `tests/test_dashboard.py` (수정) | 위 전부의 테스트 |

테스트 실행: 레포 루트에서 `D:/Nodam_VPP/venv/Scripts/python.exe -m pytest tests/test_dashboard.py -q` (현재 107 passed).

---

### Task 1: logic.py — 계획 시간별 값, 유닛 사양, 재생 예측

**Files:**
- Modify: `services/dashboard/logic.py` (`parse_milp` ~L1060, `load_unit_fuels` 옆 L156, `parse_forecast` 옆 L835)
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Produces:
  - `parse_milp(...)` 결과에 키 추가: `"supply_mw": list[float]`, `"reserve_pct": list[float]`, `"co2_t": list[float]`, `"merit": list[dict]` (rank 순, 각 `{"fuel": str, "fuel_cost_krw_per_mwh": float, "capacity_mw": float}`), `"ess_soc_pct": list[float] | None` (`ess.soc_pct`). 시간별 필드가 응답에 없으면 `nan` 으로 채운다 (기존 테스트 fixture 는 이 필드가 없다).
  - `load_unit_specs(path: Path | None = None) -> dict[str, tuple[str, float]]` — unit_id → (fuel, p_max_mw). 못 찾으면 `{}`. `load_unit_fuels` 와 같은 경로 탐색.
  - `parse_renewables(data: dict) -> pd.DataFrame` — forecast_api `/forecast` 응답 → 열 `ts`(tz 없는 Timestamp), `solar_mw`, `wind_mw`. 한쪽만 있으면 다른 쪽은 0, 둘 다 없으면 빈 표.

- [ ] **Step 1: 실패하는 테스트 작성**

```python
def test_parse_milp_reads_hourly_plan_fields() -> None:
    data = _milp_response()
    for h in data["hours"]:
        h.update(supply_mw=55_000.0, reserve_pct=10.0, co2_t=31_000.0)
    data["merit_order"] = [
        {"rank": 2, "fuel": "lng", "fuel_cost_krw_per_mwh": 150_000.0, "capacity_mw": 20_000.0},
        {"rank": 1, "fuel": "nuclear", "fuel_cost_krw_per_mwh": 6_500.0, "capacity_mw": 26_050.0},
    ]
    milp = logic.parse_milp(data)
    assert milp["reserve_pct"] == [10.0] * 24 and milp["supply_mw"][0] == 55_000.0
    assert [m["fuel"] for m in milp["merit"]] == ["nuclear", "lng"]
    assert milp["ess_soc_pct"] == [50.0] * 24


def test_parse_milp_without_hourly_plan_fields_uses_nan() -> None:
    milp = logic.parse_milp(_milp_response())
    assert all(math.isnan(v) for v in milp["reserve_pct"])


def test_load_unit_specs_reads_repo_generators() -> None:
    specs = logic.load_unit_specs()
    assert specs["nuclear_1"] == ("nuclear", 5210.0)
    assert sum(1 for f, _ in specs.values() if f in ("bituminous_coal", "anthracite")) == 7


def test_parse_renewables_reads_solar_and_wind() -> None:
    pts = lambda v: {"points": [{"datetime": f"2026-11-28T{h:02d}:00:00", "predicted": v} for h in range(3)]}
    frame = logic.parse_renewables({"forecasts": {"solar": pts(100.0), "wind": pts(20.0)}})
    assert list(frame.columns) == ["ts", "solar_mw", "wind_mw"] and frame.solar_mw.sum() == 300.0


def test_parse_renewables_without_series_is_empty() -> None:
    assert logic.parse_renewables({"forecasts": {"demand": {"points": []}}}).empty
```
(`import math` 을 테스트 파일 상단에 추가.)

- [ ] **Step 2: 실패 확인** — `... -m pytest tests/test_dashboard.py -q -k "hourly_plan or unit_specs or renewables"` → FAIL (KeyError / AttributeError)
- [ ] **Step 3: 구현** — 위 Interfaces 그대로. `merit` 는 `fuel_cost_krw_per_mwh`·`capacity_mw` 가 없는 항목(기존 fixture)은 `nan`. `parse_renewables` 의 ts 는 `tz_localize(None)` 로 계획 timestamps 와 비교 가능하게.
- [ ] **Step 4: 전체 통과 확인** — `... -m pytest tests/test_dashboard.py -q` → 112 passed
- [ ] **Step 5: 커밋** — `git add services/dashboard/logic.py tests/test_dashboard.py && git commit -m "feat(dashboard): MILP 계획 시간별 예비율·유닛 사양·재생 예측 파싱"`

---

### Task 2: vpp_view.py — 계획 기준 위기 예비율과 view model

**Files:**
- Create: `services/dashboard/vpp_view.py`
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: Task 1 의 `parse_milp` 키, `load_unit_specs`, `parse_renewables`; `logic.reserve_status`, `logic.Settings`, `logic.CrisisScenario`
- Produces:
  - `GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...]` — (code, 이름, MILP fuel 들): `("nuclear","원자력",("nuclear",))`, `("coal","석탄",("bituminous_coal","anthracite"))`, `("lng","LNG",("lng",))`, `("hydro","수력",("hydro",))`. 태양광·풍력·ESS 는 유닛이 없어 따로 다룬다.
  - `plan_crisis_reserve(net_mw: float, reserve_pct: float, solar_mw: float, wind_mw: float, sc: logic.CrisisScenario) -> float`
  - `build_view(milp: dict | None, renew: pd.DataFrame, specs: dict[str, tuple[str, float]], settings: logic.Settings, smp: float | None, now_hour: int) -> dict`

계획 기준 위기 변환 (spec 5.1, 이 함수만의 알고리즘):
```python
cap = net_mw * (1 + reserve_pct / 100)
net = net_mw + (sc.demand_mult - 1) * (net_mw + solar_mw + wind_mw) + (1 - sc.solar_mult) * solar_mw
cap += sc.capacity_delta_mw
return (cap - net) / net * 100
```

view model 계약 (`page_vpp_view` 와 HTML 이 이 키를 쓴다):
```
{"status": "ok" | "no_plan",
 "plan_day": "MM/DD", "now_hour": int, "demand_source": str,
 "saving_pct": float, "smp": float | None,
 "renewables": bool,                       # 계획 시각과 겹치는 예측이 있었나
 "crisis_names": [str, ...],
 "hours": [{"demand_mw", "supply_mw", "reserve_pct", "level",   # level = reserve_status 의 css ("ok"|"warn"|"critical")
            "ess_mw", "soc_pct", "co2_t", "solar_mw", "wind_mw",
            "crisis": [{"reserve_pct", "level"}, ...]}],          # crisis_names 와 같은 순서
 "groups": [{"code", "name", "units_total": int, "ranks": {fuel: rank},
             "on": [int per hour], "mw": [float per hour]}],     # GROUPS 순서
 "merit": [{"name", "capacity_mw", "cost_krw_per_mwh"}]}         # 맨 앞 "재생(태양광·풍력)" cost 0, capacity = 그 시각 무관 설비 = settings.fleet 의 solar+wind capacity
```
`milp is None` → `{"status": "no_plan", "now_hour": now_hour, "crisis_names": [...]}` 만. `now_hour` 는 `min(now_hour, len(hours)-1)`. merit 의 이름은 `{"bituminous_coal":"유연탄","anthracite":"무연탄","nuclear":"원자력","lng":"LNG","hydro":"수력"}`, 모르는 fuel 은 코드 그대로.

- [ ] **Step 1: 실패하는 테스트 작성**

```python
def _vpp_view():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import vpp_view
    return vpp_view


@pytest.mark.parametrize(("sc", "expected"), [
    (logic.CrisisScenario("폭염", demand_mult=1.15), (55_000 - 50_000 * 1.15 - 0.15 * 10_000) / (57_500 + 1_500) * 100),
    (logic.CrisisScenario("탈락", capacity_delta_mw=-1400), (55_000 - 1_400 - 50_000) / 50_000 * 100),
    (logic.CrisisScenario("램프", solar_mult=0.5), (55_000 - 54_000) / 54_000 * 100),
])
def test_plan_crisis_reserve(sc, expected) -> None:
    got = _vpp_view().plan_crisis_reserve(50_000.0, 10.0, 8_000.0, 2_000.0, sc)
    assert got == pytest.approx(expected)


def _plan_milp() -> dict:
    data = _milp_response()
    for h in data["hours"]:
        h.update(supply_mw=55_000.0, reserve_pct=6.0, co2_t=31_000.0)
    data["units"].append({"timestamp": "2026-09-17T00:00:00+09:00", "unit_id": "ghost_9", "on": True, "p_mw": 1.0})
    return logic.parse_milp(data)


def test_build_view_groups_units_and_levels(settings) -> None:
    specs = {"nuclear_1": ("nuclear", 30_000.0), "nuclear_2": ("nuclear", 5_000.0), "lng_1": ("lng", 25_000.0)}
    view = _vpp_view().build_view(_plan_milp(), pd.DataFrame(columns=["ts", "solar_mw", "wind_mw"]),
                                  specs, settings, smp=128.0, now_hour=30)
    assert view["status"] == "ok" and view["plan_day"] == "09/17" and len(view["hours"]) == 24
    assert view["now_hour"] == 23
    nuc = next(g for g in view["groups"] if g["code"] == "nuclear")
    assert nuc["units_total"] == 2 and nuc["on"][5] == 1 and nuc["mw"][5] == 30_000.0
    assert view["hours"][0]["level"] == "warn"            # 6% < 7%
    assert view["renewables"] is False and view["hours"][0]["solar_mw"] == 0.0
    assert len(view["hours"][0]["crisis"]) == len(settings.crisis)
    assert view["merit"][0]["cost_krw_per_mwh"] == 0.0


def test_build_view_uses_overlapping_renewables(settings) -> None:
    ts = pd.date_range("2026-09-17", periods=24, freq="h")
    renew = pd.DataFrame({"ts": ts, "solar_mw": 8_000.0, "wind_mw": 2_000.0})
    view = _vpp_view().build_view(_plan_milp(), renew, {}, settings, smp=None, now_hour=0)
    assert view["renewables"] is True and view["hours"][12]["solar_mw"] == 8_000.0


def test_build_view_follows_short_horizon_and_hides_nan(settings) -> None:
    view = _vpp_view().build_view(logic.parse_milp(_milp_response(hours=6)), pd.DataFrame(),
                                  {}, settings, smp=None, now_hour=14)
    assert len(view["hours"]) == 6 and view["now_hour"] == 5
    assert view["hours"][0]["reserve_pct"] is None   # 응답에 없던 값은 null (JSON 에 NaN 금지)
    json.dumps(view, allow_nan=False)


def test_build_view_without_plan(settings) -> None:
    view = _vpp_view().build_view(None, pd.DataFrame(), {}, settings, smp=None, now_hour=3)
    assert view["status"] == "no_plan" and "hours" not in view
```

- [ ] **Step 2: 실패 확인** — `-k "plan_crisis or build_view"` → FAIL (ModuleNotFoundError)
- [ ] **Step 3: 구현** — 위 계약 그대로. 유닛 묶기는 `milp["units"]` 를 시간 인덱스(timestamps 기준)로 바꿔 group 별 `on` 개수·`p_mw` 합. specs 에 없는 unit_id 는 버린다. `units_total` 은 specs 에서 그 group fuel 의 개수. 재생은 계획 timestamps(tz 제거)와 `renew.ts` 를 맞춰 겹치는 시각만, 하나도 안 겹치면 `renewables=False` 와 0. view 의 모든 `nan` 은 `None` 으로 바꾼다 (level 은 예비율이 None 이면 `"ok"` 가 아니라 `"none"` — HTML 은 회색으로 그린다). `import json` 을 테스트 파일 상단에 추가.
- [ ] **Step 4: 전체 통과** — `... -m pytest tests/test_dashboard.py -q` → 전부 PASS
- [ ] **Step 5: 커밋** — `git commit -m "feat(dashboard): 한눈에 보기 view model (계획 기준 위기 예비율)"`

---

### Task 3: page_vpp_view.py + vpp_scene.html 뼈대 (패널·슬라이더·빈 상태)

**Files:**
- Create: `services/dashboard/page_vpp_view.py`, `services/dashboard/vpp_scene.html`
- Modify: `services/dashboard/page_stochastic_test.py` (`scene_template` → `inline_vendor` 사용)
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: Task 2 view model
- Produces:
  - `page_stochastic_test.inline_vendor(html: str) -> str` — `/*__VENDOR:name__*/` 자리에 `VENDOR_FILES` 내용 삽입. `scene_template` 은 이걸 호출하도록 바꾼다 (동작 동일).
  - `page_vpp_view.scene_html(view: dict) -> str` — 템플릿(캐시) + vendor + `__DATA__` 치환, `"</"` → `"<\/"`.
  - `page_vpp_view.render(view: dict) -> None` — `st.iframe(scene_html(view), height=APP_HEIGHT)`; `APP_HEIGHT = 880`.
  - HTML 안 JS 전역: `const VIEW = __DATA__;`, `function setHour(h)`, `function setCrisis(i | null)` — Task 4 의 3D 가 `onHour(h)`/`onCrisis(i)` 콜백을 등록해 받는다 (`window.vppHooks = []`).

화면(①인더스트리얼 오렌지, 시안 `mood.html` ①): grid `240px 1fr 260px`, 헤더(제목 "VPP 통합관제" + 큰 "MM/DD 계획" + demand_source 가 `forecast_api` 가 아니면 작은 칩). 왼쪽: 예비율 반원 게이지(level 색, 7%/5% 눈금), 수요·공급(GW, 소수 1자리), SMP(원/kWh, 없으면 "–"), 비용 절감률. 오른쪽: 켜지는 순서 계단(SVG, 폭 ∝ capacity, 높이 ∝ 순위, 현재 시각 수요선 — 수요선 왼쪽은 주황, 오른쪽 회색), 탄소 24h 영역선 + 현재 시각 점, 위기 버튼 3개(토글, 선택 시 게이지·level 이 `crisis[i]` 로 바뀜). 아래: 0~(len-1)시 range 슬라이더. 가운데 `#stage` 는 Task 4 가 채운다. `status == "no_plan"` 이면 패널 숫자 "–" 와 가운데 한 줄 "급전 계획을 불러오지 못했습니다".

- [ ] **Step 1: 실패하는 테스트 작성**

```python
def _vpp_page():
    sys.path.insert(0, str(DASHBOARD_DIR))
    import page_vpp_view
    return page_vpp_view


def test_vpp_scene_html_cannot_close_script_tag() -> None:
    html = _vpp_page().scene_html({"status": "no_plan", "demand_source": "</script><b>"})
    assert "</script><b>" not in html and r"<\/script>" in html


def test_vpp_scene_html_needs_no_internet() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "<script src=" not in html and "THREE.OrbitControls" in html and "__DATA__" not in html


def test_vpp_scene_uses_config_alarm_colors() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "#ff6a1a" in html and "#f5b942" in html and "#ff5d5d" in html
```
기존 `test_two_stage_scene_html_*` 2개는 그대로 통과해야 한다.

- [ ] **Step 2: 실패 확인** → FAIL (ModuleNotFoundError)
- [ ] **Step 3: 구현** — 위 Interfaces. 레벨 색은 JS 에서 `{ok:'#22c55e', warn:'#f5b942', critical:'#ff5d5d'}[hour.level]` (판정은 Python 이 이미 했다).
- [ ] **Step 4: 미리보기 확인** — 샘플 view 로 HTML 을 scratchpad 에 써서 Chrome headless 스크린샷:
  `python -c "..."` 로 `scene_html(build_view(...fixture...))` 를 `preview.html` 로 저장 →
  `chrome --headless=new --window-size=1600,900 --virtual-time-budget=4000 --screenshot=... file:///.../preview.html`.
  기대: 좌우 패널·슬라이더·헤더가 보이고, `no_plan` 버전은 안내 한 줄.
- [ ] **Step 5: 전체 테스트 PASS 후 커밋** — `git commit -m "feat(dashboard): 한눈에 보기 화면 뼈대 (패널·슬라이더·위기 버튼)"`

---

### Task 4: 3D 디오라마 (vpp_scene.html 의 #stage)

**Files:**
- Modify: `services/dashboard/vpp_scene.html`
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: `VIEW.groups`, `VIEW.hours[h].solar_mw/wind_mw/ess_mw/soc_pct/demand_mw/level`, `VIEW.renewables`, `window.vppHooks` (Task 3)
- Produces: 없음 (화면 끝단)

내용 (spec 4.2, 4.3): three.js 아이소메트릭(OrthographicCamera, OrbitControls 로 회전·확대, 초기 각도는 시안처럼 45°/35°). 차콜 바닥 + 점 격자. 건물 7개(원자력·석탄·LNG·수력·태양광·풍력·ESS) + 가운데 VPP 관제센터 + 뒤쪽 도시. 각 건물 → 관제센터 → 도시 전력선; 켜진(그 시각 `on>0` 또는 재생/ESS 출력>0) 자원의 선만 주황 + 대시 흐름 애니메이션. 건물 발광 세기 = `on/units_total` (재생은 출력/설비, 0 이면 어둡게). 풍력 날개 회전. 도시 빛 색 = 현재 level (위기 선택 시 crisis level). 탈락 시나리오(`capacity_delta_mw` 있는 위기)가 켜지면 원자력 건물에 빨간 경고 링. 클릭 팝업(HTML 오버레이): 원자력·석탄·LNG·수력 "n/N기 켜짐 · x.x GW · 연료비 k위"(석탄은 "유연탄 a위 · 무연탄 b위"), 태양광·풍력 "예측 출력 x.x GW" 또는 "예측 없음", ESS "충전/방전 x MW · SoC y%", 도시 "수요 x.x GW (태양광·풍력을 뺀 수요)". `no_plan` 이면 모두 꺼진 모양.

- [ ] **Step 1: 실패하는 테스트 작성**

```python
def test_vpp_scene_has_stage_and_popups() -> None:
    html = _vpp_page().scene_html({"status": "no_plan"})
    assert "OrthographicCamera" in html and "vppHooks.push" in html
    for text in ("기 켜짐", "예측 없음", "태양광·풍력을 뺀 수요"):
        assert text in html
```
- [ ] **Step 2: 실패 확인** → FAIL
- [ ] **Step 3: 구현**
- [ ] **Step 4: 미리보기 확인** — Task 3 Step 4 와 같은 방법으로 스크린샷 3장: 새벽 4시, 낮 14시, 14시 + 탈락 위기. 기대: 시간에 따라 LNG 발광이 바뀌고, 위기 시 도시 빛·게이지가 노랑/빨강, 원자력 경고 링. 브라우저 콘솔 에러 없음 (`--enable-logging=stderr --v=0` 출력에 "Uncaught" 없음).
- [ ] **Step 5: 전체 테스트 PASS 후 커밋** — `git commit -m "feat(dashboard): 한눈에 보기 3D 전력망 디오라마"`

---

### Task 5: app.py 연결 + 실제 서비스 확인

**Files:**
- Modify: `services/dashboard/app.py` (`_run_pages` L1862 내비게이션, 새 `page_vpp_view()` 는 `page_overview` 아래)
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: `milp_result(ctx)` (기본 계획, units 포함 → 통합 관제와 캐시 공유), `fetch_forecast(ctx.urls["forecast_api"], ctx.settings.timeout_s)` + `logic.parse_renewables` (forecast_api health 가 나쁘거나 파싱 실패면 빈 표), `fetch_collector(ctx.urls["collector"], "smp", 1)` + `logic.latest_row` → `smp_won_per_kwh`, `logic.load_unit_specs()` (`@st.cache_data`), `vpp_view.build_view`, `page_vpp_view.render`
- Produces: `def page_vpp_view() -> None` (app.py)

내비게이션: "통합 관제" 바로 다음에 `st.Page(page_vpp_view, title="한눈에 보기", icon=":material/view_in_ar:", url_path="vpp-view")`. 기본 탭은 그대로 통합 관제. 사이드바는 통합 관제와 같은 간단한 사이드바(`vpp_overview` 조건이 이미 그렇게 됨 — 확인만).

app.py 는 `import page_vpp_view` 로 모듈을 가져와 `page_vpp_view.render(view)` 로 부른다 (from-import 금지 — 테스트가 render 를 바꿔 끼운다).

- [ ] **Step 1: 실패하는 테스트 작성** — `test_detail_pages_render`(AppTest.from_string) 와 `test_app_renders_with_milp`(가짜 requests) 방식을 합친다:

```python
@pytest.mark.parametrize(("milp", "status"), [(False, "no_plan"), (True, "ok")])
def test_vpp_view_page(monkeypatch, fresh_cache, milp, status) -> None:
    from streamlit.testing.v1 import AppTest

    def fake(method, url, json=None, params=None, timeout=None):
        if milp and url.endswith(":8002/health"):
            return _FakeResponse(200, {"status": "ok"})
        if milp and url.endswith("/dispatch/milp"):
            return _FakeResponse(200, _milp_response())
        raise requests.ConnectionError()

    monkeypatch.setattr(logic.requests, "request", fake)
    monkeypatch.delenv("DISPATCH_URL", raising=False)
    monkeypatch.syspath_prepend(str(DASHBOARD_DIR))
    script = """
import streamlit as st
import app
import page_vpp_view
page_vpp_view.render = lambda view: st.session_state.__setitem__("vpp_view_seen", view)
st.session_state["vpp_ctx"] = app.build_context()
app.page_vpp_view()
"""
    at = AppTest.from_string(script, default_timeout=60).run()
    assert not at.exception
    view = at.session_state["vpp_view_seen"]
    assert view["status"] == status
    if milp:
        assert view["plan_day"] == "09/17" and view["renewables"] is False
```
- [ ] **Step 2: 실패 확인** → FAIL
- [ ] **Step 3: 구현**
- [ ] **Step 4: 전체 테스트** — `... -m pytest tests/test_dashboard.py -q` → 전부 PASS, coverage 표에서 `vpp_view.py` ≥ 90%
- [ ] **Step 5: 실제 서비스 확인** — `docker compose up -d --build dashboard` 후 브라우저로 `http://localhost:8501/vpp-view`: 헤더 계획 날짜가 통합 관제 Merit Order 카드의 계획 날짜와 같고, 계단 수요선 값이 그 카드의 수요선과 같은지 눈으로 비교. dispatch_api 를 `docker compose stop dispatch_api` 로 끄고 새로고침 → 안내 한 줄, 다시 `start`.
- [ ] **Step 6: 커밋** — `git commit -m "feat(dashboard): 한눈에 보기 탭을 내비게이션에 추가"`
