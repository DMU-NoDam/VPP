# API 명세 (API Spec)

## collector data_api (`:8000`)

수집한 원본을 그대로 내보낸다. 시각은 `"2026-09-22 15:55:00"` (`fuel_cost` 만 `"2026-09"`),
값이 없는 칸은 `"None"` (아래 결측치 참고), 응답은 시간 오름차순.

| 라우트 | 설명 |
|---|---|
| `GET /health` | 상태 + 데이터셋별 행 수 |
| `GET /datasets` | 데이터셋 정의 (컬럼·키·간격·행 수) |
| `GET /data/{name}?start=&end=&limit=` | 행 목록. `start`/`end` 는 시간 컬럼 기준 이상/이하, `limit` 은 뒤에서 N건. 없는 이름이면 404 |

`{name}`: `power_demand` `generation_by_fuel` `smp` `weather` `dam_status` `fuel_cost`
(컬럼은 `/datasets` 참고)

```json
{ "dataset": "power_demand", "count": 1,
  "rows": [{ "ts": "2026-10-26 10:10:00", "demand_mw": 60622.3, "supply_mw": 92726.6 }] }
```

### 결측치 

- 0
값이 0
- "None" 
존재 하지 않는 값, 의미상 존재할 수 없는 값 (ex 풍력발전 발전 비용)
- "null"
조회 결과가 없는 값

## POST /api/v1/forecast (forecast_api `:8001`)

수요·태양광·풍력 시계열 예측. 향후 24~168시간의 예측값과 90% 예측구간(conformal)을 반환한다.
학습 데이터는 collector CSV(`power_demand`, `trading_by_fuel`, `weather`)를 쓴다.

요청:

| 필드 | 타입 | 필수 | 설명 |
|---|---|---|---|
| `start_date` | string (YYYY-MM-DD) | O | 과거 데이터 시작일 |
| `end_date` | string (YYYY-MM-DD) | O | 과거 데이터 종료일. 예측은 이 시점(데이터가 끝나는 시점) 다음 시간부터 |
| `target` | `"demand"` \| `"solar"` \| `"wind"` \| `"all"` | O | `all`이면 세 개를 한 번에 반환 |
| `horizon_hours` | integer (24~168) | O | 예측 시간 범위 |
| `model` | `"auto"` \| `"lightgbm"` \| `"lstm"` | X (기본 `auto`) | `auto`는 대상별로 기준을 통과한 모델 중 더 정확한 모델 (현재 세 대상 모두 LSTM). LSTM을 쓸 수 없으면 LightGBM으로 대체 |
| `pi_method` | `"conformal"` \| `"quantile"` | X (기본 `conformal`) | 현재 conformal만 구현. `quantile`은 501 (`MODEL_NOT_IMPLEMENTED`) |
| `model_asof` | string `YYYY-MM` | X | 그 달의 수요 **백테스트** LSTM 으로 예측 (`models/backtest_lstm.py`, 그 달 1일 전날 11시까지만 학습). `target: "demand"` 만 (아니면 422), 없는 달이면 500 (`MODEL_LOAD_ERROR`, 서빙 모델로 대체하지 않는다). 응답 `model_used` 는 `"lstm@YYYY-MM"`. v4 확률표 계산용 |
| `weather_override` | `[{datetime, temperature_c?, irradiance?, irradiance_{지점}?, wind_speed_{지점}?, wind_speed?}]` | X | 예측 구간 기상 **예보**. target 마다 그 target 의 기상 컬럼이 **모두** 있을 때만 관측값 대신 쓴다 — 수요: `temperature_c` (13개 지점 평균 ℃)·`irradiance` (태양광 7개 지점 평균 MJ/m²), 태양광: `irradiance_{108,165,156,146,129,136,143}`·`irradiance`, 풍력: `wind_speed_{100,216,277,185,188,252}`·`wind_speed` (m/s). 비우면 관측값을 예보 대용으로 쓴다 |
| `start_at_end_date` | boolean | X (기본 `false`) | `true` 면 데이터가 `end_date` 전에 끝나도 `end_date` + 1h 부터 예측한다. 과거 값을 쓰지 않는 `model: "lightgbm"` 의 `solar`·`wind` 만 (아니면 422). 실측이 약 4주 늦는 태양광·풍력을 실시간 Day-ahead 로 예측할 때 쓴다 |

```json
{ "start_date": "2025-07-01", "end_date": "2026-11-08", "target": "all", "horizon_hours": 24 }
```

응답 (200, `points`는 앞부분만):

```json
{
  "result_code": "00", "result_msg": "OK",
  "generated_at": "2026-11-09T10:00:00", "horizon_hours": 24,
  "forecasts": {
    "demand": {
      "model_used": "lstm", "pi_method": "conformal", "weather_input": "observed",
      "metrics": { "mape": 3.42, "nmae": 3.28, "nmae_mean": 3.28, "coverage": 88.78, "interval_width_mean": 6492.49, "n_origins": 13.0, "primary_value": 3.42 },
      "points": [
        { "datetime": "2026-11-08T01:00:00", "predicted": 55723.7,
          "lower_bound": 54570.5, "upper_bound": 56876.9 },
        { "datetime": "2026-11-08T13:00:00", "predicted": 49646.8,
          "lower_bound": 43178.1, "upper_bound": 56115.5 }
      ]
    },
    "solar": { "...": "demand와 동일 구조, primary_value = nMAE" },
    "wind":  { "...": "demand와 동일 구조, primary_value = nMAE" }
  }
}
```

- `metrics`는 학습·PI 계산에 쓰지 않은 시험 구간(데이터 마지막 2주)에서 API와 같은 방식으로 예측한 성적이다
  (`horizon_hours` ≤ 24면 24h 성적, 그보다 길면 168h 성적). `primary_value`는 스펙 판정 지표(수요=MAPE, 태양광/풍력=nMAE),
  `coverage`는 90% 예측구간 커버리지(%), `interval_width_mean`은 평균 구간 폭(MW), `n_origins`는 평가에 쓴 예측 시작 시점 수,
  `nmae_mean`은 참고용(실제값 평균 기준) nMAE.
- **nMAE 정의**: `nMAE = 평균 절대오차 ÷ 설비용량 × 100`. 과제 문서에 정의가 없어 재생에너지 예측에서 일반적인
  설비용량 기준을 쓴다 (대시보드 `dashboard/logic.py`와 동일). 설비용량은 `trading_by_fuel.capacity_mw`.
- 서빙 모델 (`model: "auto"`): LightGBM과 LSTM을 같은 시험 구간·같은 입력 정보로 비교해서
  대상별로 기준(MAPE/nMAE·Coverage)을 통과한 모델 중 더 정확한 쪽을 쓴다 → 수요 LSTM, 태양광 LSTM, 풍력 LSTM
  (`services/forecast_api/models/saved/model_comparison.md`). `model_used`에 실제로 쓴 모델이 나온다.
