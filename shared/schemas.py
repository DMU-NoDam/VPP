"""공용 pydantic 스키마 껍데기 — 필드 정의만, 검증 로직 없음."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class ForecastRequest(BaseModel):
    target_date: datetime
    horizon_h: int
    region: str | None = None


class ForecastPoint(BaseModel):
    timestamp: datetime
    demand_mw: float
    solar_mw: float
    wind_mw: float


class ForecastResponse(BaseModel):
    model_version: str
    points: list[ForecastPoint]


# --- 급전 공통 (초안: /dispatch/milp 와 같이 쓰려는 조각, C 와 맞춰야 함) ------------

SolveStatus = Literal["optimal", "feasible", "infeasible", "time_limit", "error"]
ScenarioGenerator = Literal["v3", "v4"]  # 시나리오 생성기 (docs/formulation.md 7절)


class SolverOptions(BaseModel):
    time_limit_s: float | None = 10.0  # None 이면 제한 없음
    mip_gap: float = 0.005


class UnitHour(BaseModel):
    """유닛 1개 x 1시간 급전값."""

    timestamp: datetime
    unit_id: str      # generators.yaml 의 id
    on: bool          # 기동 여부 u[g,t]
    p_mw: float       # 출력 (stochastic 의 first_stage 에서는 시나리오 기대 출력)


class HourSummary(BaseModel):
    """1시간 수급 요약. 대시보드 게이지·알람이 이걸 본다."""

    timestamp: datetime
    demand_mw: float
    supply_mw: float
    reserve_pct: float   # (가용 용량 - 수요) / 수요 * 100
    shed_mw: float       # 부하차단 슬랙. 0 이 아니면 용량 부족
    ess_mw: float        # + 방전 / - 충전
    co2_t: float


class CheckItem(BaseModel):
    """검증 1건. 제약 위반 검사와 시나리오 검증이 같이 쓴다."""

    name: str
    ok: bool
    detail: str


class CostBreakdown(BaseModel):
    fuel_won: float
    startup_won: float
    recourse_won: float  # 예비력 부족 페널티 (가정 항. 부족이 없으면 0, MILP 에서는 0)
    shed_won: float      # 부하차단 페널티
    total_won: float


# --- POST /api/v1/dispatch/stochastic ------------------------------------------


class Scenario(BaseModel):
    """불확실성 시나리오 1개. 리스트 길이는 horizon_h."""

    scenario_id: str
    probability: float
    demand_mw: list[float]
    solar_mw: list[float]
    wind_mw: list[float]


# --- POST /api/v1/scenarios (시나리오 생성기) --------------------------------------


class ScenarioProfile(BaseModel):
    """24h 기준 예측. 리스트 길이 = horizon."""

    demand_mw: list[float]
    solar_mw: list[float]
    wind_mw: list[float]
    # 90% 예측구간 반폭 (upper - 예측, MW). forecast_api 예측이면 채워진다.
    # 시나리오 생성기 v4 는 demand_margin_mw 로 수요를 흔든다
    # (없으면 v3 로 폴백, formulation.md 7절)
    demand_margin_mw: list[float] | None = None
    solar_margin_mw: list[float] | None = None
    wind_margin_mw: list[float] | None = None
    start: datetime | None = None      # 첫 값의 시각. forecast_api 예측이면 채워진다
    issued_at: datetime | None = None  # 예측에 쓴 데이터의 마지막 시각 (Day-ahead 결정 시점)
    # "forecast_api" / "config" (base_profile) / None (요청이 준 값)
    source: str | None = None
    # 예측 구간 기상: "forecast" (전날 예보) / "observed" (관측값을 예보 대용 — 오차가 작게 잡힌다)
    weather_input: str | None = None
    # 태양광·풍력 예측 모델: "lstm" (서빙 모델, 과거 발전량 사용) /
    # "lightgbm" (실측 없이 예보 기상만,
    # 수요 기준 실시간 계획일)
    renewable_model: str | None = None
    # 계획일 시간별 전날 기온 예보 (℃, forecast_api 에 넣은 값). 예보를 못 받았으면 None.
    # 시나리오 생성기 v4 가중치 확률의 기온 무게에 쓴다
    temperature_c: list[float] | None = None


class ScenarioRequest(BaseModel):
    """None 인 필드는 dispatch_api 가 config/stochastic.yaml 의 scenario_generator 값으로 채운다."""

    # v4: 예측 + u x 90% 구간 반폭, 확률은 과거 오차 분포 / v3: 수요 ±단계, 균등 확률
    generator: ScenarioGenerator | None = None
    # v3 만: 수요를 ±demand_step_pct x k (k = 1..demand_steps) 로 흔든다 → 2 x demand_steps 개
    demand_steps: int | None = Field(None, ge=1, le=25)
    demand_step_pct: float | None = Field(None, gt=0, lt=100)
    # None 이면 forecast_api 예측, 실패하면 config 의 base_profile
    base: ScenarioProfile | None = None


class ScenarioDetail(Scenario):
    label: str                 # 예: "수요 +4%"
    peak_net_load_mw: float    # 순부하 = 수요 - 태양광 - 풍력
    demand_dev_pct: float      # 기준 예측 대비 일간 에너지 편차
    solar_dev_pct: float
    wind_dev_pct: float


class ScenarioCheck(CheckItem):
    """시나리오 생성 검증 1건. 공용 CheckItem 과 모양이 같다 (이름은 호환 유지)."""


class ScenarioSetResponse(BaseModel):
    horizon_h: int
    generator: ScenarioGenerator      # 실제로 쓴 생성기 (v4 를 요청해도 폴백하면 v3)
    generator_note: str | None = None  # 폴백·경고 (여러 개면 "; " 로 잇는다)
    # v4 확률 방식: "weighted" (계획일과 비슷한 날일수록 크게) / "uniform". v3 면 None
    v4_probability: str | None = None
    n_eff: float | None = None  # v4 weighted 의 유효 표본 수 (Σw)²/Σw²
    base: ScenarioProfile
    scenarios: list[ScenarioDetail]   # 수요가 낮은 쪽부터
    checks: list[ScenarioCheck]


class StochasticRequest(BaseModel):
    """None 인 숫자 필드는 dispatch_api 가 config/stochastic.yaml 값으로 채운다
    (generator·demand_steps·demand_step_pct 는 scenario_generator, 나머지는 request_defaults)."""

    # 계획 시작 시각. dispatch_api 가 forecast_api 예측으로 시나리오를 만들면 예측 구간의
    # 시작 시각을 쓰고 이 값은 무시한다. 그 밖에 None 이면 오늘 0시 (KST).
    start: datetime | None = None
    horizon_h: int | None = None  # 아직 쓰지 않는다. 시나리오 배열 길이가 계획 길이다
    # scenarios 를 직접 주거나, 비우면 dispatch_api 가 시나리오 생성기(기본 v4)로 만든다.
    scenarios: list[Scenario] | None = None
    generator: ScenarioGenerator | None = None
    demand_steps: int | None = Field(None, ge=1, le=25)
    demand_step_pct: float | None = Field(None, gt=0, lt=100)
    # 시나리오 생성용 기준 예측. None 이면 forecast_api, 실패하면 config 의 base_profile
    base: ScenarioProfile | None = None
    compute_ws: bool = False  # True 면 WS·EVPI 도 계산 (시나리오 수만큼 더 풀어 느려짐)
    generator_ids: list[str] | None = None  # None 이면 generators.yaml 전체
    use_ess: bool = True  # 현재 무시한다: Two-Stage 2단계에 ESS 가 없다 (formulation.md 8.6)
    reserve_ratio: float | None = None
    reserve_mw: float | None = None  # 1단계 고정 예비력 (MW). 예비율 요건에 더해진다
    shed_penalty_won_per_mwh: float | None = None  # K (VoLL). 값과 출처는 config/stochastic.yaml
    include_scenario_hours: bool = False  # True 면 시나리오별 시간 요약까지 반환 (응답 커짐)
    solver: SolverOptions | None = None


class ScenarioResult(BaseModel):
    """1단계 해를 고정했을 때 시나리오 하나의 2단계 결과."""

    scenario_id: str
    probability: float
    cost: CostBreakdown
    shed_mwh: float
    rt_adjust_mwh: float  # 기대 출력 대비 이 시나리오 출력의 편차 |P_s - E[P]| 합
    hours: list[HourSummary] | None = None


class VssReport(BaseModel):
    """VSS = EEV - RP. 기준은 vss_pct >= 3."""

    rp_won: float                   # Recourse Problem: Stochastic 해의 기대비용
    ev_won: float                   # Expected Value 문제(평균 시나리오 1개) 목적값
    eev_won: float                  # EV 1단계 해 고정 후 전 시나리오 2단계 기대비용
    vss_won: float
    vss_pct: float                  # vss_won / eev_won * 100
    ws_won: float | None = None     # Wait-and-See (선택)
    evpi_won: float | None = None   # rp - ws (선택)
    target_met: bool


class StochasticResponse(BaseModel):
    status: SolveStatus
    solve_time_s: float
    start: datetime
    horizon_h: int
    n_scenarios: int
    first_stage: list[UnitHour]           # 시나리오 공통: 기동계획 + Day-ahead 출력
    expected_cost: CostBreakdown          # 확률 가중 기대비용 (= RP)
    expected_hours: list[HourSummary]     # 확률 가중 평균 수급
    scenarios: list[ScenarioResult]
    vss: VssReport
    # 시나리오의 기준 예측 출처: "forecast_api" / "config" (base_profile) /
    # "request" (요청이 scenarios 나 base 를 줌)
    base_source: str | None = None
    # 시나리오 생성기: "v4" / "v3" (v4 를 못 써 폴백했을 때도) / "request" (요청이 scenarios 를 줌)
    scenario_generator: str | None = None
    scenario_probability: str | None = None  # v4 확률 방식 (ScenarioSetResponse.v4_probability)
    scenario_n_eff: float | None = None      # v4 weighted 의 유효 표본 수


class StochasticLatest(BaseModel):
    """GET /dispatch/stochastic/latest. 서버가 미리 계산해 둔 마지막 Two-Stage 결과.

    state: pending(아직 시작 전) / running(계산 중, 이전 결과가 있으면 result 에 남아 있다)
           / done / error / disabled
    """

    state: Literal["pending", "running", "done", "error", "disabled"]
    computed_at: datetime | None = None
    n_scenarios: int
    reserve_ratio: float
    reserve_mw: float
    shed_penalty_won_per_mwh: float
    time_limit_s: float | None  # None 이면 제한 없음
    mip_gap: float
    result: StochasticResponse | None = None
    error: str | None = None


class StochasticMixLatest(BaseModel):
    """GET /dispatch/stochastic/mix/latest. 서버가 계획일마다 계산해 둔 발전원 조합 15개 VSS.

    result 는 dispatch_api vss_mix_compute.measure_base 의 dict (대시보드 Two-Stage 탭이 읽는 모양,
    docs/api_spec.md). state 는 StochasticLatest 와 같다 (running·error 여도 이전 result 는 남는다).
    """

    state: Literal["pending", "running", "done", "error", "disabled"]
    computed_at: datetime | None = None
    plan_day: str | None = None  # result 의 계획일 (YYYY-MM-DD)
    result: dict | None = None
    error: str | None = None


# --- POST /api/v1/dispatch/milp -------------------------------------------------
# 정식화는 docs/formulation.md 4장, 예시 JSON 은 docs/api_spec.md.


class MilpRequest(BaseModel):
    """모든 필드에 기본값이 있어 `{}` 만 보내도 된다.

    수요는 세 경로로 들어온다.
      - `net_demand_mw` 를 주면 그 값을 쓴다 (시나리오 재실행 등)
      - 비우면 `demand_source` 를 따른다
        - forecast (기본): forecast_api 의 Day-ahead 예측 (수요 - 태양광 - 풍력 - 기저 신재생).
          horizon_h 는 예측 길이(24)와 같아야 한다. 예측을 받을 수 없으면 data 로 대신하고
          notes 에 남긴다
        - data: 수집 데이터의 **최신 연속 구간** horizon_h 시간
    """

    horizon_h: int = Field(24, ge=1, le=168)
    demand_source: Literal["forecast", "data"] = "forecast"  # net_demand_mw 를 주면 무시
    net_demand_mw: list[float] | None = None   # 순수요 = 수요 - (태양광+풍력+신재생)
    start: datetime | None = None              # net_demand_mw 의 첫 시각 (없으면 데이터 기준)
    reserve_ratio: float | None = Field(None, ge=0, le=1)      # None 이면 settings.yaml
    storage_rate_pct: float | None = Field(None, ge=0, le=100)  # None 이면 dam_status 최신값
    p_init_mw: dict[str, float] | None = None  # 유닛별 직전 출력. 없으면 t=0 램프 제약 생략
    unit_ids: list[str] | None = None          # None 이면 generators.yaml 전체
    allow_load_shedding: bool = False          # [모델링 선택] 과제 필수 아님
    shed_penalty_won_per_mwh: float | None = None
    use_ess: bool = True                       # false 면 ESS 없이 푼다 (전/후 비교용)
    ess_mode: Literal["cost", "peak_shaving", "combined"] | None = None  # None 이면 ess.yaml
    ess_peak_target_pct: float | None = Field(None, ge=0, lt=100)  # peak_shaving 목표
    carbon_cap_ton: float | None = Field(None, ge=0, allow_inf_nan=False)
    carbon_accounting: Literal["configured", "lifecycle"] = "configured"
    # 기본 계획(비용 최소)은 그대로 두고 탄소 감축 계획을 같은 응답에 덧붙인다.
    include_carbon_reduction: bool = True
    # None 이면 config/carbon.yaml 의 reduction.default_target_pct (기본 5%)
    carbon_reduction_target_pct: float | None = Field(None, gt=0, lt=100, allow_inf_nan=False)
    include_baseline: bool = True              # Rule-based 비교와 절감률을 같이 계산
    include_units: bool = True                 # 유닛 x 시간 급전값 (응답이 커진다)
    solver: SolverOptions | None = None


class ModelSizeOut(BaseModel):
    """문제 크기와 소요 시간. 10초 KPI 를 응답에서 바로 확인한다."""

    n_variables: int
    n_binaries: int
    n_constraints: int
    build_time_s: float
    solve_time_s: float
    total_time_s: float


class MeritOrderEntry(BaseModel):
    """발전원별 급전 순위와 투입량. Merit Order Stack 시각화용."""

    rank: int
    fuel: str
    fuel_cost_krw_per_mwh: float
    capacity_mw: float
    energy_mwh: float
    unit_hours_on: float
    n_units: float
    co2_ton: float


class CarbonSummary(BaseModel):
    accounting_basis: str = "configured_generator_factors"
    factor_unit: str = "tCO2/MWh"
    cap_ton: float | None = None
    cap_slack_ton: float | None = None
    cap_binding: bool | None = None
    valid: bool = True
    total_ton: float
    hourly_ton: list[float]
    by_fuel_ton: dict[str, float]
    intensity_ton_per_mwh: float


class BaselineComparison(BaseModel):
    """Rule-based baseline 과의 비교. KPI 기준 cost_reduction_pct >= 10."""

    method: str
    rules: list[str]
    total_cost_won: float
    fuel_won: float
    startup_won: float
    carbon_total_ton: float
    peak_mw: float
    cost_reduction_pct: float
    target_met: bool
    constraints: list[CheckItem]


class EssSummary(BaseModel):
    """ESS 사양·운전 계획·피크 저감 효과. 대시보드의 ESS 현황 패널이 이걸 본다."""

    mode: str                      # cost | peak_shaving | combined
    power_charge_mw: float
    power_discharge_mw: float
    capacity_mwh: float
    round_trip_efficiency: float
    soc_min_mwh: float
    soc_max_mwh: float
    soc_init_mwh: float

    charge_mw: list[float]         # 시간대별 충전 출력
    discharge_mw: list[float]      # 시간대별 방전 출력
    soc_mwh: list[float]           # 시간대별 저장 에너지
    soc_pct: list[float]           # 같은 값을 용량 대비 %로

    energy_charged_mwh: float
    energy_discharged_mwh: float
    loss_mwh: float                # 왕복효율 손실
    cycles: float                  # 사용 가능 에너지 기준 등가 사이클

    peak_before_mw: float          # ESS 미적용 순수요 피크
    peak_after_mw: float           # ESS 적용 후 발전기 부하 피크
    peak_reduction_pct: float       # (전 - 후) / 전 x 100
    peak_target_pct: float          # 기준 (기본 5%)
    target_met: bool


class CarbonUnitChange(BaseModel):
    """감축 계획에서 유닛의 운전이 어떻게 바뀌었는지 (기준 = 비용 최소 계획)."""

    unit_id: str
    fuel: str
    energy_mwh: float
    energy_delta_mwh: float
    on_hours: int
    on_hours_delta: int
    startups: int
    startups_delta: int


class CarbonReduction(BaseModel):
    """같은 입력에서 배출 상한을 걸고 다시 푼 계획. 기본 계획을 대체하지 않는다.

    과제 정량 기준에 탄소 항목은 없으므로(VPP_PROJECT_CONTEXT.md 4장) 응답의 주
    계획과 비용 절감률 KPI 는 비용 최소 해를 유지하고, 이 블록만 감축 계획을 담는다.
    """

    target_pct: float                   # 기준 계획 대비 목표 감축률
    cap_ton: float                      # 적용한 배출 상한
    status: SolveStatus
    valid: bool                         # 해가 있고 제약 재검증을 모두 통과했는지
    optimal: bool
    achieved: bool                      # 목표 감축률을 실제로 달성했는지
    accounting_basis: str
    factor_unit: str

    reference_ton: float                # 비용 최소 계획의 배출량
    plan_ton: float | None = None
    reduction_pct: float | None = None
    max_reduction_pct: float | None = None   # 목표 미달 시 현재 조건의 최대 감축률

    reference_cost_won: float           # 비용 최소 계획의 운영비 (연료비 + 기동비)
    plan_cost_won: float | None = None
    cost_increase_pct: float | None = None
    cost_reduction_pct: float | None = None  # 감축 계획의 Rule-based 대비 절감률
    abatement_cost_krw_per_ton: float | None = None   # 1 tCO2 감축 비용

    hourly_ton: list[float] = Field(default_factory=list)
    by_fuel_ton: dict[str, float] = Field(default_factory=dict)
    by_fuel_delta_mwh: dict[str, float] = Field(default_factory=dict)
    by_fuel_delta_ton: dict[str, float] = Field(default_factory=dict)
    unit_changes: list[CarbonUnitChange] = Field(default_factory=list)

    ess: EssSummary | None = None
    checks: list[CheckItem] = Field(default_factory=list)
    elapsed_s: float
    notes: list[str] = Field(default_factory=list)


class MilpResponse(BaseModel):
    status: SolveStatus
    method: str = "milp"
    horizon_h: int
    timestamps: list[datetime]
    model_size: ModelSizeOut
    cost: CostBreakdown
    hours: list[HourSummary]
    units: list[UnitHour] | None = None
    merit_order: list[MeritOrderEntry]
    carbon: CarbonSummary
    # 탄소 감축 계획 (기본 ON). 해가 없거나 분석을 생략하면 null — notes 에 이유를 남긴다
    carbon_reduction: CarbonReduction | None = None
    ess: EssSummary | None = None         # use_ess: false 면 null
    constraints: list[CheckItem]          # 필수 제약 위반 검사 (해를 다시 검증한 결과)
    baseline: BaselineComparison | None = None
    reserve_ratio: float
    hydro_factor: float                   # 수력 상한에 곱한 계수 (1.0 = 제한 없음)
    # 실제로 쓴 수요: request(직접 준 값) / forecast(forecast_api 예측) / data(수집 실측)
    demand_source: Literal["request", "forecast", "data"] = "data"
    notes: list[str]                      # 모델링 선택·가정·경고


class ParetoRequest(MilpRequest):
    """동일 입력의 비용·탄소 비교. 조건 검증은 service 계층에서 수행한다."""

    carbon_accounting: Literal["configured", "lifecycle"] = "lifecycle"
    points: int | None = Field(None, ge=2, le=20)
    total_time_limit_s: float | None = Field(None, gt=0, le=120, allow_inf_nan=False)
    reduction_targets_pct: list[float] = Field(default_factory=list, max_length=10)
    include_units: bool = False
    # 감축 점은 reduction_targets_pct 로 지정한다. 기본 MILP 의 감축 블록은 쓰지 않는다
    include_carbon_reduction: Literal[False] = False


class CarbonUnitOperation(BaseModel):
    unit_id: str
    fuel: str
    energy_mwh: float
    on_hours: int
    startups: int
    p_mw: list[float]


class ParetoPoint(BaseModel):
    label: str
    status: SolveStatus
    valid: bool
    optimal: bool
    cap_ton: float | None = None
    carbon_ton: float | None = None
    operating_cost_krw: float | None = None
    reduction_pct: float | None = None
    cost_increase_pct: float | None = None
    fuel_energy_mwh: dict[str, float] = Field(default_factory=dict)
    operations: list[CarbonUnitOperation] = Field(default_factory=list)
    ess: EssSummary | None = None
    checks: list[CheckItem] = Field(default_factory=list)
    elapsed_s: float
    notes: list[str] = Field(default_factory=list)


class ParetoResponse(BaseModel):
    state: Literal["complete", "partial", "infeasible", "error"]
    timestamps: list[datetime]
    accounting_basis: str
    factor_unit: str
    factors: dict[str, float]
    reference: ParetoPoint | None = None
    minimum: ParetoPoint | None = None
    maximum_reduction_pct: float | None = None
    points: list[ParetoPoint] = Field(default_factory=list)
    frontier: list[ParetoPoint] = Field(default_factory=list)
    elapsed_s: float
    notes: list[str] = Field(default_factory=list)
