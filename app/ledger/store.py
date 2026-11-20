"""端口台账持久化与业务规则。

存储
----
SQLite 单文件（路径由环境变量 ``LEDGER_DB_PATH`` 覆盖，默认
``./data/ledger.db``），启用 WAL。初始化与巡检提交在同一把进程内锁
+ 单事务中完成，保证并发提交串行化，且查询永远只能读到整组生效后的
已提交接线。

版次语义
--------
- 初始化生成版次 1，写入初始连线（未登记连线的端口为空口）。
- 每次巡检提交依据 ``base_revision`` 对该版旧连线与本次上报做并集
  连通分量分组；组内每个端口都填了空口或与对端互报，且自该版起
  从未改接，整组才生效。
- 仅当至少一个合格组带来实际接线变化时才生成新版次，接线快照逐版
  保留，因此重启后仍可按任意旧版次提交。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from datetime import datetime, timezone

from .models import (
    Endpoint,
    InspectionSubmitRequest,
    LedgerInitRequest,
    PortObservation,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    device TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS ports (
    device              TEXT NOT NULL,
    port                TEXT NOT NULL,
    peer_device         TEXT,
    peer_port           TEXT,
    last_changed_rev    INTEGER NOT NULL,
    PRIMARY KEY (device, port)
);
CREATE TABLE IF NOT EXISTS revisions (
    revision   INTEGER PRIMARY KEY,
    kind       TEXT NOT NULL,
    created_at TEXT NOT NULL,
    note       TEXT
);
CREATE TABLE IF NOT EXISTS wiring_snapshot (
    revision    INTEGER NOT NULL,
    device      TEXT NOT NULL,
    port        TEXT NOT NULL,
    peer_device TEXT,
    peer_port   TEXT,
    PRIMARY KEY (revision, device, port)
);
CREATE TABLE IF NOT EXISTS submissions (
    submission_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    base_revision    INTEGER NOT NULL,
    new_revision     INTEGER,
    current_revision INTEGER NOT NULL,
    accepted         INTEGER NOT NULL,
    note             TEXT,
    created_at       TEXT NOT NULL,
    payload_json     TEXT NOT NULL,
    groups_json      TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submission_ports (
    submission_id INTEGER NOT NULL,
    device        TEXT NOT NULL,
    port          TEXT NOT NULL,
    peer_device   TEXT,
    peer_port     TEXT,
    PRIMARY KEY (submission_id, device, port)
);
"""


class LedgerError(Exception):
    """台账业务错误，status_code 为建议的 HTTP 状态码。"""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _ep_str(ep: tuple[str, str]) -> str:
    return f"{ep[0]}:{ep[1]}"


def build_groups(
    base_wiring: dict[tuple[str, str], tuple[str, str] | None],
    observed: dict[tuple[str, str], tuple[str, str] | None],
) -> list[set[tuple[str, str]]]:
    """把旧连线与本次上报连线并集的连通分量作为"相互牵连"的组。

    组的顶点只覆盖本次巡检涉及的端口：

    - 每个上报端口都入组（含上报空口者）；
    - 上报端口在依据版次上的旧对端一并入组（旧连线两端相互牵连）；
    - 上报连线的对端也入组（新连线两端相互牵连）。

    未被本次巡检波及的端口不产生组，其现行接线自然保持不变。
    """
    vertices: set[tuple[str, str]] = set(observed)
    for p in observed:
        old_peer = base_wiring.get(p)
        if old_peer is not None:
            vertices.add(old_peer)
    adj: dict[tuple[str, str], set[tuple[str, str]]] = {p: set() for p in vertices}
    for p in vertices:
        old_peer = base_wiring.get(p)
        # 快照中的连线应双向互指，in 判断为防御性保护
        if old_peer is not None and old_peer in adj:
            adj[p].add(old_peer)
            adj[old_peer].add(p)
    for p, peer in observed.items():
        if peer is not None:
            adj.setdefault(p, set())
            adj.setdefault(peer, set())
            adj[p].add(peer)
            adj[peer].add(p)

    seen: set[tuple[str, str]] = set()
    groups: list[set[tuple[str, str]]] = []
    for start in sorted(adj):
        if start in seen:
            continue
        stack = [start]
        comp: set[tuple[str, str]] = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            comp.add(cur)
            stack.extend(adj[cur] - seen)
        groups.append(comp)
    return groups