- 예측 방식:
  - `demand`(LSTM): 최근 24시간 시퀀스(1시간 전 수요 + 기온·냉난방도일·일사량·달력)로 1시간씩 이어서 예측.
    LightGBM일 때는 recursive. 피처 = 과거 수요(1h/24h/168h 전, 24h 평균)
    + 태양광 7개 지점 평균 일사량(맑은 낮에 자가용 태양광만큼 계통 수요가 줄어드는 효과) + 전국 평균 기온·냉방도일(CDD, 24℃)·
    난방도일(HDD, 18℃) + 시각·요일·공휴일(대체공휴일 포함).
  - `solar`(LSTM): 최근 24시간 시퀀스(1시간 전 발전량 + 7개 지점 일사량·이동평균 + 달력)로 이어서 예측.
    LightGBM일 때는 direct (일사량 + 달력으로 이용률(발전량/설비용량)을 예측하고 최신 설비용량을 곱한다).
  - `wind`(LSTM): 최근 24시간 시퀀스(1시간 전 발전량 + 6개 지점 풍속·이동평균 + 달력)로 이어서 예측.
    LightGBM일 때는 direct (풍속 + 달력으로 각 시각의 발전량을 바로 예측).
- 예측구간(90%, conformal): 시험 구간 직전 4주(calibration) 오차로 margin을 정한다 (`saved/{target}_pi.json`).
  LSTM과 LightGBM recursive(수요)는 "몇 시간 뒤 × 몇 시" 가변 폭: 폭 = q × (몇 시간 뒤 크기) × (몇 시 배율).
  먼 미래일수록 넓고, 오차가 큰 낮(10~15시, 맑은/흐린 날 차이)은 넓게, 새벽은 좁게 잡는다
  (수요 배율 예: 3시 약 0.5, 12시 약 2.0). `pi_type: "horizon_hour"`, 파라미터 `horizon_scale`·`hour_scale`·`q`.
  LightGBM direct(태양광·풍력)는 "몇 시"별 margin(태양광은 밤에 거의 0). LSTM은 `saved/{target}_lstm_eval.json`.
- 단위: `demand`·`solar`·`wind` 모두 MW (발전량은 `trading_by_fuel.trade_mwh` 1시간 거래량 = 평균 MW).
- 태양광/풍력 예측은 `trading_by_fuel`의 마지막 시각 다음 시간부터 시작한다 (수요보다 데이터가 짧을 수 있음). `start_at_end_date: true` (LightGBM) 면 `end_date` 다음 시간부터.
- 미래 기상(기온·일사량·풍속): 요청에 `weather_override` 가 있으면 수요의 그 시각·값은 그 예보를 쓴다. dispatch_api 의
  Day-ahead 경로는 Open-Meteo 전날(48시간 전) 예보로 채운다 (formulation.md 7.2). 없으면 (태양광·풍력은 항상) 해당 시각의
  관측값을 예보 대용으로 쓰고 (완벽한 예보 가정이라 오차가 작게 잡힌다), 관측값도 없으면 과거 시간대별 평균을 쓴다.
  응답의 `weather_input` 이 실제로 쓴 기상이다 (`forecast` / `observed`).

에러:

| HTTP | result_code | result_msg | 상황 |
|---|---|---|---|
| 500 | `21` | `MODEL_LOAD_ERROR` | 모델 파일이 없거나 읽을 수 없음 (`models/train_lgbm.py` / `train_lstm.py` 미실행) |
| 501 | `21` | `MODEL_NOT_IMPLEMENTED` | `model: "lstm"`을 직접 지정했는데 torch가 설치되지 않음 |
| 422 | - | - | 요청 검증 실패 (FastAPI 기본 형식) |

```json
{ "detail": { "result_code": "21", "result_msg": "MODEL_LOAD_ERROR",
              "detail": ".../models/saved/demand_lgbm.txt 없음 — models/train_lgbm.py 먼저 실행 필요" } }
```

## POST /api/v1/dispatch/milp (dispatch_api `:8002`)

UC 포함 경제급전 MILP. 스키마는 `shared/schemas.py` 의 `MilpRequest` / `MilpResponse`,
정식화는 [formulation.md](formulation.md) 4장. 모든 필드에 기본값이 있어 `{}` 만
보내도 된다.

### 요청

```json
{
  "horizon_h": 24,
  "net_demand_mw": null,
  "start": null,
  "reserve_ratio": null,
  "storage_rate_pct": null,
  "p_init_mw": null,
  "unit_ids": null,
  "allow_load_shedding": false,
  "shed_penalty_won_per_mwh": null,
  "use_ess": true,
  "ess_mode": null,
  "ess_peak_target_pct": null,
  "include_baseline": true,
  "include_units": true,
  "solver": { "time_limit_s": 10, "mip_gap": 0.005 }
}
```

| 필드 | 뜻 |
|---|---|
| `horizon_h` | 1~168, 기본 24 |
| `net_demand_mw` | 순수요 배열(MW, 길이 = `horizon_h`). 수요 - (태양광+풍력+신재생). 비우면 `demand_source` 를 따른다 |
| `demand_source` | `net_demand_mw` 가 비었을 때 수요 출처. `forecast`(기본): forecast_api Day-ahead 예측의 순수요 (수요 - 태양광 - 풍력 - 기저 신재생 최근 실측 평균), `horizon_h` = 24 만 지원. 예측을 못 받으면 `data` 로 대신하고 `notes` 에 사유를 남긴다. `data`: 수집 데이터의 **최신 연속 구간** |
| `start` | `net_demand_mw` 의 첫 시각. 비우면 현재 시(時), tz-aware |
| `reserve_ratio` | 예비율 요건. 비우면 `config/settings.yaml` (0.10) |
| `storage_rate_pct` | 저수율(%). 비우면 `dam_status` 최신 관측 평균 |
| `p_init_mw` | `{"coal_1": 3000.0}` 형태의 직전 출력. 없으면 t=0 램프 제약을 생략하고 `notes` 에 남긴다 |
| `unit_ids` | 쓸 유닛 일부만 지정 (발전소 탈락 시나리오). 없는 id 면 500 |
| `allow_load_shedding` | `[모델링 선택]` 기본 false. true 면 부족량이 `shed_mw` 로 나온다 |
| `use_ess` | 기본 true. false 면 ESS 없이 푼다 (피크 전/후 비교의 "전") |
| `ess_mode` | `cost`(기본) / `peak_shaving` / `combined`. 비우면 `config/ess.yaml`. 피크 5% KPI 는 `peak_shaving` 으로 본다 |
| `ess_peak_target_pct` | `peak_shaving` 목표 감소율(%). 비우면 ess.yaml (5.0) |
| `include_carbon_reduction` | 탄소 감축 계획을 같은 응답에 포함 (기본 true). solve 1회가 늘어난다 |
| `carbon_reduction_target_pct` | 감축 목표(%, 0 초과 100 미만). 비우면 `config/carbon.yaml` 의 `reduction.default_target_pct`(5) |
| `carbon_cap_ton` | 배출 상한(tCO2)을 직접 지정. 주면 감축 분석은 생략한다 |
| `carbon_accounting` | `configured`(기본, generators.yaml 계수) / `lifecycle`(config/carbon.yaml). `carbon` 과 `carbon_reduction` 에 같이 적용된다 |
| `include_baseline` | Rule-based 비교와 절감률 포함 (기본 true) |
| `include_units` | 유닛 x 시간 급전값 포함 (29기 x 24h = 696행) |
| `solver` | 요청별 time limit / MIP gap |

