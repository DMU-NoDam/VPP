# VPP 전력 수급 최적화

<p align="center">
  <img src="docs/images/hero.png" alt="VPP 통합 관제 대시보드 — 발전원 6종과 VPP 관제센터" width="720">
</p>

> 공공데이터로 내일의 전력 수요·태양광·풍력을 **예측**하고, 발전기를 언제 켜고 얼마나 돌릴지 **최적화**해서, 규칙대로 돌릴 때보다 **싸고 탄소가 적은** 급전 계획을 만든다. 예측이 빗나갈 때를 대비한 **Two-Stage Stochastic (선택 과제 A)** 까지 포함한다.

## 한눈에 보기

```mermaid
flowchart LR
    A["① 수집<br/>KPX · 공공데이터포털<br/>기상청 · K-water"] --> B["② 예측<br/>수요 · 태양광 · 풍력<br/>LSTM + 90% 예측구간"]
    B --> C["③ 최적화<br/>MILP 기동정지 + 급전<br/>ESS · 탄소 · 제약 검증"]
    B --> D["④ 불확실성<br/>수요 시나리오 10개<br/>Two-Stage · VSS"]
    C --> E["⑤ 대시보드<br/>통합 관제 · 분석<br/>Two-Stage 테스트"]
    D --> E
```

| 질문 | 답 |
| --- | --- |
| 무엇을 푸나 | 내일 24시간 동안 발전기 21기를 언제 켜고(0/1) 얼마나 돌릴지(MW) — 기동정지(UC) 포함 경제급전(ED) |
| 무엇과 비교하나 | 연료비 싼 순서대로 켜는 Rule-based 계획. 같은 비용 회계로 절감률을 낸다 |
| 무엇이 더 있나 | ESS 피크 감소, 발전원별 탄소 배출, 위기 시나리오(폭염·발전소 탈락·재생에너지 급감) 예비율 |
| 어떻게 띄우나 | `docker-compose up` 한 번. 서비스 4개는 서로 import 하지 않고 REST(HTTP)로만 통신한다 |
| API 키가 없으면 | 저장소의 CSV 스냅샷만으로 전체가 뜬다 |

## 핵심 결과

| KPI | 목표 | 결과 | 근거 |
| --- | --- | --- | --- |
| 수요 예측 MAPE (24h / 168h) | ≤ 4% / ≤ 7% | **3.42% / 3.37%** ✅ | `services/forecast_api/models/saved/model_comparison.md` (test 구간, LSTM) |
| 90% 예측구간 커버리지 (수요 24h) | ≥ 85% | **88.8%** ✅ | 같은 파일 |
| 태양광 / 풍력 nMAE (24h, 설비용량 기준) | ≤ 12% / ≤ 15% | **1.64% / 3.05%** ✅ | 같은 파일 |
| MILP 비용 절감률 (vs Rule-based) | ≥ 10% | 계획일마다 다르다 | `scripts/measure_dispatch_kpi.py`, 대시보드 최적화 결과 패널 |
| ESS 피크 감소율 | ≥ 5% | 계획일마다 다르다 | `scripts/measure_dispatch_kpi.py`, [docs/formulation.md](docs/formulation.md) 5.6장 |
| VSS (Two-Stage 가치) | ≥ 3% | **11.19%** ✅ (계획일 2026-12-03) | [docs/formulation.md](docs/formulation.md) 7~9장 |

## 화면

### 통합 관제 — 지금 상태 · 발전원 3D · 예비율 · 위기 시나리오

![통합 관제](docs/images/dashboard_main.png)

가운데 3D 단지에서 발전원별 출력을 보고, 아래 타임라인으로 계획일 24시간을 넘겨 본다. 왼쪽 위기 시나리오를 누르면 그 상황의 예비율(7% 미만 Warning, 5% 미만 Critical)을 보여 준다. 하단은 Merit Order, ESS 충·방전, 탄소 추이, MILP·Two-Stage 결과.

### 분석 — 기간별 탄소 · ESS 피크 감소 · 비용-탄소 Trade-off

