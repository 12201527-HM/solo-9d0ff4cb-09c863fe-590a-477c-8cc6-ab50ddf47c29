"""FastAPI 入口：链路代价分批调整离线预检 + 机房端口台账。"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.responses import RedirectResponse

from .core import collect_nodes, is_connected, run_precheck
from .ledger.routes import router as ledger_router
from .models import PrecheckRequest, PrecheckResponse

app = FastAPI(
    title="链路代价分批调整离线预检 / 端口台账",
    version="2.0.0",
    description=(
        "提交连通路由拓扑、每条双向链路的新旧正整数代价、目标路由器与覆盖所有"
        "路由器的分批计划，逐批判断错峰切换过程中是否可能出现转发环路。"
        "等价最短路径的所有下一跳均视为可能被选中。\n\n"
        "另提供机房端口台账：登记设备端口与初始连线，按版次提交巡检结果，"
        "旧连线与本次上报相互牵连的端口成组校验、整组生效，支持当前接线、"
        "历史版次与路由预检设备链路端点查询。"
    ),
)

app.include_router(ledger_router)


@app.get("/", include_in_schema=False)
def root() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/precheck", response_model=PrecheckResponse, summary="提交分批计划并执行环路预检")
def precheck(req: PrecheckRequest) -> PrecheckResponse:
    nodes = collect_nodes(req.links)
    if not is_connected(nodes, req.links, req.target):
        # 连通性在模型层之后二次确认（模型已保证端点一致，这里防御孤立分量）
        raise HTTPException(status_code=422, detail="拓扑必须连通，且目标路由器可达所有设备")

    result = run_precheck(nodes, req.links, req.target, req.batches)
    danger = result["dangerous"]
    return PrecheckResponse(
        status="danger" if danger else "pass",
        target=req.target,
        batches_total=len(req.batches),
        batches_checked=result["batches_checked"],
        old_next_hops=result["old_nh"],
        new_next_hops=result["new_nh"],
        danger=danger,
    )