`/api/v1/scenarios` 의 시나리오 하나를 `demand - solar - wind` 로 합쳐 `net_demand_mw` 로
넣으면 시나리오별 재실행이 된다.

### 응답 (배열은 앞부분만, 숫자는 실제 실행값)

```json
{
  "status": "optimal",
  "method": "milp",
  "horizon_h": 24,
  "timestamps": ["2026-04-10T00:00:00+09:00", "2026-04-10T01:00:00+09:00"],
  "model_size": {
    "n_variables": 2808, "n_binaries": 696, "n_constraints": 4564,
    "build_time_s": 0.026, "solve_time_s": 0.243, "total_time_s": 0.269
  },
  "cost": {
    "fuel_won": 74279713808.4, "startup_won": 340000000.0,
    "recourse_won": 0.0, "shed_won": 0.0, "total_won": 74619713808.4
  },
  "hours": [
    { "timestamp": "2026-04-10T00:00:00+09:00", "demand_mw": 56425.6,
      "supply_mw": 56425.6, "reserve_pct": 21.4, "shed_mw": 0.0,
      "ess_mw": 0.0, "co2_t": 26823.7 }
  ],
  "units": [
    { "timestamp": "2026-04-10T00:00:00+09:00", "unit_id": "nuclear_1",
      "on": true, "p_mw": 6512.5 }
  ],
  "merit_order": [
    { "rank": 1, "fuel": "hydro", "fuel_cost_krw_per_mwh": 0.0,
      "capacity_mw": 1609.8, "energy_mwh": 38635.2, "unit_hours_on": 48.0,
      "n_units": 2.0, "co2_ton": 2955.6 }
  ],
  "carbon": {
    "total_ton": 714512.2, "hourly_ton": [26823.7, 24817.0],
    "by_fuel_ton": { "nuclear": 3594.9, "bituminous_coal": 702087.9 },
    "intensity_ton_per_mwh": 0.498,
    "accounting_basis": "configured_generator_factors", "factor_unit": "tCO2/MWh",
    "cap_ton": null, "cap_slack_ton": null, "cap_binding": null, "valid": true
  },
  "carbon_reduction": {
    "target_pct": 5.0, "cap_ton": 659674.3, "status": "optimal",
    "valid": true, "optimal": true, "achieved": true,
    "accounting_basis": "configured_generator_factors", "factor_unit": "tCO2/MWh",
    "reference_ton": 694394.0, "plan_ton": 659674.3, "reduction_pct": 5.0,
    "max_reduction_pct": null,
    "reference_cost_won": 66329619482.1, "plan_cost_won": 70383603343.3,
    "cost_increase_pct": 6.11, "cost_reduction_pct": 0.77,
    "abatement_cost_krw_per_ton": 116763.2,
    "hourly_ton": [30847.1, 28863.9],
    "by_fuel_ton": { "bituminous_coal": 617321.3, "lng": 37351.4 },
    "by_fuel_delta_mwh": { "bituminous_coal": -71605.6, "lng": 68035.3 },
    "by_fuel_delta_ton": { "bituminous_coal": -70961.2, "lng": 37351.4 },
    "unit_changes": [
      { "unit_id": "coal_5", "fuel": "bituminous_coal", "energy_mwh": 58089.5,
        "energy_delta_mwh": -58390.1, "on_hours": 10, "on_hours_delta": -7,
        "startups": 1, "startups_delta": -1 }
    ],
    "ess": { "mode": "cost", "peak_reduction_pct": 0.0, "target_met": false },
    "checks": [{ "name": "탄소 상한", "ok": true, "detail": "659674.265251 <= 659674.265251 t" }],
    "elapsed_s": 2.61,
    "notes": ["기준은 같은 입력·예비율·ESS 조건의 비용 최소 MILP 계획이다 (Rule-based 아님)"]
  },
  "ess": {
    "mode": "peak_shaving",
    "power_charge_mw": 4700.0, "power_discharge_mw": 4700.0,
    "capacity_mwh": 32900.0, "round_trip_efficiency": 0.75,
    "soc_min_mwh": 3290.0, "soc_max_mwh": 31255.0, "soc_init_mwh": 16450.0,
    "charge_mw": [2271.1, 0.0], "discharge_mw": [0.0, 4424.0],
    "soc_mwh": [31255.0, 26146.6], "soc_pct": [95.0, 79.5],
    "energy_charged_mwh": 24698.7, "energy_discharged_mwh": 18524.0,
    "loss_mwh": 6174.7, "cycles": 0.66,
    "peak_before_mw": 84000.0, "peak_after_mw": 79300.0,
    "peak_reduction_pct": 5.6, "peak_target_pct": 5.0, "target_met": true
  },
  "constraints": [
    { "name": "수급 균형", "ok": true, "detail": "위반 없음" },
    { "name": "예비율", "ok": true, "detail": "위반 없음" },
    { "name": "ESS SOC 전이식", "ok": true, "detail": "위반 없음" }
  ],
  "baseline": {
    "method": "rule_based",
    "rules": ["R1 우선순위: 연료비 오름차순 (동률이면 큰 유닛 먼저)"],
    "total_cost_won": 75116797926.6, "fuel_won": 74756797926.6,
    "startup_won": 360000000.0, "carbon_total_ton": 710747.7,
    "peak_mw": 66348.9, "cost_reduction_pct": 0.66, "target_met": false,
    "constraints": [{ "name": "수급 균형", "ok": true, "detail": "위반 없음" }]
  },
  "reserve_ratio": 0.1,
  "hydro_factor": 1.0,
  "demand_source": "forecast",
  "notes": ["유닛별 초기 출력(p_init_mw)이 없어 t=0 의 램프 제약을 생략했다"]
}
```

### 읽는 법

- `demand_source`: 실제로 푼 수요. `request`(요청의 `net_demand_mw`) / `forecast`
  (forecast_api 예측) / `data`(수집 실측). 기본 요청인데 `data` 면 예측을 못 받은 것이다.
  대시보드는 최적화 상세의 "MILP 수요" 줄에 표시한다.

- `status`: `optimal` | `feasible` | `infeasible` | `time_limit` | `error`.
  **`optimal` 이 아니면 급전값은 유효하지 않다** (전부 0). `notes` 에 진단 순서가 담긴다.
- `constraints`: 해를 받은 뒤 제약을 다시 검사한 결과
  (수급 균형 / 출력 상·하한 / 예비율 / 램프업 / 램프다운 / 최소 기동시간 /
  최소 정지시간 / 수력 저수율 제한 / 과잉발전 / 부하차단, ESS 를 쓰면 + ESS 출력
  한계 / SOC 범위 / SOC 전이식 / 종료 SOC / 동시 충방전). 정상 해에서는 전부
  `ok: true`. `status` 가 optimal 이 아니면 검증할 계획이 없으므로 `제약 검증`
  한 줄만 돌아온다.
