# Two-Stage 탭 v4 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Two-Stage 탭의 발전원 조합 비교를 시나리오 v4 · 전날 기상 예보 · 최신 계획일로 다시 계산해 보여 준다.

**Architecture:** 미리 계산한 `services/dashboard/vss_mix.json` 을 읽는 구조는 그대로 둔다. `scripts/measure_vss_mix.py` 가 API 기본 생성기(v4)와 최신 계획일로 15 조합을 풀고, `vss_mix.py`·`scene3d.html` 이 v4 시나리오(이름·확률이 다름)를 읽는다.

**Tech Stack:** Python 3.11+, pytest, Streamlit, three.js 화면(scene3d.html)

**Spec:** `docs/superpowers/specs/2026-12-02-two-stage-tab-v4-design.md`

## Global Constraints

- 계획일: `--date` 없으면 최신 계획일 (`forecast_client.latest_base()`, VSS 타일과 같은 방식). `--date` 를 주면 그날.
- 생성기: API 기본값 (config `scenario_generator.generator`, 지금 v4). v3 고정을 푼다.
- 기준 예측 `weather_input` ≠ config `forecast.weather_input` 이면 멈춘다 (`SystemExit`).
- 슬라이더 가운데 이름 "평균" → "예측" (값은 기준 예측 그대로).
- 시나리오 이름: `U+1.27` → "+1.27배", `D+06` → "+6%".
- 결과를 보고 칸 경계·파라미터를 바꾸지 않는다. 숫자 파라미터는 코드에 새로 쓰지 않는다 (CLAUDE.md 규칙 1).

## Review Focus

- 예보를 못 받아 관측 기상으로 폴백한 기준 예측 → 스크립트가 멈춰야 한다 (Task 1 테스트).
- 옛 `vss_mix.json` (v3, `D±` id, 확률 0.1) → 화면이 그대로 읽어야 한다 (Task 2 테스트가 D·U 둘 다).
- u_s 가 0 에 아주 가까운 음수 (`U-0.03`) → "예측" 아래쪽에 놓여야 한다 (Task 2 테스트).
- 확률이 서로 다른 시나리오 → 슬라이더에 각 확률이 보여야 한다 (Task 2 테스트: view_model 의 probability).
- 생성기·기상 조건이 json 에 없는 옛 파일 → 상단 설명이 깨지지 않아야 한다 (Task 2: 없으면 "v3"/"알 수 없음").

---

### Task 1: measure_vss_mix — 최신 계획일, v4, 기상 확인

**Files:**
- Modify: `scripts/measure_vss_mix.py` (docstring, `DEFAULT_DATE` 삭제, `demand_scenarios`, `base_forecast`, `measure`, `main`)
- Test: `tests/test_measure_vss_mix.py`

**Interfaces:**
- Produces: `demand_scenarios(base: ScenarioProfile) -> list[Scenario]` (API 기본 생성기), `require_weather(base: ScenarioProfile, expected: str) -> None` (다르면 `SystemExit`), `base_forecast(plan_day: date | None) -> ScenarioProfile`, `measure(plan_day: date | None, n_combos)` 결과 json 에 `"generator"`, `"weather_input"` 키 추가 (`plan_day` 는 `base.start.date()`).

- [ ] **Step 1: 실패하는 테스트**

```python
def test_demand_scenarios_use_api_default_generator() -> None:
    # 구간(m_t) 있는 기준 예측 → v4 (id "U±")
    base = _base(); base = base.model_copy(update={"demand_margin_mw": [10.0] * 24})
    scs = mix.demand_scenarios(base)
    assert len(scs) == 10 and all(s.scenario_id.startswith("U") for s in scs)
    assert sum(s.probability for s in scs) == pytest.approx(1.0)

def test_require_weather_stops_on_fallback() -> None:
    mix.require_weather(_base().model_copy(update={"weather_input": "forecast"}), "forecast")
    with pytest.raises(SystemExit):
        mix.require_weather(_base().model_copy(update={"weather_input": "observed"}), "forecast")
```
기존 `test_demand_scenarios_are_ten_with_equal_probability` · `..._move_only_demand` 는 구간 없는 `_base()` 라 v3 폴백 — id 는 그대로 `D±` 이므로 유지.

