"""dispatch_api — 급전 최적화 API (:8002).

라우트
    GET  /health
    POST /api/v1/scenarios      불확실성 시나리오 생성 (formulation.md 7절, 기준 = forecast_api)
    POST /api/v1/dispatch/milp  UC + 경제급전 MILP (formulation.md 4장)
    POST /api/v1/dispatch/stochastic         Two-Stage + VSS (formulation.md 8~9절)
    GET  /api/v1/dispatch/stochastic/latest  대시보드용 미리 계산 결과 (precompute.py)
    GET  /api/v1/dispatch/stochastic/mix/latest  발전원 조합별 VSS (대시보드 Two-Stage 탭)
    GET  /api/v1/dispatch/base   MILP·VSS 가 쓰는 기준 예측 (대시보드 통합 관제의 태양광·풍력)

ESS·탄소 전후 비교·위기 시나리오는 추후 추가한다.
route 는 검증·호출·직렬화만 한다. 로직은 service.py 와 그 아래 모듈에 있다.
"""

import logging
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from forecast_client import ForecastUnavailableError, cached_latest_base, resolve_base

import precompute
import service
import stochastic
from loaders.config_loader import ConfigError
from loaders.data_loader import DataError
from milp import SolverUnavailableError
from precompute import today_start
from scenarios import generate
from shared.constants import API_PREFIX
from shared.schemas import (
    MilpRequest,
    MilpResponse,
    ParetoRequest,
    ParetoResponse,
    ScenarioProfile,
    ScenarioRequest,
    ScenarioSetResponse,
    SolverOptions,
    StochasticLatest,
    StochasticMixLatest,
    StochasticRequest,
    StochasticResponse,
)
from units import load_units

logging.basicConfig(level=logging.INFO)

# config/stochastic.yaml 이 없으면 scenarios 를 불러올 때 이미 FileNotFoundError 로 멈춘다.
# 숫자 파라미터를 코드 기본값으로 대신하지 않는다 (CLAUDE.md 규칙 1·3).
_PRECOMPUTE = precompute.LatestStore(precompute.load_config())
_MIX = precompute.MixStore(_PRECOMPUTE.cfg)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """서버가 뜰 때 VSS 미리 계산 스레드를 띄우고, 내려갈 때 멈춘다."""
    stop = threading.Event()
    precompute.start_background(_PRECOMPUTE, stop, _MIX)
    yield
    stop.set()