- `model_size.total_time_s`: 응답시간 KPI(<= 10초)를 이 값으로 확인한다.
  (HTTP 왕복에는 데이터 로딩이 더해지지만, 로딩 결과는 파일 변경 전까지 캐시된다.)
- `baseline.cost_reduction_pct`: `(baseline - milp) / baseline x 100`. 기준 >= 10%.
  `target_met` 이 판정이다. 양쪽 모두 같은 회계(연료비 + 기동비)를 쓴다.
- `hours[].ess_mw`: ESS 순출력 (+ 방전 / - 충전). `use_ess: false` 면 0.
- `ess`: 사양 + 시간대별 충·방전·SOC + 피크 저감 효과. `peak_reduction_pct` 의
  정의는 `(ESS 미적용 순수요 피크 - 적용 후 발전기 부하 피크) / 전 x 100` 이고
  기준은 5% 다 ([formulation.md](formulation.md) 5.4). `target_met` 이 판정이다.
  `cost` 모드는 피크 감소를 **보장하지 않는다** (단가 차이가 없으면 ESS 를 쓸
  이유가 없다). 5% 를 보장해야 하면 `peak_shaving` 을 쓰고, 물리적으로 불가능한
  목표면 `status: infeasible` 로 돌아온다.
- ESS 를 켠 채 `include_baseline: true` 로 받은 `cost_reduction_pct` 는
  "MILP + ESS vs ESS 없는 Rule-based" 비교다. 조건이 다르다는 사실이 `notes` 에
  들어간다 (baseline 에 ESS 를 포함할지는 `[미정]`).

### HTTP 상태

| 코드 | 경우 |
|---:|---|
| 200 | 최적화가 끝났다. infeasible 도 200 이며 `status` 로 구분한다 |
| 422 | 입력 시계열이 모자라거나 길이가 안 맞는다 (`net_demand_mw` 길이 != `horizon_h` 등) |
| 500 | config 오류 (없는 `unit_ids`, generators.yaml 규칙 위반) |
| 503 | solver 를 이 환경에서 쓸 수 없다 |


## POST /api/v1/scenarios (dispatch_api `:8002`)

불확실성 시나리오 생성기. 스키마: `shared/schemas.py` 의 `ScenarioRequest` / `ScenarioSetResponse`.
방법은 [formulation.md](formulation.md) 7절. 기준 예측의 **수요만** 흔들고 태양광·풍력은 예측 그대로 둔다.
무작위가 없어 같은 기준 예측이면 항상 같은 결과다.

- **v4 (기본)**: 수요_t = 예측_t + u_s x m_t (m_t = forecast_api 90% 구간 반폭). u_s 와 확률은 최근 12개월
  (계획일 2025-12-01 ~ 2026-11-30, 365일) 의 예측 오차 u_day = mean_t (실제 − 예측) / m_t 를 10칸 (0.25 간격) 으로 나눈 표
  (`config/scenario_v4.json`, `scripts/build_scenario_v4.py`) 에서 읽는다. 오차는 월별 백테스트 모델 (`model_asof`) 과
  전날 기상 예보로 잰다 (모델이 학습하지 않은 날). 시나리오 10개.
  확률은 기본이 **가중치** (`scenario_generator.v4_probability: weighted`): 계획일 (`base.start`) 과 달·일이 가까운 날일수록
  크게 센다 (폭 `v4_weight_s_day` 30일, 기온·수요 무게는 config 로 켤 수 있고 기본은 끔). 칸 확률 = 칸 무게 합 / 전체 무게 합,
  u_s = 칸 안 u_day 의 무게 가중 평균. `uniform` 이면 365일 같은 무게 (확률 0.047 ~ 0.153). formulation.md 7.3.1.
  **기준 예측에 m_t 가 없으면 (`base_profile` 폴백, 구간 없는 `base`) v3 로 폴백**하고 `generator_note` 에 이유를 적는다.
  `base.start` 가 없으면 가중치를 잴 수 없어 균등으로 하고 `generator_note` 에 적는다.
- **v3**: 수요 x (1 ± `demand_step_pct` x k / 100), k = 1..`demand_steps`, 확률 균등.

모든 필드를 비울 수 있고(`{}` 만 보내도 된다), 비운 필드는 `config/stochastic.yaml` 의 `scenario_generator`
값으로 채운다. 아래 요청 예시의 값이 현재 config 값이다.

요청:

```json
{ "generator": "v4", "demand_steps": 5, "demand_step_pct": 2.0, "base": null }
```

| 필드 | 설명 |
|---|---|
| `generator` | `v4` / `v3`. 그 밖의 값은 422 |
| `demand_steps` | v3 만: 위·아래 단계 수 $n$ (1~25). 시나리오는 $2n$ 개 |
| `demand_step_pct` | v3 만: 단계당 수요 변화폭 (%, 0 초과 100 미만). 기본 5단계 x 2% → ±2·4·6·8·10% |
| `base` | 기준 예측 (`ScenarioProfile`). 비우면 아래 "기준 예측" |

범위 밖이면 422.

**기준 예측 (forecast_api 연동).** `base` 를 비우면 dispatch_api 가 forecast_api `POST /forecast` 로
수요·태양광·풍력의 예측을 받는다 (`config/stochastic.yaml` 의 `forecast` 블록).

- Day-ahead 조건: 계획일 D 의 0~23시를 전날 11시까지의 데이터로 예측한다 (`lead` 13h → 13~36시간 뒤).
  forecast_api 에 `end_date` = 결정 시각, `horizon_hours` = 36 으로 요청하고 뒤의 24시간을 쓴다.
- 계획일 D 는 **수요** 데이터가 결정 시각까지 있는 가장 최근 날이다 (`forecast.plan_day_basis: demand`, 11시가 지나면 내일).
  태양광·풍력 실측은 약 4주 늦게 들어오므로, 태양광·풍력은 `model: "lightgbm"`, `start_at_end_date: true`, 지점별
  `weather_override` (Open-Meteo 전날 예보) 로 과거 발전량 없이 예측한다. 이게 안 되면 세 target 이 모두 결정 시각까지
  데이터가 있는 가장 최근 D (태양광·풍력은 서빙 LSTM) 로 폴백한다. `base.renewable_model` 에 어느 쪽인지 남는다
  (`lightgbm` / `lstm`).
- 태양광·풍력의 음수 예측은 0 으로 둔다. forecast_api 의 `wind` 는 풍력 단독이다.
- forecast_api 를 쓸 수 없으면 `scenario_generator.base_profile` 로 폴백한다.
- 🟨 `end_date` 에 시각(`"2026-09-27 11:00:00"`)을 넣는 것은 forecast_api 스키마 설명(YYYY-MM-DD)에 없는
  사용법이다. 동작은 확인했고 B 와 계약으로 맞춰야 한다.

