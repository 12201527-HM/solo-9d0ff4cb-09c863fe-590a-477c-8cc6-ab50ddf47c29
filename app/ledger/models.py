"""端口台账的请求 / 响应模型与输入校验。

接线统一用 ``(device, port)`` 二元组描述一个物理端口：

- 初始连线、巡检上报均为无向语义，同一条跳线两端各自登记一次；
- ``peer = null`` 表示空口；
- 一条已登记的连线在两个端口上必须互相指向对方（互报）。
"""

from __future__ import annotations

from pydantic import BaseModel, Field, model_validator


class Endpoint(BaseModel):
    """物理端口：设备标识 + 端口标识。"""

    device: str = Field(..., min_length=1, description="设备标识")
    port: str = Field(..., min_length=1, description="端口标识")

    def tuple(self) -> tuple[str, str]:
        return (self.device, self.port)


class InitialLink(BaseModel):
    """初始登记的一条跳线（无向，两端必须是已登记端口）。"""

    a: Endpoint = Field(..., description="跳线 A 端")
    b: Endpoint = Field(..., description="跳线 B 端")


class DeviceSpec(BaseModel):
    """设备及其端口清单。"""

    device: str = Field(..., min_length=1, description="设备标识")
    ports: list[str] = Field(..., min_length=1, description="该设备的物理端口标识列表")


class LedgerInitRequest(BaseModel):
    """台账初始化：登记设备端口与版次 1 的初始连线。"""

    devices: list[DeviceSpec] = Field(..., min_length=1, description="设备及其端口清单")
    initial_links: list[InitialLink] = Field(
        default_factory=list, description="版次 1 的初始跳线，未出现在连线中的端口按空口登记"
    )
    note: str | None = Field(None, description="初始化备注（可选）")

    @model_validator(mode="after")
    def _validate(self) -> "LedgerInitRequest":
        known: set[tuple[str, str]] = set()
        for spec in self.devices:
            if len(spec.ports) != len(set(spec.ports)):
                raise ValueError(f"设备 {spec.device} 的端口清单存在重复：{spec.ports}")
            for p in spec.ports:
                key = (spec.device, p)
                if key in known:
                    raise ValueError(f"端口 {spec.device}:{p} 重复登记")
                known.add(key)

        seen_edges: set[frozenset[tuple[str, str]]] = set()
        for lk in self.initial_links:
            if lk.a.tuple() == lk.b.tuple():
                raise ValueError("不允许端口自环跳线")
            for ep in (lk.a, lk.b):
                if ep.tuple() not in known:
                    raise ValueError(f"初始连线引用了未登记端口：{ep.device}:{ep.port}")
            edge = frozenset((lk.a.tuple(), lk.b.tuple()))
            if edge in seen_edges:
                raise ValueError(
                    f"初始连线重复：{lk.a.device}:{lk.a.port} <-> {lk.b.device}:{lk.b.port}"
                )
            seen_edges.add(edge)

        # 一个端口初始至多承载一条跳线
        used: set[tuple[str, str]] = set()
        for lk in self.initial_links:
            for ep in (lk.a, lk.b):
                if ep.tuple() in used:
                    raise ValueError(f"端口 {ep.device}:{ep.port} 在初始连线中出现多次")
                used.add(ep.tuple())
        return self


class PortView(BaseModel):
    device: str
    port: str
    peer: Endpoint | None = Field(None, description="当前对端；null 为空口")
    last_changed_revision: int = Field(..., description="该端口最近一次改接生效的版次")


class LedgerInitResponse(BaseModel):
    revision: int = Field(..., description="初始化生成的版次（恒为 1）")
    device_count: int
    port_count: int
    link_count: int
    ports: list[PortView]


class RevisionItem(BaseModel):
    revision: int
    kind: str = Field(..., description="init / inspection")
    created_at: str
    note: str | None = None
    link_count: int = Field(..., description="该版生效后的跳线条数")


class RevisionListResponse(BaseModel):
    current_revision: int
    revisions: list[RevisionItem]


class PortObservation(BaseModel):
    """巡检中对单个端口核实结果的上报。"""

    device: str = Field(..., min_length=1)
    port: str = Field(..., min_length=1)
    peer: Endpoint | None = Field(
        ..., description="核实到的对端端口；null 表示核实为空口"
    )


class InspectionSubmitRequest(BaseModel):
    """巡检提交：基于某一台账版次，对查过的端口逐一上报对端或空口。"""

    base_revision: int = Field(..., ge=1, description="本次巡检所依据的台账版次")
    observations: list[PortObservation] = Field(
        ..., min_length=1, description="本次查过的端口上报，每个端口至多一条"
    )
    note: str | None = Field(None, description="巡检备注（可选）")

    @model_validator(mode="after")
    def _validate(self) -> "InspectionSubmitRequest":
        seen: set[tuple[str, str]] = set()
        for obs in self.observations:
            key = (obs.device, obs.port)
            if key in seen:
                raise ValueError(f"端口 {obs.device}:{obs.port} 重复上报")
            seen.add(key)
            if obs.peer is not None and obs.peer.tuple() == key:
                raise ValueError(f"端口 {obs.device}:{obs.port} 不能与自身相连")
        return self


class GroupDetail(BaseModel):
    group_id: int
    status: str = Field(..., description="applied 生效 / rejected 未通过保留现行接线 / confirmed 核对无误无变化")
    ports: list[str] = Field(..., description="组内端口，格式 device:port，按字典序")
    pending: list[str] = Field(
        default_factory=list, description="待补查端口（未查、对端未回报或双方上报不一致）"
    )
    rewired: list[str] = Field(
        default_factory=list, description="自依据版次起已改接的端口"
    )


class InspectionSubmitResponse(BaseModel):
    accepted: bool = Field(..., description="是否所有组均合格")
    base_revision: int
    new_revision: int | None = Field(
        None, description="本次生效产生的新版次；无任何接线变化时为 null"
    )
    current_revision: int = Field(..., description="处理完成后的当前最新版次")
    groups: list[GroupDetail]
    applied_groups: int
    rejected_groups: int
    confirmed_groups: int
    submission_id: int


class CurrentWiringResponse(BaseModel):
    revision: int = Field(..., description="当前接线对应的版次")
    links: list[dict] = Field(
        ..., description="当前生效的跳线，每条两端互指；仅包含整组生效后的接线"
    )
    open_ports: list[str] = Field(..., description="当前空口端口（device:port）")


class TopologyLink(BaseModel):
    a: Endpoint
    b: Endpoint


class TopologyResponse(BaseModel):
    """供路由预检使用的设备链路端点（只含已生效接线，不含任何未通过组的暂态）。"""

    revision: int
    links: list[TopologyLink]
    devices: list[str] = Field(..., description="全部已登记设备，按字典序")
    duplicate_device_pairs: list[list[str]] = Field(
        default_factory=list,
        description="同一对设备间存在多条并行链路的设备对（路由预检需注意）",
    )


class SubmissionSummary(BaseModel):
    submission_id: int
    base_revision: int
    new_revision: int | None
    current_revision: int
    accepted: bool
    note: str | None
    created_at: str


class SubmissionListResponse(BaseModel):
    submissions: list[SubmissionSummary]


class SubmissionDetailResponse(SubmissionSummary):
    observations: list[PortObservation]
    groups: list[GroupDetail]