app = FastAPI(title="VPP Dispatch API", version="0.2.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(f"{API_PREFIX}/scenarios", response_model=ScenarioSetResponse)
def create_scenarios(req: ScenarioRequest) -> ScenarioSetResponse:
    """수요·태양광·풍력 불확실성 시나리오를 만들어 확률과 함께 돌려준다.

    base 를 비우면 forecast_api 예측을 기준으로 쓴다 (실패하면 config 의 base_profile).
    """
    if req.base is None:
        req = req.model_copy(update={"base": resolve_base()})
    try:
        return generate(req)
    except ValueError as e:  # v4 확률표에 빈 칸 (시나리오가 칸 수보다 적어진다)
        raise HTTPException(422, str(e)) from e


@app.post(f"{API_PREFIX}/dispatch/milp", response_model=MilpResponse)
def dispatch_milp(req: MilpRequest) -> MilpResponse:
    """UC 포함 경제급전 MILP 를 풀어 시간대별 급전 계획을 돌려준다.

    HTTP 상태는 "요청·환경이 정상이었는지"를, 응답의 `status` 는 "최적화가 어떻게
    끝났는지"를 나타낸다. infeasible 은 최적화의 정상적인 결과이므로 200 으로
    돌려주고, 원인 진단은 `notes` 와 `constraints` 에 담는다.
    """
    try:
        return service.run_milp(req)
    except DataError as exc:            # 입력 시계열이 모자라거나 모양이 틀렸다
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConfigError as exc:          # config 파일이 규칙을 어겼다
        raise HTTPException(status_code=500, detail=f"config 오류: {exc}") from exc
    except SolverUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post(f"{API_PREFIX}/dispatch/stochastic", response_model=StochasticResponse)
def dispatch_stochastic(req: StochasticRequest) -> StochasticResponse:
    """Two-Stage Stochastic 급전 계획과 VSS(= EEV - RP)를 돌려준다.

    scenarios·base 를 모두 비우면 forecast_api 예측으로 시나리오를 만들고, 계획 시작 시각은
    예측 구간의 시작 시각이 된다 (req.start 무시). forecast_api 를 쓸 수 없으면 config 의
    base_profile 로 만들고 시작 시각은 req.start, 그것도 없으면 오늘 0시 (KST).
    """
    start = req.start or today_start()
    scenarios = req.scenarios
    base_source = generator = "request"
    probability = neff = None
    if scenarios is None:
        base = req.base or resolve_base()
        if req.base is None:
            base_source = base.source or "config"
            if base.start is not None:
                start = base.start
        # 비운 generator·demand_steps·demand_step_pct 는 generate 가 config 값으로 채운다
        try:
            gen = generate(ScenarioRequest(
                generator=req.generator, demand_steps=req.demand_steps,
                demand_step_pct=req.demand_step_pct, base=base,
            ))
        except ValueError as e:  # v4 확률표에 빈 칸
            raise HTTPException(422, str(e)) from e
        scenarios, generator = gen.scenarios, gen.generator
        probability, neff = gen.v4_probability, gen.n_eff
    if len({len(s.demand_mw) for s in scenarios}) != 1:
        raise HTTPException(422, "시나리오 길이가 서로 다르다")
    d = stochastic.load_request_defaults()
    try:
        units = load_units(ids=req.generator_ids)
        result = stochastic.run(
            units,
            scenarios,
            stochastic.load_params(),
            start=start,
            reserve_ratio=d.reserve_ratio if req.reserve_ratio is None else req.reserve_ratio,
            reserve_mw=d.reserve_mw if req.reserve_mw is None else req.reserve_mw,
            shed_penalty=(
                d.shed_penalty_won_per_mwh
                if req.shed_penalty_won_per_mwh is None
                else req.shed_penalty_won_per_mwh
            ),
            opts=req.solver or SolverOptions(time_limit_s=d.time_limit_s, mip_gap=d.mip_gap),
            compute_ws=req.compute_ws,
            include_scenario_hours=req.include_scenario_hours,
        )
    except (KeyError, ValueError) as e:
        raise HTTPException(422, str(e)) from e
    except RuntimeError as e:
        raise HTTPException(500, str(e)) from e
    return result.model_copy(update={"base_source": base_source, "scenario_generator": generator,
                                     "scenario_probability": probability,
                                     "scenario_n_eff": neff})


@app.get(f"{API_PREFIX}/dispatch/stochastic/latest", response_model=StochasticLatest)
def dispatch_stochastic_latest() -> StochasticLatest:
    """서버가 미리 계산해 둔 마지막 Two-Stage 결과 (대시보드 VSS 타일용). 계산 조건 포함."""
    return _PRECOMPUTE.snapshot()


@app.post(f"{API_PREFIX}/dispatch/pareto", response_model=ParetoResponse)
def dispatch_pareto(req: ParetoRequest) -> ParetoResponse:
    """같은 입력에서 비용 최소 기준과 탄소 감축 계획을 비교한다."""
    try:
        return service.run_pareto(req)
    except DataError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConfigError as exc:
        raise HTTPException(status_code=500, detail=f"config 오류: {exc}") from exc
    except SolverUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get(f"{API_PREFIX}/dispatch/stochastic/mix/latest", response_model=StochasticMixLatest)
def dispatch_stochastic_mix_latest() -> StochasticMixLatest:
    """서버가 계획일마다 계산해 둔 발전원 조합 15개 VSS (대시보드 Two-Stage 탭용)."""
    return _MIX.snapshot()


@app.get(f"{API_PREFIX}/dispatch/base", response_model=ScenarioProfile)
def dispatch_base() -> ScenarioProfile:
    """MILP (demand_source=forecast) 와 VSS 가 쓰는 기준 예측 (수요·태양광·풍력, 계획일 24h).

    대시보드가 계획과 같은 태양광·풍력을 보여 주게 한다. forecast_api 를 못 쓰면 503
    (MILP 도 이때 예측 기준으로 풀지 못한다).
    """
    try:
        return cached_latest_base()
    except ForecastUnavailableError as e:
        raise HTTPException(503, str(e)) from e