응답의 `base` 에 쓴 기준 예측이 그대로 실린다: `source` (`forecast_api` / `config`), `start` (계획 첫 시각),
`issued_at` (예측에 쓴 데이터의 마지막 시각), `*_margin_mw` (90% 구간 반폭. v4 는 `demand_margin_mw` 를 쓴다.
config 면 `null`), `temperature_c` (계획일 시간별 전날 기온 예보, ℃. 예보를 못 받았으면 `null`).
`generator` 는 실제로 쓴 생성기, `generator_note` 는 폴백·경고 (여러 개면 `; ` 로 잇는다).
`v4_probability` 는 v4 확률 방식 (`weighted` / `uniform`, v3 면 `null`), `n_eff` 는 가중치일 때 유효 표본 수
(Σw)²/Σw² — `check_min_n_eff` (30) 아래면 `generator_note` 와 `checks` (`유효 표본 수 ≥ 30`) 에 경고한다.
v4 칸 하나라도 무게 합이 0 이면 (그 칸에 과거 날이 없음, 시나리오가 10개보다 적어진다) 422 와 이유를 돌려준다.

`base.weather_input` 은 수요 예측 구간 기상이다. `forecast` = Open-Meteo 전날(48시간 전) 예보를 forecast_api 에 넘김
(`config/stochastic.yaml` forecast.weather_input), `observed` = 예보를 못 받아 관측값을 예보 대용으로 씀 (계획일 날씨를
미리 아는 셈이라 오차가 작게 잡힌다). v4 확률표도 `forecast` 조건으로 만들었다 — 조건이 다르면 `generator_note` 에 적는다.

응답 (배열은 24개 중 앞 2개, 시나리오는 10개 중 마지막 1개만):

```json
{
  "horizon_h": 24,
  "generator": "v4", "generator_note": null, "v4_probability": "weighted", "n_eff": 75.2,
  "base": { "demand_mw": [58471.2, 56333.8], "solar_mw": [0.0, 0.0], "wind_mw": [408.4, 402.0],
            "demand_margin_mw": [1857.2, 1831.7], "solar_margin_mw": [42.1, 38.9],
            "wind_margin_mw": [264.9, 294.0],
            "start": "2026-11-03T00:00:00+09:00", "issued_at": "2026-11-02T11:00:00+09:00",
            "source": "forecast_api", "weather_input": "forecast" },
  "scenarios": [
    { "scenario_id": "U+1.40", "probability": 0.107, "label": "구간 위 끝 +1.40배",
      "peak_net_load_mw": 73194.8, "demand_dev_pct": 7.61, "solar_dev_pct": 0.0, "wind_dev_pct": 0.0,
      "demand_mw": [61079.1, 58905.9], "solar_mw": [0.0, 0.0], "wind_mw": [408.4, 402.0] }
  ],
  "checks": [
    { "name": "시나리오 수 ≥ 10", "ok": true, "detail": "10개" },
    { "name": "확률 합 = 1", "ok": true, "detail": "1.000000" },
    { "name": "기대 수요 편향 ≤ 1%", "ok": true, "detail": "확률 가중 평균 vs 기준 예측 +0.44%" },
    { "name": "물리 범위", "ok": true, "detail": "수요 ≥ 0. 0 에서 자른 값 0개" }
  ]
}
```

(2026-12-02 로컬 실행값, 계획일 11/3 기준 예측. 숫자는 소수 일부를 줄였다.)

`scenarios` 는 수요가 낮은 쪽부터다. v4 id 는 `U` + u_s (`U-1.37` … `U+1.40`), v3 id 는 `D` + 변화율 (%)
(`D-10` … `D+10`, 폭이 정수가 아니면 `D+2.5` 꼴) 이다. v4 는 과거 오차가 위로 치우쳐 (평균 u +0.080) 기대 수요가
기준 예측보다 조금 높다 (위 예시 +0.44%). 각 시나리오의 `scenario_id`·`probability`·`demand_mw`·`solar_mw`·`wind_mw` 를 그대로
`/dispatch/stochastic` 의 `scenarios` 로 넘기면 된다.

## POST /api/v1/dispatch/stochastic (dispatch_api `:8002`)

Two-Stage Stochastic 급전 계획과 VSS. 스키마: `shared/schemas.py` 의 `StochasticRequest` / `StochasticResponse`.
정식화는 [formulation.md](formulation.md) 8절, VSS·EVPI 정의는 9절.

한 번 호출하면 RP(전 시나리오) → EV(평균 시나리오 1개) → EEV(EV 의 1단계 해 고정) 순으로 풀고,
`compute_ws` 가 켜져 있으면 WS(시나리오마다 1개씩) 를 더 푼다. `solver` 의 시간 제한·gap 은 **문제마다**
적용된다.

> **기본값은 시간 제한 없음이다** (`config/stochastic.yaml` 의 `request_defaults.time_limit: null`).
> 21기 x 시나리오 10개에서 RP·EV·EEV 를 모두 푸는 데 v4 시나리오로 7~15초 걸린다 (2026-12-02 로컬 측정, `precompute`
> 조건 gap 0.1%: 계획일 11/4 7초, 11/3 14초). 예전 v2 시나리오에서는 1~2분 걸렸다 (2026-11-12, 77초·113초).
> WS 를 켜면 시나리오 수만큼 더 걸린다. 시간 제한을 주면 RP 가 덜 풀려 VSS 가 음수로 나올 수 있다
> (예전 측정: 10초 제한에서 `status: time_limit`, `vss_pct` −36.8%). 대시보드 VSS 타일은 미리 계산해 둔
> `GET /dispatch/stochastic/latest` 를 쓴다.
> 기본 gap 0.5% 는 VSS(3% 안팎)에 비해 작지 않다. VSS 를 판정할 때는 `mip_gap` 을 0.001 이하로 준다.

요청 — 모든 필드를 비울 수 있다 (`{}`).

기본값 열의 숫자는 현재 `config/stochastic.yaml` 값이다. 필드를 비우면(`null`) 서버가 config 에서 채운다.