![분석](docs/images/dashboard_analysis.png)

고른 기간의 실측 순수요로 MILP 를 ESS 있음·없음 두 번 풀어 비교한다. ESS 가 피크를 줄이고 비용을 낮추지만 충전 손실만큼 탄소가 늘 수 있다는 Trade-off 를 한 화면에 보여 준다.

### Two-Stage 테스트 — 발전원 조합 15개의 VSS 비교

![Two-Stage 테스트](docs/images/dashboard_two_stage.png)

발전원 조합별로 Two-Stage 를 풀어 VSS 가 가장 높은·낮은 조합을 고르고, 조합을 누르면 3D 단지와 공급 구성이 바뀐다. dispatch_api 가 계획일이 바뀔 때마다 서버에서 계산한다.

> 스크린샷은 로컬 실행 화면 예시다. 숫자는 계획일·데이터 스냅샷에 따라 달라진다.

## 구현 현황

| 모듈 | 상태 | 위치 |
| --- | --- | --- |
| 데이터 수집 (KPX·SMP·기상청·K-water) | 구현 | `services/collector` |
| 시계열 예측 `POST /api/v1/forecast` | 구현 (세 대상 모두 LSTM 서빙, LightGBM 은 비교·대체용) | `services/forecast_api` |
| MILP 경제급전 `POST /api/v1/dispatch/milp` | 구현 (Rule-based 비교·ESS·탄소 포함) | `services/dispatch_api` |
| 시나리오 생성 `POST /api/v1/scenarios` | 구현 (v4: 예측구간 x 과거 오차 분포, 10개) | `services/dispatch_api/scenarios.py` |
| 선택 A: Two-Stage Stochastic + VSS | 구현 | `services/dispatch_api/stochastic.py` |
| 선택 B: RL 급전 에이전트 | 미구현 | - |
| 위기 시나리오 시뮬레이터 | 부분 구현 (대시보드가 collector 실측 하루에 3종을 적용해 예비율 표시, 시나리오별 재급전은 없음) | `services/dashboard`, `docs/formulation.md` 10장 |
| 통합 관제 대시보드 (Streamlit) | 구현 | `services/dashboard` |

## 시스템 아키텍처

```mermaid
flowchart TB
    EXT["Public API<br/>KPX · data.go.kr · 기상청 · K-water"] --> COL
    OM["Open-Meteo<br/>전날 기상 예보"] -.-> DIS
    COL["collector :8000<br/>수집 · GET /data/{name}"] -- write --> CSV[("data/csv<br/>스냅샷")]
    CSV -- read --> FC["forecast_api :8001<br/>LSTM 예측 + 90% 구간"]
    CSV -- read --> DIS["dispatch_api :8002<br/>MILP · ESS · 탄소<br/>시나리오 · Two-Stage"]
    DIS -- REST --> FC
    DIS -- REST --> COL
    DASH["dashboard :8501<br/>Streamlit"] -- REST --> COL
    DASH -- REST --> FC
    DASH -- REST --> DIS
```

외부 API 는 collector 가 받는다. 예외는 dispatch_api 의 Open-Meteo 전날 기상 예보 하나다 (아래 dispatch_api).