- [ ] **Step 2:** `pytest tests/test_measure_vss_mix.py -v` → 새 두 테스트 FAIL
- [ ] **Step 3: 구현** — `demand_scenarios` 는 `ScenarioRequest(base=base)` (generator 지정 없음). `base_forecast(None)` 은 `forecast_client.latest_base()`, 날짜가 있으면 지금처럼. `measure` 에서 `require_weather(base, forecast_client.load_config().weather_input)`. `--date` 기본값 None.
- [ ] **Step 4:** `pytest tests/test_measure_vss_mix.py -v` → PASS
- [ ] **Step 5: Commit** `feat(dashboard): measure_vss_mix 를 v4·최신 계획일로`

### Task 2: vss_mix.py · scene3d.html — v4 시나리오 읽기

**Files:**
- Modify: `services/dashboard/vss_mix.py` (`EXPECTED`, `scenario_label`, `scenario_options`, `view_model`)
- Modify: `services/dashboard/scene3d.html` (상단 `meta` 문구, `scnVal` 에 확률)
- Modify: `services/dashboard/page_stochastic_test.py` (docstring)
- Test: `tests/test_dashboard.py`

**Interfaces:**
- Produces: `EXPECTED = "예측"`, `scenario_label(scenario_id: str) -> str` ("D+06"→"+6%", "U+1.27"→"+1.27배", "U-0.03"→"-0.03배"), `view_model(...)` 에 `"probability": {라벨: 확률}`, `"generator"`, `"weather_input"` 추가 (json 에 없으면 `"v3"`, `None`).

- [ ] **Step 1: 실패하는 테스트** — 기존 `"평균"` 기대값을 `"예측"` 으로 바꾸고 추가:

```python
def test_vss_mix_reads_v4_scenarios() -> None:
    mix = _vss_mix()
    data = _mix_data()
    data["scenarios"] = [{"id": "U-0.03", "probability": 0.3, "demand_mw": [49_900.0] * 24},
                         {"id": "U+1.27", "probability": 0.7, "demand_mw": [52_000.0] * 24}]
    data["generator"], data["weather_input"] = "v4", "forecast"
    assert mix.scenario_options(data) == ["-0.03배", "예측", "+1.27배"]
    vm = mix.view_model(data)
    assert vm["probability"] == {"-0.03배": 0.3, "+1.27배": 0.7}
    assert (vm["generator"], vm["weather_input"]) == ("v4", "forecast")

def test_vss_mix_old_file_defaults() -> None:
    vm = _vss_mix().view_model(_mix_data())  # generator 키 없음 (v3 파일)
    assert vm["generator"] == "v3" and vm["weather_input"] is None
    assert vm["probability"] == {"-2%": 0.5, "+2%": 0.5}
```
(`_mix_data` 의 row 시나리오 id 도 U 로 바꾼 경우 `c["scen"]` 키가 라벨로 맞는지 `view_model` 테스트에서 확인)

- [ ] **Step 2:** `pytest tests/test_dashboard.py -k vss_mix -v` → FAIL
- [ ] **Step 3: 구현** — 라벨은 id 첫 글자로 분기. `scnVal` 은 `state.scn` + (예측이 아니면) `· {확률%}`. `meta` 는 `VM.generator`·`VM.weather_input` 으로 문구 구성 (v4 → "시나리오 v4: 예측구간 x 과거 오차 분포", 기상 forecast → "전날 기상 예보").
- [ ] **Step 4:** `pytest tests/test_dashboard.py -v` → PASS, `ruff check .`
- [ ] **Step 5: Commit** `feat(dashboard): Two-Stage 탭이 v4 시나리오를 읽는다`

### Task 3: 다시 계산, 비교, 문서

**Files:**
- Modify: `services/dashboard/vss_mix.json` (재생성), `docs/formulation.md` (vss_mix 언급), `docs/superpowers/specs/...` 변경 없음

- [ ] **Step 1:** 이전 json 을 scratchpad 에 복사해 두고 `python scripts/measure_vss_mix.py --json services/dashboard/vss_mix.json` (collector·forecast_api 떠 있어야 함). 기상 확인에서 멈추면 보고하고 중단.
- [ ] **Step 2:** 15 조합 VSS 를 이전 (v3, 10/28) 과 나란히 표로 정리. 파라미터 조정 없음.
- [ ] **Step 3:** dashboard 컨테이너 재빌드, 탭이 뜨는지 (HTTP 200) 확인.
- [ ] **Step 4:** 전체 `pytest`, `ruff check .`
- [ ] **Step 5: Commit** `data(dashboard): vss_mix.json 을 v4·최신 계획일로 다시 계산`