| 필드 | 기본값 | 설명 |
|---|---|---|
| `start` | `null` | 계획 시작 시각 (응답 timestamp 의 기준). `scenarios`·`base` 를 모두 비워 forecast_api 예측을 쓰면 **예측 구간의 시작 시각을 쓰고 이 값은 무시한다**. 그 밖에 `null` 이면 오늘 0시 (KST) |
| `horizon_h` | `null` | 아직 쓰지 않는다. 계획 길이는 시나리오 배열 길이다 |
| `scenarios` | `null` | 시나리오 직접 입력. `null` 이면 `/scenarios` 와 같은 생성기로 만든다 (7절) |
| `generator` | `null` → `v4` (`scenario_generator.generator`) | 시나리오 생성기 `v4` / `v3`. m_t 가 없으면 v3 로 폴백 |
| `demand_steps` | `null` → 5 (`scenario_generator.demand_steps`) | v3 만: 위·아래 단계 수. 시나리오는 2배 |
| `demand_step_pct` | `null` → 2.0 (`scenario_generator.demand_step_pct`) | v3 만: 단계당 수요 변화폭 (%) |
| `base` | `null` | 생성용 기준 예측 (`ScenarioProfile`). `null` 이면 forecast_api 예측, 실패하면 `base_profile` (`/scenarios` 의 "기준 예측") |
| `compute_ws` | `false` | `true` 면 WS·EVPI 도 계산. 시나리오 수만큼 더 풀어 느려진다 |
| `generator_ids` | `null` | 사용할 유닛 id. `null` 이면 `generators.yaml` 전체 |
| `use_ess` | `true` | **현재 무시된다.** 2단계에 ESS 를 넣지 않았다 (`formulation.md` 8.6, 🟨 C 와 상의) |
| `reserve_ratio` | `null` → 0.0 (`request_defaults.reserve_ratio`) | 1단계 예비율 $r$. 요건은 $(1 + r) \times$ 기대 순수요 $+$ `reserve_mw` 다. 부족분은 슬랙으로 허용하고 `config/stochastic.yaml` 의 페널티를 붙인다 (가정, 8.4 S5) |
| `reserve_mw` | `null` → 700 (`request_defaults.reserve_mw`) | 1단계 고정 예비력 $R$ (MW). 값은 가정이다 (8.2) |
| `shed_penalty_won_per_mwh` | `null` → 3,093,000 (`request_defaults.shed_penalty`) | 부하차단 페널티 $K$. VoLL 3,093원/kWh (KEEI 기본연구보고서 24-21) |
| `include_scenario_hours` | `false` | `true` 면 `scenarios[].hours` 에 시나리오별 시간 요약을 넣는다 |
| `solver` | `null` → `{null, 0.005}` (`request_defaults.time_limit`·`mip_gap`) | 문제당 시간 제한(초, `null` = 제한 없음)·상대 gap. 위 경고 참고. `solver` 를 주면서 일부만 채우면 빠진 값은 `SolverOptions` 스키마 기본값(10초, 0.005)이다 — 제한 없이 풀려면 `"time_limit_s": null` 을 적는다 |

```json
{
  "start": null,
  "horizon_h": 24,
  "scenarios": null,
  "generator": "v4",
  "demand_steps": 5,
  "demand_step_pct": 2.0,
  "base": null,
  "compute_ws": false,
  "generator_ids": null,
  "reserve_ratio": 0.0,
  "reserve_mw": 700,
  "shed_penalty_won_per_mwh": 3093000,
  "include_scenario_hours": false,
  "solver": { "time_limit_s": null, "mip_gap": 0.001 }
}
```

시나리오를 직접 줄 때 (배열 길이 = `horizon_h`):

```json
"scenarios": [
  { "scenario_id": "D+02", "probability": 0.1,
    "demand_mw": [61200.0, 59800.0], "solar_mw": [0.0, 0.0], "wind_mw": [1500.0, 1420.0] }
]
```

확률은 합이 1 이 아니어도 내부에서 정규화한다. 시나리오끼리 배열 길이가 다르면 422.

응답 필드:

| 필드 | 설명 |
|---|---|
| `status` | RP·EV·EEV 가 모두 `optimal` 이면 `optimal`, 아니면 RP → EV → EEV 순으로 처음 `optimal` 이 아닌 상태 (`feasible` · `time_limit` 등). `optimal` 이 아니면 VSS 를 믿지 않는다 |
| `solve_time_s` | RP·EV·EEV(·WS) 전체 풀이 시간 |
| `first_stage` | 유닛 x 시간 (21기 x 24h = 504행). `on` 은 1단계 기동계획 $u$. 1단계에는 출력 변수가 없어서 `p_mw` 는 시나리오 기대 출력 $\sum_s p_s P_{i,t,s}$ 다 |
| `expected_cost` | 시나리오 비용의 확률 가중 평균 (= RP 기대비용). `fuel_won` = 증분 연료비 + 무부하비 (8.3), `startup_won` = 1단계 기동비 + 당일 추가 기동비, `recourse_won` = 예비력 부족 페널티 (가정 항, 모든 시나리오에 같다), `shed_won` = 부하차단 페널티 |
| `expected_hours` | 시간별 수급의 확률 가중 평균. `reserve_pct` 의 공급능력은 가동 유닛 상한 합 + 태양광 + 풍력. `ess_mw` 는 항상 0 |
| `scenarios[]` | 시나리오별 `cost`, `shed_mwh`, `rt_adjust_mwh` (기대 출력 대비 그 시나리오 출력의 편차 $\sum\lvert P_s - E[P]\rvert$), `hours` |
| `vss` | `rp_won`·`ev_won`·`eev_won` 은 각 문제의 목적값. `vss_won` = EEV − RP, `vss_pct` = `vss_won` / `eev_won` x 100 (분모는 가정, 9절), `target_met` = `vss_pct` ≥ 3. `ws_won`·`evpi_won` 은 `compute_ws` 일 때만 |
| `start` | 실제로 쓴 계획 시작 시각 (forecast_api 예측을 쓰면 예측 구간의 시작) |
| `base_source` | 시나리오의 기준 예측 출처. `forecast_api` / `config` (`base_profile` 폴백) / `request` (요청이 `scenarios` 나 `base` 를 줌) |
| `scenario_generator` | 쓴 시나리오 생성기. `v4` / `v3` (요청했거나 폴백) / `request` (요청이 `scenarios` 를 줌) |
| `scenario_probability`, `scenario_n_eff` | v4 확률 방식 (`weighted` / `uniform`) 과 가중치일 때의 유효 표본 수. v3·`request` 면 `null` |

오류:

| 코드 | 경우 |
|---|---|
| 422 | `start` 누락, 시나리오 길이 불일치, 선택된 발전기 없음 (`generator_ids` 가 모두 없는 id), 입력값 오류 |
| 500 | RP·EV·EEV 중 하나의 해를 찾지 못함 (infeasible 또는 시간 안에 해 없음). EEV 는 평균 계획의 최소출력 합이 낮은 시나리오의 수요를 넘으면 infeasible 이다 (과잉 발전, 8.4 S1) |

응답 (숫자는 형태 예시):

```json
{
  "status": "optimal",
  "solve_time_s": 7.8,
  "start": "2026-09-22T00:00:00+09:00",
  "horizon_h": 24,
  "n_scenarios": 10,
  "first_stage": [
    { "timestamp": "2026-09-22T00:00:00+09:00", "unit_id": "nuclear_1", "on": true, "p_mw": 8500.0 }
  ],
  "expected_cost": {
    "fuel_won": 1.52e10, "startup_won": 3.1e8, "recourse_won": 4.2e8,
    "shed_won": 0.0, "total_won": 1.593e10
  },
  "expected_hours": [
    { "timestamp": "2026-09-22T00:00:00+09:00", "demand_mw": 61200.0, "supply_mw": 61200.0,
      "reserve_pct": 14.2, "shed_mw": 0.0, "ess_mw": 0.0, "co2_t": 31500.0 }
  ],
  "scenarios": [
    { "scenario_id": "U-1.37", "probability": 0.047,
      "cost": { "fuel_won": 1.49e10, "startup_won": 3.1e8, "recourse_won": 2.0e8,
                "shed_won": 0.0, "total_won": 1.541e10 },
      "shed_mwh": 0.0, "rt_adjust_mwh": 1850.0, "hours": null }
  ],
  "vss": {
    "rp_won": 1.593e10, "ev_won": 1.548e10, "eev_won": 1.651e10,
    "vss_won": 5.8e8, "vss_pct": 3.5,
    "ws_won": null, "evpi_won": null, "target_met": true
  },
  "base_source": "forecast_api",
  "scenario_generator": "v4"
}
```