- **collector**: 기동 시 `data/csv`를 메모리에 올리고 `GET /data/{name}`으로 내보낸다. `COLLECT_ENABLED=true`면 마지막 시각 이후 결측 구간을 API로 백필하고 `INTERVAL_SEC`(기본 300초)마다 반복한다. 기본값은 `false`라 API 키 없이도 CSV 스냅샷만으로 전체 시스템이 뜬다.
- **forecast_api**: `data/csv`를 직접 읽어 피처를 만들고 저장된 모델(`models/saved/`, 세 대상 모두 LSTM. 못 읽으면 LightGBM)로 예측한다. 요청마다 재학습하지 않는다. 요청에 `weather_override`(예측 구간 기상 예보)가 있으면 수요 예측에 관측값 대신 쓴다.
- **dispatch_api**: 급전 입력(수요·발전원별 출력·댐 저수율)은 `data/csv`를, 발전기·ESS·솔버 파라미터는 `config/`를 읽는다. 시나리오 기준 예측은 forecast_api를 REST로 부르고, 실패하면 `config/stochastic.yaml`의 `base_profile`로 폴백한다. forecast_api 를 부를 때 수요 예측 구간의 기상으로 Open-Meteo 전날(48시간 전) 예보를 받아 넘기고(`weather_forecast.py`, 기온 보정용 관측은 collector REST), 못 받으면 관측 기상으로 폴백한다. 연료비는 collector REST → 실패 시 CSV 순으로 읽는다. 기준 예측의 계획일은 수요 데이터 기준이고, 실측이 늦는 태양광·풍력은 LightGBM + 전날 예보로 받는다. 기동 시와 1시간마다 백그라운드 스레드가 Two-Stage 결과를 미리 계산해 `/latest`로 제공한다.
- **dashboard**: 설정 외의 모든 데이터를 세 서비스의 REST로 받는다. 응답이 없거나 아직 계약이 없는 패널은 목업으로 그리고 `목업` 태그를 단다.

## 실행 방법

요구 환경: Docker 24.0+, Docker Compose 2.0+

```bash
cp .env.example .env
docker-compose up --build
```

| 서비스 | 포트 | 확인 주소 |
| --- | --- | --- |
| collector | 8000 | http://localhost:8000/health |
| forecast_api | 8001 | http://localhost:8001/health |
| dispatch_api | 8002 | http://localhost:8002/health |
| dashboard | 8501 | http://localhost:8501 |

## API

요청/응답 JSON 샘플은 [docs/api_spec.md](docs/api_spec.md)에 있다.

| 서비스 | 메서드 · 경로 | 설명 |
| --- | --- | --- |
| collector | `GET /health` | 상태 + 데이터셋별 행 수 |
| collector | `GET /datasets` | 데이터셋 정의 (컬럼·키·간격·행 수) |
| collector | `GET /data/{name}?start=&end=&limit=` | 데이터셋 행 조회 |
| forecast_api | `POST /api/v1/forecast` | 수요·태양광·풍력 24~168h 예측 + 90% 예측구간 |
| dispatch_api | `POST /api/v1/dispatch/milp` | UC+ED MILP 급전 계획, Merit Order, 비용, 탄소, ESS, 제약 검증, Rule-based 비교 |
| dispatch_api | `POST /api/v1/scenarios` | 수요·태양광·풍력 불확실성 시나리오와 확률 |
| dispatch_api | `POST /api/v1/dispatch/stochastic` | Two-Stage 급전 계획 + VSS (RP·EV·EEV, 선택 시 WS·EVPI) |
| dispatch_api | `GET /api/v1/dispatch/stochastic/latest` | 서버가 미리 계산한 최신 Two-Stage 결과 |
| dispatch_api | `GET /api/v1/dispatch/stochastic/mix/latest` | 서버가 계획일마다 계산한 발전원 조합 15개 VSS |
| dispatch_api | `GET /api/v1/dispatch/base` | MILP·VSS 가 쓰는 기준 예측 (계획일 24h 수요·태양광·풍력) |

`POST /api/v1/dispatch/milp`는 모든 필드에 기본값이 있어 `{}`만 보내도 수집 데이터의 최신 연속 24시간으로 푼다.

## 데이터

`data/csv`에 CSV 스냅샷이 커밋되어 있어 API 장애·키 없음 상태에서도 실행된다. 기간은 저장소의 현재 스냅샷 기준이다.

