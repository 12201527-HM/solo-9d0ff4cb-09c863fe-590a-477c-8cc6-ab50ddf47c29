"""端口台账 HTTP 路由。

所有写操作（初始化、巡检提交）在存储层同一把锁与单事务内完成，
并发提交按同一套成组规则串行处理；查询接口只读取整组生效后的
已提交接线与版次快照。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from .models import (
    CurrentWiringResponse,
    InspectionSubmitRequest,
    InspectionSubmitResponse,
    LedgerInitRequest,
    LedgerInitResponse,
    RevisionListResponse,
    SubmissionDetailResponse,
    SubmissionListResponse,
    TopologyResponse,
)
from .store import LedgerError, LedgerStore, get_store

router = APIRouter(prefix="/ledger", tags=["端口台账"])


def _store() -> LedgerStore:
    return get_store()


@router.post(
    "/init",
    response_model=LedgerInitResponse,
    summary="登记设备端口与初始连线，生成台账版次 1",
)
def init_ledger(req: LedgerInitRequest, store: LedgerStore = Depends(_store)) -> dict:
    try:
        return store.initialize(req)
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get(
    "/revisions",
    response_model=RevisionListResponse,
    summary="查询台账版次列表与当前最新版次",
)
def list_revisions(store: LedgerStore = Depends(_store)) -> dict:
    try:
        return store.list_revisions()
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get(
    "/revisions/{revision}",
    response_model=CurrentWiringResponse,
    summary="查询指定版次的接线快照与空口端口",
)
def revision_detail(revision: int, store: LedgerStore = Depends(_store)) -> dict:
    try:
        return store.get_revision_detail(revision)
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get(
    "/wiring",
    response_model=CurrentWiringResponse,
    summary="查询当前生效接线（仅整组生效后的接线）",
)
def current_wiring(store: LedgerStore = Depends(_store)) -> dict:
    try:
        return store.current_wiring()
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get(
    "/topology",
    response_model=TopologyResponse,
    summary="供路由预检使用的设备链路端点",
)
def topology(store: LedgerStore = Depends(_store)) -> dict:
    try:
        return store.topology()
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.post(
    "/inspections",
    response_model=InspectionSubmitResponse,
    summary="按依据版次提交巡检结果，成组校验后整组生效或保留现行接线",
)
def submit_inspection(
    req: InspectionSubmitRequest, store: LedgerStore = Depends(_store)
) -> dict:
    try:
        return store.submit_inspection(req)
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@router.get(
    "/inspections",
    response_model=SubmissionListResponse,
    summary="查询历次巡检提交记录",
)
def list_submissions(store: LedgerStore = Depends(_store)) -> dict:
    return store.list_submissions()


@router.get(
    "/inspections/{submission_id}",
    response_model=SubmissionDetailResponse,
    summary="查询单次巡检提交的上报明细与分组结论",
)
def submission_detail(submission_id: int, store: LedgerStore = Depends(_store)) -> dict:
    try:
        return store.get_submission(submission_id)
    except LedgerError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