## GET /api/v1/dispatch/stochastic/latest

대시보드 VSS 타일용. dispatch_api 가 켜질 때와 `precompute.refresh_interval`(1h) 마다 백그라운드로 Two-Stage 를 한 번 풀어 두고,
이 엔드포인트는 마지막 결과를 바로 돌려준다 (풀이 자체는 20초 안팎). 1시간마다 다시 풀어서 결정 시각(11시) 이 지나면
다음 날 계획으로 넘어간다. 계산 조건은 `config/stochastic.yaml` 의
`precompute` 블록이다 (예비력 700MW, 시간 제한 없음, gap 0.01% — 0.1% 면 EV 가 흔들려 VSS 가 2%p 넘게 바뀐 적이 있다). 시나리오는 `scenario_generator` 기본값 (v4, 10개 — 결과의 `scenario_generator` 에 실제로 쓴 생성기). 기준 예측은
`/scenarios` 와 같이 forecast_api 에서 받고 (실패하면 `base_profile`), 계획 구간은 그 예측 구간이다
(`result.start`, `result.base_source`). `base_profile` 로 폴백한 결과면 (`base_source: "config"`)
`retry_interval`(5분)마다 forecast_api 를 다시 불러 보고, 응답이 오면 그때 다시 푼다. 환경변수 `PRECOMPUTE_ENABLED=false` 면 계산하지 않는다.

스키마: `shared/schemas.py` 의 `StochasticLatest`.

| 필드 | 설명 |
|---|---|
| `state` | `pending` 시작 전 · `running` 계산 중 · `done` · `error` · `disabled` |
| `computed_at` | 마지막으로 성공한 계산 시각 (KST) |
| `n_scenarios`, `reserve_ratio`, `reserve_mw`, `shed_penalty_won_per_mwh`, `time_limit_s`, `mip_gap` | 계산 조건. `time_limit_s` 가 `null` 이면 제한 없음 |
| `result` | `StochasticResponse`. 아직 없으면 `null`. 계산 중이거나 실패해도 이전 결과는 남는다 |
| `error` | 마지막 실패 메시지 |

```json
{
  "state": "done", "computed_at": "2026-12-03T10:04:57+09:00",
  "n_scenarios": 10, "reserve_ratio": 0.0, "reserve_mw": 700.0,
  "shed_penalty_won_per_mwh": 3093000.0,
  "time_limit_s": null, "mip_gap": 0.001,
  "result": { "status": "optimal", "solve_time_s": 7.0, "start": "2026-11-04T00:00:00+09:00",
              "base_source": "forecast_api", "scenario_generator": "v4",
              "vss": { "rp_won": 95400000000.0, "eev_won": 107140000000.0, "vss_pct": 10.96, "...": "..." },
              "...": "..." },
  "error": null
}
```

## 탄소 상한 및 Pareto 분석

`POST /api/v1/dispatch/milp`의 선택 필드:

```json
{"carbon_cap_ton": 500000, "carbon_accounting": "lifecycle", "use_ess": true}
```

`carbon_cap_ton` 기본 null(제약 없음), 0 이상 유한 값. `carbon_accounting` 기본
`configured`는 기존 generators.yaml 계수, `lifecycle`은 config/carbon.yaml 프로필이다.

#### 기본 응답의 `carbon_reduction` 블록

기본 MILP 응답에는 탄소 감축 계획이 함께 들어간다. 같은 입력·예비율·ESS 조건에서
비용 최소 계획의 배출량 $E_{cost}$ 에 상한 $E_{cost}(1-r/100)$ 을 걸고 한 번 더 푼
결과이며, **주 계획(비용 최소)과 비용 절감률 KPI를 대체하지 않는다**
(docs/formulation.md 6.2).

위 응답 예시의 `carbon_reduction` 은 2026-10-09 창을 뒤에 측정한 실행값이라, 같은
예시의 `carbon.total_ton`(다른 날 실행)과 기준 배출량이 일치하지 않는다.

| 필드 | 뜻 |
|---|---|
| `target_pct`, `cap_ton` | 목표 감축률과 적용한 배출 상한 |
| `status`, `valid`, `optimal`, `achieved` | 풀이 상태, 제약 재검증 통과, 최적성, 목표 달성 |
| `reference_ton`, `plan_ton`, `reduction_pct` | 기준·감축 계획 배출량과 실제 감축률 |
| `max_reduction_pct` | 목표 미달 시 현재 조건의 최대 감축 가능률 (배출 최소 해 기준) |
| `reference_cost_won`, `plan_cost_won`, `cost_increase_pct` | 운영비(연료+기동)와 증가율 |
| `cost_reduction_pct` | 감축 계획의 Rule-based 대비 절감률 (`include_baseline` 일 때) |
| `abatement_cost_krw_per_ton` | 1 tCO2 감축 비용 |
| `by_fuel_delta_mwh`, `by_fuel_delta_ton`, `unit_changes` | 감축 수단 (석탄↓ / LNG↑, 유닛 운전 변화) |
| `checks` | 감축 계획의 제약 재검증 + 탄소 상한 검사 |

- 기본 목표는 `config/carbon.yaml` 의 `reduction.default_target_pct`(5%)이고
  `include_carbon_reduction=false` 로 끈다. 끄면 블록이 null 이다.
- 검증을 통과하지 못한 계획은 감축률·비용을 **null** 로 두고 status 만 싣는다.
- 생략 조건(블록 null + `notes` 에 이유): 기준 해 없음, `allow_load_shedding=true`,
  요청에 `carbon_cap_ton` 이 있는 경우.
- 두 풀이는 `reduction.time_limit_s` 예산을 공유하고 상대 gap 0 으로 푼다.
  10초 응답 KPI 는 `scripts/measure_dispatch_kpi.py --api-windows N` 이
  감축 off/on 두 조건으로 측정한다.
상한과 `allow_load_shedding=true` 조합은 422. 동일 산정 프로필끼리 비교해야 한다.
응답 carbon에는 `accounting_basis`, `factor_unit`, `cap_ton`, `cap_slack_ton`,
`cap_binding`, `valid`를 추가했다. 상한 없음/유효해 없음이면 slack/binding은 null이다.
기존 응답 숫자 필드는 하위 호환을 위해 유지하지만 `valid=false`는 배출 0 실적이 아니다.

`POST /api/v1/dispatch/pareto`는 비용 최소 계획 대비 탄소 감축 비용을 여러 목표에서
비교한다 (기본 MILP 의 감축 블록은 한 점만 계산한다). 여러 번 푸는 분석이므로 대시보드
분석 상세에서 사용자가 요청할 때만 호출한다. `include_carbon_reduction` 은 false 고정이며
감축 점은 `reduction_targets_pct` 로 지정한다. 기본 `carbon_accounting` 은 `lifecycle`
이므로, 기본 MILP(`configured`)와 숫자를 나란히 볼 때는 같은 값을 명시해야 한다.