class LedgerStore:
    """线程安全的 SQLite 台账存储。"""

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or os.environ.get(
            "LEDGER_DB_PATH", os.path.join("data", "ledger.db")
        )
        parent = os.path.dirname(os.path.abspath(self.db_path))
        os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------ 基础查询
    def is_initialized(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='current_revision'"
            ).fetchone()
            return row is not None

    def _current_revision(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='current_revision'"
        ).fetchone()
        if row is None:
            raise LedgerError(409, "台账尚未初始化，请先调用 POST /ledger/init")
        return int(row["value"])

    def _require_revision_exists(self, conn: sqlite3.Connection, revision: int) -> None:
        row = conn.execute(
            "SELECT 1 FROM revisions WHERE revision=?", (revision,)
        ).fetchone()
        if row is None:
            raise LedgerError(404, f"台账版次 {revision} 不存在")

    def _snapshot_wiring(
        self, conn: sqlite3.Connection, revision: int
    ) -> dict[tuple[str, str], tuple[str, str] | None]:
        rows = conn.execute(
            "SELECT device, port, peer_device, peer_port FROM wiring_snapshot WHERE revision=?",
            (revision,),
        ).fetchall()
        if not rows:
            raise LedgerError(404, f"台账版次 {revision} 不存在")
        wiring: dict[tuple[str, str], tuple[str, str] | None] = {}
        for r in rows:
            peer = (r["peer_device"], r["peer_port"]) if r["peer_device"] else None
            wiring[(r["device"], r["port"])] = peer
        return wiring

    def _all_ports(self, conn: sqlite3.Connection) -> set[tuple[str, str]]:
        rows = conn.execute("SELECT device, port FROM ports").fetchall()
        return {(r["device"], r["port"]) for r in rows}

    # ------------------------------------------------------------ 初始化
    def initialize(self, req: LedgerInitRequest) -> dict:
        with self._lock:
            conn = self._conn
            if conn.execute(
                "SELECT 1 FROM meta WHERE key='current_revision'"
            ).fetchone():
                raise LedgerError(409, "台账已初始化，不允许重复登记")
            now = _now()
            try:
                conn.execute("INSERT INTO revisions(revision, kind, created_at, note) VALUES (1,'init',?,?)",
                             (now, req.note))
                for spec in req.devices:
                    conn.execute("INSERT INTO devices(device) VALUES (?)", (spec.device,))
                    for p in spec.ports:
                        conn.execute(
                            "INSERT INTO ports(device, port, peer_device, peer_port, last_changed_rev)"
                            " VALUES (?,?,NULL,NULL,1)",
                            (spec.device, p),
                        )
                        conn.execute(
                            "INSERT INTO wiring_snapshot(revision, device, port, peer_device, peer_port)"
                            " VALUES (1,?,?,NULL,NULL)",
                            (spec.device, p),
                        )
                for lk in req.initial_links:
                    a, b = lk.a.tuple(), lk.b.tuple()
                    conn.execute(
                        "UPDATE ports SET peer_device=?, peer_port=?, last_changed_rev=1"
                        " WHERE device=? AND port=?",
                        (b[0], b[1], a[0], a[1]),
                    )
                    conn.execute(
                        "UPDATE ports SET peer_device=?, peer_port=?, last_changed_rev=1"
                        " WHERE device=? AND port=?",
                        (a[0], a[1], b[0], b[1]),
                    )
                    conn.execute(
                        "UPDATE wiring_snapshot SET peer_device=?, peer_port=?"
                        " WHERE revision=1 AND device=? AND port=?",
                        (b[0], b[1], a[0], a[1]),
                    )
                    conn.execute(
                        "UPDATE wiring_snapshot SET peer_device=?, peer_port=?"
                        " WHERE revision=1 AND device=? AND port=?",
                        (a[0], a[1], b[0], b[1]),
                    )
                conn.execute(
                    "INSERT INTO meta(key, value) VALUES ('current_revision','1')"
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            return self.get_ledger_overview()

    def get_ledger_overview(self) -> dict:
        with self._lock:
            conn = self._conn
            revision = self._current_revision(conn)
            port_rows = conn.execute(
                "SELECT device, port, peer_device, peer_port, last_changed_rev FROM ports"
                " ORDER BY device, port"
            ).fetchall()
            ports = [
                {
                    "device": r["device"],
                    "port": r["port"],
                    "peer": (
                        Endpoint(device=r["peer_device"], port=r["peer_port"]).model_dump()
                        if r["peer_device"]
                        else None
                    ),
                    "last_changed_revision": r["last_changed_rev"],
                }
                for r in port_rows
            ]
            link_count = conn.execute(
                "SELECT COUNT(*) AS c FROM ports WHERE peer_device IS NOT NULL"
            ).fetchone()["c"] // 2
            device_count = conn.execute("SELECT COUNT(*) AS c FROM devices").fetchone()["c"]
            return {
                "revision": revision,
                "device_count": device_count,
                "port_count": len(ports),
                "link_count": link_count,
                "ports": ports,
            }

    # ------------------------------------------------------------ 版次
    def list_revisions(self) -> dict:
        with self._lock:
            conn = self._conn
            current = self._current_revision(conn)
            rows = conn.execute(
                "SELECT r.revision, r.kind, r.created_at, r.note,"
                " (SELECT COUNT(*) FROM wiring_snapshot w WHERE w.revision=r.revision"
                "  AND w.peer_device IS NOT NULL)/2 AS link_count"
                " FROM revisions r ORDER BY r.revision"
            ).fetchall()
            return {
                "current_revision": current,
                "revisions": [
                    {
                        "revision": r["revision"],
                        "kind": r["kind"],
                        "created_at": r["created_at"],
                        "note": r["note"],
                        "link_count": r["link_count"],
                    }
                    for r in rows
                ],
            }

    def get_revision_detail(self, revision: int) -> dict:
        with self._lock:
            conn = self._conn
            self._require_revision_exists(conn, revision)
            return self._wiring_payload(conn, revision)

    def _wiring_payload(self, conn: sqlite3.Connection, revision: int) -> dict:
        wiring = self._snapshot_wiring(conn, revision)
        links: list[dict] = []
        open_ports: list[str] = []
        emitted: set[frozenset[tuple[str, str]]] = set()
        for port in sorted(wiring):
            peer = wiring[port]
            if peer is None:
                open_ports.append(_ep_str(port))
                continue
            edge = frozenset((port, peer))
            if edge in emitted:
                continue
            emitted.add(edge)
            links.append(
                {
                    "a": {"device": port[0], "port": port[1]},
                    "b": {"device": peer[0], "port": peer[1]},
                }
            )
        return {"revision": revision, "links": links, "open_ports": open_ports}

    def current_wiring(self) -> dict:
        with self._lock:
            conn = self._conn
            current = self._current_revision(conn)
            return self._wiring_payload(conn, current)

    def topology(self) -> dict:
        with self._lock:
            conn = self._conn
            current = self._current_revision(conn)
            payload = self._wiring_payload(conn, current)
            devices = [
                r["device"]
                for r in conn.execute("SELECT device FROM devices ORDER BY device").fetchall()
            ]
            pair_count: dict[frozenset[str], int] = {}
            for lk in payload["links"]:
                pair = frozenset((lk["a"]["device"], lk["b"]["device"]))
                pair_count[pair] = pair_count.get(pair, 0) + 1
            duplicates = [sorted(p) for p, c in pair_count.items() if c > 1]
            return {
                "revision": current,
                "links": payload["links"],
                "devices": devices,
                "duplicate_device_pairs": sorted(duplicates),
            }

    # ------------------------------------------------------------ 巡检提交
    def submit_inspection(self, req: InspectionSubmitRequest) -> dict:
        with self._lock:
            try:
                return self._submit_inspection(req)
            except Exception:
                self._conn.rollback()
                raise

    def _submit_inspection(self, req: InspectionSubmitRequest) -> dict:
        conn = self._conn
        current = self._current_revision(conn)
        self._require_revision_exists(conn, req.base_revision)

        all_ports = self._all_ports(conn)
        observed: dict[tuple[str, str], tuple[str, str] | None] = {}
        for obs in req.observations:
            key = (obs.device, obs.port)
            if key not in all_ports:
                raise LedgerError(422, f"上报端口未登记：{_ep_str(key)}")
            observed[key] = obs.peer.tuple() if obs.peer else None
        for p, peer in observed.items():
            if peer is not None and peer not in all_ports:
                raise LedgerError(
                    422, f"端口 {_ep_str(p)} 上报的对端 {_ep_str(peer)} 未登记"
                )

        base_wiring = self._snapshot_wiring(conn, req.base_revision)
        current_wiring_map = {
            (r["device"], r["port"]): (
                (r["peer_device"], r["peer_port"]) if r["peer_device"] else None
            )
            for r in conn.execute(
                "SELECT device, port, peer_device, peer_port FROM ports"
            ).fetchall()
        }
        last_changed = {
            (r["device"], r["port"]): r["last_changed_rev"]
            for r in conn.execute(
                "SELECT device, port, last_changed_rev FROM ports"
            ).fetchall()
        }

        raw_groups = build_groups(base_wiring, observed)
        groups_out: list[dict] = []
        # 与 groups_out 平行的成员元组，避免事后解析 device:port 字符串
        group_members: list[list[tuple[str, str]]] = []
        desired: dict[tuple[str, str], tuple[str, str] | None] = {}
        any_change = False

        for gid, comp in enumerate(
            sorted(raw_groups, key=lambda g: sorted(g)), start=1
        ):
            pending: list[str] = []
            rewired: list[str] = []
            for p in sorted(comp):
                if last_changed.get(p, 1) > req.base_revision:
                    rewired.append(_ep_str(p))
                    continue
                if p not in observed:
                    pending.append(_ep_str(p))
                    continue
                peer = observed[p]
                if peer is None:
                    # 上报空口：任何把本端口报为对端的相邻端口都构成不一致
                    if any(observed.get(q) == p for q in comp if q != p):
                        pending.append(_ep_str(p))
                    continue
                if peer not in comp:
                    # 对端落在台账其它端口，且未与本组互报（防御性分支）
                    pending.append(_ep_str(p))
                    continue
                if observed.get(peer) != p:
                    pending.append(_ep_str(p))
                    continue
                # 依据旧版次互报，但期望对端在更新版次已被组外端口占用：
                # 本组需补查，绝不能写出半截接线（组内占用会随本组一起改）
                cur_peer = current_wiring_map.get(peer)
                if cur_peer is not None and cur_peer not in comp:
                    pending.append(_ep_str(p))
            qualified = not (pending or rewired)
            group_changed = False
            if qualified:
                for p in comp:
                    new_peer = observed[p]
                    desired[p] = new_peer
                    if base_wiring.get(p) != new_peer:
                        group_changed = True
                        any_change = True
            groups_out.append(
                {
                    "group_id": gid,
                    # 无变化的合格组最终记 confirmed，见下方版次确定后修正
                    "status": "applied" if qualified else "rejected",
                    "ports": [_ep_str(p) for p in sorted(comp)],
                    "pending": pending,
                    "rewired": rewired,
                }
            )
            group_members.append(sorted(comp))

        new_revision: int | None = None
        now = _now()
        if any_change:
            new_revision = current + 1
            conn.execute(
                "INSERT INTO revisions(revision, kind, created_at, note) VALUES (?,?,?,?)",
                (new_revision, "inspection", now, req.note),
            )
            # 新版快照继承当前端口表，再覆盖合格组
            conn.execute(
                "INSERT INTO wiring_snapshot(revision, device, port, peer_device, peer_port)"
                " SELECT ?, device, port, peer_device, peer_port FROM ports",
                (new_revision,),
            )
            for p, peer in desired.items():
                conn.execute(
                    "UPDATE ports SET peer_device=?, peer_port=?,"
                    " last_changed_rev=? WHERE device=? AND port=?",
                    (
                        peer[0] if peer else None,
                        peer[1] if peer else None,
                        new_revision,
                        p[0],
                        p[1],
                    ),
                )
                conn.execute(
                    "UPDATE wiring_snapshot SET peer_device=?, peer_port=?"
                    " WHERE revision=? AND device=? AND port=?",
                    (
                        peer[0] if peer else None,
                        peer[1] if peer else None,
                        new_revision,
                        p[0],
                        p[1],
                    ),
                )
            conn.execute(
                "UPDATE meta SET value=? WHERE key='current_revision'",
                (str(new_revision),),
            )
            current = new_revision

        # 合格但未带来实际接线变化的组记 confirmed（核对无误，不产生新版次）
        for g, members in zip(groups_out, group_members):
            if g["status"] != "applied":
                continue
            if not any(base_wiring.get(p) != desired.get(p) for p in members):
                g["status"] = "confirmed"

        payload_json = req.model_dump_json()
        groups_json = json.dumps(groups_out, ensure_ascii=False)
        cur = conn.execute(
            "INSERT INTO submissions(base_revision, new_revision, current_revision,"
            " accepted, note, created_at, payload_json, groups_json)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (
                req.base_revision,
                new_revision,
                current,
                1 if all(g["status"] != "rejected" for g in groups_out) else 0,
                req.note,
                now,
                payload_json,
                groups_json,
            ),
        )
        submission_id = cur.lastrowid
        for obs in req.observations:
            conn.execute(
                "INSERT INTO submission_ports(submission_id, device, port, peer_device, peer_port)"
                " VALUES (?,?,?,?,?)",
                (
                    submission_id,
                    obs.device,
                    obs.port,
                    obs.peer.device if obs.peer else None,
                    obs.peer.port if obs.peer else None,
                ),
            )
        conn.commit()

        applied = sum(1 for g in groups_out if g["status"] == "applied")
        rejected = sum(1 for g in groups_out if g["status"] == "rejected")
        confirmed = sum(1 for g in groups_out if g["status"] == "confirmed")
        return {
            "accepted": rejected == 0,
            "base_revision": req.base_revision,
            "new_revision": new_revision,
            "current_revision": current,
            "groups": groups_out,
            "applied_groups": applied,
            "rejected_groups": rejected,
            "confirmed_groups": confirmed,
            "submission_id": submission_id,
        }

    # ------------------------------------------------------------ 提交记录
    def list_submissions(self) -> dict:
        with self._lock:
            rows = self._conn.execute(
                "SELECT submission_id, base_revision, new_revision, current_revision,"
                " accepted, note, created_at FROM submissions ORDER BY submission_id"
            ).fetchall()
            return {
                "submissions": [
                    {
                        "submission_id": r["submission_id"],
                        "base_revision": r["base_revision"],
                        "new_revision": r["new_revision"],
                        "current_revision": r["current_revision"],
                        "accepted": bool(r["accepted"]),
                        "note": r["note"],
                        "created_at": r["created_at"],
                    }
                    for r in rows
                ]
            }

    def get_submission(self, submission_id: int) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM submissions WHERE submission_id=?", (submission_id,)
            ).fetchone()
            if row is None:
                raise LedgerError(404, f"巡检提交记录 {submission_id} 不存在")
            port_rows = self._conn.execute(
                "SELECT device, port, peer_device, peer_port FROM submission_ports"
                " WHERE submission_id=? ORDER BY device, port",
                (submission_id,),
            ).fetchall()
            observations = [
                PortObservation(
                    device=r["device"],
                    port=r["port"],
                    peer=(
                        Endpoint(device=r["peer_device"], port=r["peer_port"])
                        if r["peer_device"]
                        else None
                    ),
                ).model_dump()
                for r in port_rows
            ]
            return {
                "submission_id": row["submission_id"],
                "base_revision": row["base_revision"],
                "new_revision": row["new_revision"],
                "current_revision": row["current_revision"],
                "accepted": bool(row["accepted"]),
                "note": row["note"],
                "created_at": row["created_at"],
                "observations": observations,
                "groups": json.loads(row["groups_json"]),
            }


_store: LedgerStore | None = None
_store_lock = threading.Lock()


def get_store() -> LedgerStore:
    """进程内单例；测试可通过 ``override_store`` 替换为临时库。"""
    global _store
    with _store_lock:
        if _store is None:
            _store = LedgerStore()
        return _store


def override_store(store: LedgerStore | None) -> None:
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = store