| 데이터셋 | 출처 | 간격 | 스냅샷 기간 |
| --- | --- | --- | --- |
| `power_demand` | KPX 전력수급현황 (`sukub.do`) — 현재수요·공급능력 | 5분 | 2023-01-01 ~ 2026-11-08 |
| `trading_by_fuel` | data.go.kr `getPowerTradingResultInfo1` — 연료원별 설비용량·거래량 | 1시간 | 2023-01-01 ~ 2026-10-10 |
| `smp` | data.go.kr `getSmpWithForecastDemand` (육지) | 1시간 | 2025-07-01 ~ 2026-11-08 |
| `weather` | 기상청 API허브 `kma_sfctm3` — 기온·습도·풍속·일사량, 13개 지점 | 1시간 | 2023-01-01 ~ 2026-11-08 |
| `dam_status` | K-water `sluicePresentCondition/mntlist` — 소양강댐 수위·유입·방류·저수율 | 10분 | 2025-07-01 ~ 2026-11-08 |
| `fuel_cost` | 연료원별 월 단가 (수집 API 없음, CSV로만 관리) | 월 | 2025-07 ~ 2026-08 |

파생 변수(CDD·HDD, 요일·주말·공휴일 플래그, 기상 이동평균)는 forecast_api의 `features.py`에서 만든다. 소스별 상세는 [docs/data_sources.md](docs/data_sources.md).

## 모듈 상세

### 예측 (`services/forecast_api`)

- 서빙 모델: 세 대상 모두 LSTM (`models/saved/model_comparison.md` — 같은 시험 구간에서 기준을 통과한 모델 중 24h·168h 오차가 낮은 쪽). LSTM 을 못 읽으면 LightGBM 으로 대체한다
- LSTM: 최근 24시간 시퀀스(1시간 전 값 + 기상 + 달력)로 1시간씩 이어서 예측. 태양광은 이용률로 학습 후 설비용량을 곱한다
- LightGBM (대체용): 수요는 lag 피처로 이어서 예측 (recursive), 태양광·풍력은 기상 + 달력으로 각 시각을 바로 예측 (direct)
- 90% 예측구간: Conformal Prediction (calibration 4주 구간의 오차 분위수). LSTM 은 "몇 시간 뒤 x 몇 시" 가변 폭
- 학습은 오프라인 스크립트(`models/train_lgbm.py`, `models/train_lstm.py`)로 하고 결과를 `models/saved/`에 저장한다. 데이터 분할은 시간순 train / calib(4주) / test(2주)
- 미래 기상: 기본은 해당 시각 관측값을 예보 대용으로 쓰고 (관측값도 없으면 시간대별 과거 평균), 요청에 `weather_override` 가 있으면 수요는 그 예보를 쓴다. Day-ahead 시나리오 경로(dispatch_api)는 Open-Meteo 전날 예보를 넘긴다

### MILP 경제급전 (`services/dispatch_api`)

- PuLP + HiGHS. 발전기는 `config/generators.yaml`의 대표 유닛(현재 원자력 4, 유연탄 5, 무연탄 2, LNG 5, 수력 5 = 21기)
- 목적함수: 연료비 + 기동비 최소화
- 제약: 수급 균형, 예비율 ≥ 10%, 출력 상하한, 램프업/다운, 최소 기동/정지 시간, 수력 저수율 30% 미만 시 출력 제한
- 해를 받은 뒤 `validation.py`가 모든 제약을 다시 검사해 응답 `constraints`에 싣는다
- Rule-based 베이스라인(`baseline.py`): 연료비 오름차순 우선순위, 매 시간 독립 결정, ESS·예측 미사용. 같은 비용 회계로 절감률을 계산한다
- ESS(`config/ess.yaml`): 충방전 4,700MW, 용량 32,900MWh, 왕복효율 75%, SOC 10~95%. 모드 `cost` / `peak_shaving` / `combined`
- 탄소(`carbon.py`): 발전원별 배출계수로 시간대별·발전원별·유닛별 배출량과 배출집약도 계산
- 수식과 기호↔코드 매핑은 [docs/formulation.md](docs/formulation.md) 4~6장, 11장

### Two-Stage Stochastic (선택 A)