```json
{
  "horizon_h": 24,
  "use_ess": true,
  "ess_mode": "cost",
  "carbon_accounting": "lifecycle",
  "points": 5,
  "total_time_limit_s": 30,
  "reduction_targets_pct": [5, 10]
}
```

MilpRequest의 수요/시각/유닛/예비율/수력/ESS 입력을 사용한다. 데이터는 한 번 로딩한다.
기본 accounting은 lifecycle. points는 2~20(끝점 포함 목표 표본 수), 총 시간은 최대 120초,
감축 목표는 0~100%, 최대 10개. 생략된 표본 수·시간 예산은 config/carbon.yaml을 따른다.
최소 배출 해 동점 처리와 감축 목표 풀이 때문에 실제 호출 횟수는 points보다 많을 수 있다.
Pareto는 gap=0으로 계산한다. 요청 solver 시간 제한은 각 풀이에도 적용한다.
`allow_load_shedding=true`, 외부 carbon_cap_ton, ESS combined, 초기보다 낮은 종료 SOC
하한은 422이다. Rule-based baseline 및 include_units 플래그는 이 분석에 사용하지 않는다.

응답:

- `state`: complete / partial / infeasible / error. 불가능한 개별 감축 목표는 전체 오류가 아니다.
- `timestamps`, `accounting_basis`, `factor_unit`, `factors`: 고정된 기간과 배출계수.
- `reference`: 같은 ESS 조건의 비용 최소 MILP. 기존 화면의 Rule-based와 다른 기준이다.
- `minimum`: 최소 배출 상한에서 비용 동점 처리한 계획.
- `maximum_reduction_pct`: 최적 끝점이 확인된 경우의 감축 가능률, 미확인/분모 0이면 null.
- `points`: 모든 계산 시도. 각 점에 status/valid/optimal, cap_ton, carbon_ton,
  operating_cost_krw, reduction_pct, cost_increase_pct, fuel_energy_mwh, operations,
  ess, checks, elapsed_s, notes 포함. operations는 유닛별 발전량·가동시간·기동횟수·출력 배열.
- `frontier`: 유효 표본 중 중복/지배 점을 제외한 목록. 전체 Pareto 집합이 아니다.
- `elapsed_s`, `notes`: 풀이 시간과 해석 조건. 시간 예산은 모델 빌드 등으로 소폭 초과 가능.

infeasible/해 없음/검증 실패한 점의 비용·배출·변화율은 null, 발전량과 운전 목록은 비어 있다.
HTTP 200은 계산 결과의 전달을 뜻하며 최적성은 각 점의 status/optimal로 확인한다.
잘못된 입력 422, 설정 오류 500, solver 미설치 503이다.

## GET /api/v1/dispatch/base

MILP (`demand_source=forecast`) 와 Two-Stage 가 쓰는 기준 예측. 대시보드 통합 관제가 계획과 같은
태양광·풍력을 보여 주려고 부른다 (forecast_api `/forecast` 를 따로 부르면 태양광·풍력 예측 시작이
발전원 실측 끝 (약 4주 전) 이라 실시간 계획일과 겹치지 않는다). `forecast_client.cached_latest_base`
를 그대로 낸다. 같은 계획일이면 그 계획일에 처음 받은 예측을 계속 쓰므로 (Day-ahead 결정은 하루 한 번),
MILP·VSS 타일 (`/stochastic/latest`)·Two-Stage 탭 (`/stochastic/mix/latest`) 이 같은 예측으로 푼다.

스키마: `shared/schemas.py` 의 `ScenarioProfile` (`demand_mw`, `solar_mw`, `wind_mw`, 각 90% 구간 반폭,
`start`, `issued_at`, `source`, `weather_input`, `renewable_model`). forecast_api 를 쓸 수 없으면 503
(config `base_profile` 로 폴백하지 않는다. MILP 도 이때 예측 기준으로 풀지 못한다).

## GET /api/v1/dispatch/stochastic/mix/latest

대시보드 Two-Stage 탭 (발전원 조합 15개 VSS 비교) 용. 조합 15개 x RP·EV·EEV·WS 라 5분쯤 걸려서, 위
`/latest` 계산과 같은 백그라운드 스레드가 **VSS 타일의 기준 예측 계획일이 바뀔 때만** 같은 기준 예측으로 푼다
(`precompute.mix_enabled`, 문제당 시간 제한 `mix_time_limit` 120초, gap 은 `precompute.mip_gap`). 계산은
`services/dispatch_api/vss_mix_compute.py`. 기준 조합 (4개 전체) 값은 `/latest` 의 VSS 와 같다.

스키마: `shared/schemas.py` 의 `StochasticMixLatest`.

| 필드 | 설명 |
|---|---|
| `state` | `pending` · `running` (새 계획일 계산 중, 이전 `result` 는 남는다) · `done` · `error` · `disabled` |
| `computed_at` | 마지막으로 성공한 계산 시각 (KST) |
| `plan_day` | `result` 의 계획일 (`YYYY-MM-DD`) |
| `result` | 아래 모양의 dict. 아직 없으면 `null` |
| `error` | 마지막 실패 메시지 |

`result` (일부):

```json
{
  "plan_day": "2026-12-03", "generator": "v4", "generator_note": null,
  "weather_input": "forecast", "renewable_model": "lightgbm",
  "start": "2026-12-03T00:00:00+09:00", "base_issued_at": "2026-12-02T11:00:00+09:00",
  "groups": { "원자력": ["nuclear"], "석탄": ["bituminous_coal", "anthracite"], "LNG": ["lng"], "수력": ["hydro"] },
  "group_capacity_mw": { "원자력": 20840.0, "...": "...", "태양광": 12000.0, "풍력": 8000.0 },
  "base": { "demand_mw": ["..."], "solar_mw": ["..."], "wind_mw": ["..."] },
  "scenarios": [ { "id": "U-1.37", "probability": 0.047, "demand_mw": ["..."] } ],
  "rows": [
    { "combo": ["원자력", "석탄", "LNG", "수력"], "capacity_mw": 110240.0, "short": false,
      "status": "optimal", "vss_pct": 11.19, "bound_pct": 12.5, "shed_mwh": 14.0,
      "rp_won": 108620000000.0, "eev_won": 122310000000.0, "ws_won": 107000000000.0,
      "cost": { "...": "..." }, "plan": { "원자력": { "units": 4, "on": ["..."], "mw": ["..."] } },
      "scenarios": [ { "id": "U-1.37", "probability": 0.047, "total_won": 0.0, "shed_mwh": 0.0 } ],
      "error": null, "seconds": 21.7 }
  ]
}
```

`short` 는 조합 설비가 시나리오 최대 순수요보다 작은 경우 (VSS 가 정전 비용에서 나와 비교에서 뺀다).
대시보드는 이 API 에 `result` 가 없거나 응답이 없으면 저장소 스냅샷 `services/dashboard/vss_mix.json`
(`scripts/measure_vss_mix.py` 가 같은 함수로 만든다) 을 보여 주고 출처를 표시한다.