- Pyomo + HiGHS
- 1단계(Day-ahead): 시나리오와 무관한 발전기 기동/정지 결정
- 2단계(Real-time): 시나리오별 출력과 부하차단
- 시나리오 (v4): forecast_api Day-ahead 예측의 수요만 "예측 + u x 90% 구간 반폭" 으로 흔든 10개. u 와 확률은 최근 12개월 (365일) 예측 오차를 10칸으로 나눈 표 (`config/scenario_v4.json`, `scripts/build_scenario_v4.py`). 오차는 그날을 학습하지 않은 월별 백테스트 모델 (forecast_api `models/backtest_lstm.py`) 로 잰다. 수요 예측 구간 기상은 Open-Meteo 전날(48시간 전) 예보 (`weather_forecast.py`, forecast_api `weather_override`). 칸 확률은 계획일과 달·일이 가까운 날일수록 크게 센 가중치 (폭 30일, 유효 표본 수 30 미만이면 경고, `v4_probability: uniform` 이면 365일 같은 무게). 태양광·풍력은 예측 그대로, 무작위 없음. 구간이 없으면 이전 방식 v3 (수요 ±2~10%, 균등 확률) 로 폴백
- VSS = EEV − RP, `vss_pct` = VSS / EEV × 100
- 계획일: 수요 데이터 기준 (11시가 지나면 내일). 태양광·풍력 실측은 약 4주 늦게 들어와서, 태양광·풍력은 과거 발전량 없이 LightGBM + 전날 예보 기상으로 예측한다
- 결과 (precompute 조건: 예비력 700MW, 부하차단 3,093원/kWh, gap 0.01%): 계획일 2026-12-03 VSS 11.19% (실시간). 이전 측정 11/3 6.73%, 11/4 10.96%. 날짜에 따라 달라진다
- 대시보드 Two-Stage 탭의 발전원 조합 15개 비교는 dispatch_api 가 계획일이 바뀔 때마다 백그라운드로 계산해 `GET /api/v1/dispatch/stochastic/mix/latest` 로 내준다 (`vss_mix_compute.py`). 서버 결과가 없으면 저장소 스냅샷 `services/dashboard/vss_mix.json` (`scripts/measure_vss_mix.py`) 을 보여 준다
- 정식화와 측정 기록은 [docs/formulation.md](docs/formulation.md) 7~9장

### 대시보드 (`services/dashboard`)

| 페이지 | 내용 |
| --- | --- |
| 통합 관제 | 3D 발전 단지와 24시간 타임라인, 수요·공급·예비율 게이지와 알람(7% 미만 Warning, 5% 미만 Critical), 위기 시나리오, Merit Order, ESS, 탄소 추이, MILP·Two-Stage 결과 |
| 분석 | 고른 기간의 탄소·ESS 분석 (ESS 있음·없음 MILP 재계획 비교), 비용·탄소 Trade-off, 발전원별 탄소 기여 |
| Two-Stage 테스트 | 발전원 조합 15개의 VSS 비교 (3D 발전 단지, 최고·최저 조합, 비교표). 서버가 최신 계획일마다 계산 (`/dispatch/stochastic/mix/latest`), 없으면 스냅샷 |

판정 기준·알람 임계값·목업 값은 `config/dashboard.yaml`에 있다.

## 개발

```bash
pip install -e ".[dev]"
ruff check .
pytest            # --cov=services 가 pyproject.toml 에 설정되어 있다
```

GitHub Actions(`.github/workflows/ci.yml`)가 push·PR마다 Python 3.11에서 `ruff check .`와 `pytest`를 돌린다.

## 디렉터리 구조

```
.
├── docker-compose.yml
├── pyproject.toml            # 전체 의존성 + ruff/pytest 설정
├── .env.example
├── config/
│   ├── settings.yaml         # 급전 horizon, 솔버, 예비율, 수력 제약
│   ├── generators.yaml       # 발전기 유닛 파라미터
│   ├── ess.yaml              # ESS 사양·운전 모드
│   ├── stochastic.yaml       # 시나리오 생성기, Two-Stage, 미리 계산, 기준 예측·기상 예보 조회, 연료비 조회
│   ├── scenario_v4.json      # 시나리오 v4 확률표 (scripts/build_scenario_v4.py 가 만듦)
│   └── dashboard.yaml        # 알람·KPI 기준, 목업 값
├── data/csv/                 # 수집 데이터 스냅샷
├── docs/
│   ├── formulation.md        # 수학적 정식화
│   ├── api_spec.md           # 엔드포인트 요청/응답 샘플
│   ├── data_sources.md       # 데이터 출처
│   └── images/               # README 스크린샷
├── scripts/
│   ├── measure_dispatch_kpi.py   # MILP KPI 측정
│   ├── build_scenario_v4.py      # 시나리오 v4 확률표
│   └── measure_vss_mix.py        # 발전원 조합별 VSS (Two-Stage 탭)
├── shared/                   # 공용 스키마(schemas.py)·상수
├── services/
│   ├── collector/            # 수집기(sources/) + data_api
│   ├── forecast_api/         # 예측 API + 학습 스크립트·저장 모델
│   ├── dispatch_api/         # MILP·Rule-based·ESS·탄소·시나리오·Stochastic
│   └── dashboard/            # Streamlit
└── tests/
```

## 팀원별 기여

| 이름 | 역할 | 담당 내용 |
| --- | --- | --- |
| 이권희 | A 데이터·인프라 | collector 수집 파이프라인(KPX·data.go.kr·기상청·K-water), CSV 스냅샷과 data_api, `docs/data_sources.md`, 발전기 데이터 |
| 최진솔 | B 예측 | forecast_api, LightGBM·LSTM 학습과 비교, Conformal 예측구간, 피처 엔지니어링 |
| 육나윤 | C 최적화 | UC/ED MILP, Rule-based 베이스라인, ESS, 탄소 계산, 제약 사후 검증, config 로더, KPI 측정 스크립트, CI |
| 민도현 | D 확률·문서·통합 | 시나리오 생성기(v4 확률표, 월별 백테스트 모델), Two-Stage Stochastic·VSS, 미리 계산, forecast_api 연동·전날 기상 예보 입력, 발전원 조합별 VSS, 대시보드, `formulation.md`·`api_spec.md` |

### 탄소 감축

`POST /api/v1/dispatch/milp` 기본 응답에 **탄소 감축 계획**이 함께 들어간다
(`carbon_reduction` 블록). 같은 수요·예비율·ESS 조건에서 비용 최소 계획의 배출량을
기준으로 상한을 걸고 다시 풀어, 감축률·운영비 증가율·감축 비용(원/tCO2)·발전원별
발전량과 배출 변화·유닛별 가동·기동 변화를 돌려준다.

주 급전 계획과 비용 절감률 KPI는 **비용 최소 해를 그대로 쓴다** — 감축 계획은 이를
대체하지 않는 부가 블록이다. 대시보드는 통합 관제의 최적화 결과 타일·탄소 추이와
분석 상세의 탄소 감축 패널에서 이 블록만 읽으며, API 실패 시 목업으로 대체하지 않는다.

- 기본 목표 5% (`config/carbon.yaml` 의 `reduction.default_target_pct`).
  요청의 `carbon_reduction_target_pct`가 우선하고 `include_carbon_reduction=false`로 끈다.
- 목표가 불가능하면 감축률 대신 풀이 상태와 현재 조건의 **최대 감축 가능률**을 싣는다.
- 선택 `carbon_cap_ton`으로 배출 상한을 직접 지정할 수도 있다(이때 감축 분석은 생략).
- `POST /api/v1/dispatch/pareto`: 비용–탄소 표본과 목표 감축률의 실현 가능성 계산
  (여러 번 푸는 분석이라 분석 상세에서 요청할 때만 호출한다).
- 새 분석 계수: `config/carbon.yaml`. 급전 가능한 발전원의 전과정 배출 범위 중간값을
  사용하는 시나리오이며 국내 발전소 실측·공식 감축 실적이 아니다. 기존 기본 계수는 유지한다.
- 반복 측정: `python scripts/measure_carbon_kpi.py --windows 3 --json /tmp/carbon.json`.
- 응답시간: `python scripts/measure_dispatch_kpi.py --api-windows 3` 이 감축 off/on을 따로 기록한다.
- 계약·해석: `docs/api_spec.md`, `docs/formulation.md` 6.1–6.3.
