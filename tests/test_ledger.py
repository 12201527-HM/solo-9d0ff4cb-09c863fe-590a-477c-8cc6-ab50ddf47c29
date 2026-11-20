"""端口台账端到端自测。

运行（仓库根目录）：
    PYTHONPATH=/tmp/pylibs python -m pytest -q
"""

from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.ledger import store as store_mod
from app.ledger.store import LedgerStore, build_groups
from app.main import app

client = TestClient(app)


@pytest.fixture()
def temp_store(tmp_path):
    """每个用例使用独立 SQLite 文件，结束后还原全局单例。"""
    db = tmp_path / "ledger.db"
    store = LedgerStore(str(db))
    store_mod.override_store(store)
    yield store, db
    store_mod.override_store(None)


def _init_payload(**over):
    # 两台交换机、每台四个端口；初始两条跳线 + 两个空口
    payload = {
        "devices": [
            {"device": "SW1", "ports": ["p1", "p2", "p3", "p4"]},
            {"device": "SW2", "ports": ["p1", "p2", "p3", "p4"]},
        ],
        "initial_links": [
            {"a": {"device": "SW1", "port": "p1"}, "b": {"device": "SW2", "port": "p1"}},
            {"a": {"device": "SW1", "port": "p2"}, "b": {"device": "SW2", "port": "p2"}},
        ],
        "note": "初始台账",
    }
    payload.update(over)
    return payload


def _ep(device, port):
    return {"device": device, "port": port}


# ---------------------------------------------------------------- 初始化
def test_init_creates_revision_one(temp_store):
    r = client.post("/ledger/init", json=_init_payload())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["revision"] == 1
    assert data["device_count"] == 2
    assert data["port_count"] == 8
    assert data["link_count"] == 2
    by_key = {f"{p['device']}:{p['port']}": p for p in data["ports"]}
    assert by_key["SW1:p1"]["peer"] == _ep("SW2", "p1")
    assert by_key["SW1:p3"]["peer"] is None
    assert all(p["last_changed_revision"] == 1 for p in data["ports"])


def test_init_validation_errors(temp_store):
    # 端口重复
    bad = _init_payload(
        devices=[{"device": "SW1", "ports": ["p1", "p1"]}],
        initial_links=[],
    )
    assert client.post("/ledger/init", json=bad).status_code == 422
    # 自环
    bad = _init_payload(
        initial_links=[
            {"a": _ep("SW1", "p1"), "b": _ep("SW1", "p1")},
        ]
    )
    assert client.post("/ledger/init", json=bad).status_code == 422
    # 引用未登记端口
    bad = _init_payload(
        initial_links=[{"a": _ep("SW1", "p1"), "b": _ep("SW9", "p1")}]
    )
    assert client.post("/ledger/init", json=bad).status_code == 422
    # 同一端口出现在两条初始连线
    bad = _init_payload(
        initial_links=[
            {"a": _ep("SW1", "p1"), "b": _ep("SW2", "p1")},
            {"a": _ep("SW1", "p1"), "b": _ep("SW2", "p3")},
        ]
    )
    assert client.post("/ledger/init", json=bad).status_code == 422


def test_double_init_conflict(temp_store):
    assert client.post("/ledger/init", json=_init_payload()).status_code == 200
    r = client.post("/ledger/init", json=_init_payload())
    assert r.status_code == 409


def test_query_before_init_conflict(temp_store):
    assert client.get("/ledger/wiring").status_code == 409
    assert client.get("/ledger/revisions").status_code == 409


# ---------------------------------------------------------------- 成组规则
def test_grouping_pure_function():
    # 旧边 (A,1)-(B,1)，本次上报 (B,1)-(C,1)：并集连通，三者同组；
    # (D,1) 未被巡检波及，不产生组。
    base_w = {
        ("A", "1"): ("B", "1"),
        ("B", "1"): ("A", "1"),
        ("C", "1"): None,
        ("D", "1"): None,
    }
    observed = {("B", "1"): ("C", "1"), ("C", "1"): ("B", "1")}
    groups = build_groups(base_w, observed)
    assert groups == [{("A", "1"), ("B", "1"), ("C", "1")}]

    # 仅上报一个旧连线上的端口为空口：旧对端被牵连进同一组
    groups = build_groups(base_w, {("A", "1"): None})
    assert groups == [{("A", "1"), ("B", "1")}]


def test_full_mutual_report_applies_as_group(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # 把 SW1:p1<->SW2:p1 改接到 SW1:p3<->SW2:p3：四个端口互相牵连
    payload = {
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
            {"device": "SW1", "port": "p3", "peer": _ep("SW2", "p3")},
            {"device": "SW2", "port": "p3", "peer": _ep("SW1", "p3")},
        ],
    }
    r = client.post("/ledger/inspections", json=payload)
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["accepted"] is True
    assert data["new_revision"] == 2
    assert data["current_revision"] == 2
    # 旧跳线拆除组与新跳线建立组之间没有连线，并集上是两个连通分量
    assert data["applied_groups"] == 2
    assert data["rejected_groups"] == 0
    for g in data["groups"]:
        assert g["status"] == "applied"
        assert g["pending"] == [] and g["rewired"] == []
    touched = {p for g in data["groups"] for p in g["ports"]}
    assert touched == {"SW1:p1", "SW1:p3", "SW2:p1", "SW2:p3"}

    wiring = client.get("/ledger/wiring").json()
    assert wiring["revision"] == 2
    pairs = {(lk["a"]["device"], lk["a"]["port"], lk["b"]["device"], lk["b"]["port"])
             for lk in wiring["links"]}
    assert ("SW1", "p2", "SW2", "p2") in pairs  # 未巡检的组保持现行
    assert ("SW1", "p3", "SW2", "p3") in pairs
    assert "SW1:p1" in wiring["open_ports"]


def test_chained_rewire_forms_single_group(temp_store):
    """旧边 SW1:p1-SW2:p1 与上报新边 SW2:p1-SW1:p3 首尾相连，四端口同组。"""
    client.post("/ledger/init", json=_init_payload())
    # 把 SW2:p1 的跳线从 SW1:p1 迁到 SW1:p3，SW1:p1 变空口，SW1:p3 接上
    payload = {
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": _ep("SW1", "p3")},
            {"device": "SW1", "port": "p3", "peer": _ep("SW2", "p1")},
        ],
    }
    data = client.post("/ledger/inspections", json=payload).json()
    assert data["accepted"] is True
    assert len(data["groups"]) == 1
    g = data["groups"][0]
    assert g["status"] == "applied"
    assert set(g["ports"]) == {"SW1:p1", "SW1:p3", "SW2:p1"}
    wiring = client.get("/ledger/wiring").json()
    assert "SW1:p1" in wiring["open_ports"]
    pairs = {
        frozenset(((lk["a"]["device"], lk["a"]["port"]),
                   (lk["b"]["device"], lk["b"]["port"])))
        for lk in wiring["links"]
    }
    assert frozenset((("SW2", "p1"), ("SW1", "p3"))) in pairs


def test_partial_group_rejected_keeps_current_wiring(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # 只查了 SW1:p1（上报空口），对端 SW2:p1 没查 -> 组不完整
    payload = {
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
        ],
    }
    r = client.post("/ledger/inspections", json=payload)
    data = r.json()
    assert data["accepted"] is False
    assert data["new_revision"] is None
    assert data["current_revision"] == 1
    g = data["groups"][0]
    assert g["status"] == "rejected"
    assert g["pending"] == ["SW2:p1"]
    assert g["rewired"] == []
    # 现行接线保留
    wiring = client.get("/ledger/wiring").json()
    assert wiring["revision"] == 1
    assert "SW1:p1" not in wiring["open_ports"]


def test_one_sided_report_is_pending(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # SW1:p1 说对端是 SW2:p3，但 SW2:p3 没回报
    payload = {
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": _ep("SW2", "p3")},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    }
    data = client.post("/ledger/inspections", json=payload).json()
    assert data["accepted"] is False
    rejected = [g for g in data["groups"] if g["status"] == "rejected"]
    assert rejected and "SW1:p1" in rejected[0]["pending"]


def test_conflicting_reports_both_pending(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # SW1:p1 报空口，SW2:p1 仍报 SW1:p1：双方不一致
    payload = {
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": _ep("SW1", "p1")},
        ],
    }
    data = client.post("/ledger/inspections", json=payload).json()
    assert data["accepted"] is False
    g = next(g for g in data["groups"] if g["status"] == "rejected")
    assert set(g["pending"]) == {"SW1:p1", "SW2:p1"}


def test_mixed_groups_one_applies_one_rejected(temp_store):
    """同一次提交涉及两组：p1 组查全生效，p2 组漏查被拒并保留现行接线。"""
    client.post("/ledger/init", json=_init_payload())
    payload = {
        "base_revision": 1,
        "observations": [
            # 组一：p1 跳线双方核实为空口 -> 合格生效
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
            # 组二：只查一端 -> 不合格，保留 SW1:p2<->SW2:p2
            {"device": "SW1", "port": "p2", "peer": None},
        ],
    }
    data = client.post("/ledger/inspections", json=payload).json()
    assert data["accepted"] is False
    assert data["new_revision"] == 2  # 合格组照常生效，仍产生新版
    assert data["applied_groups"] == 1
    assert data["rejected_groups"] == 1
    wiring = client.get("/ledger/wiring").json()
    assert "SW1:p1" in wiring["open_ports"] and "SW2:p1" in wiring["open_ports"]
    assert any(
        lk["a"]["port"] == "p2" and lk["b"]["port"] == "p2" for lk in wiring["links"]
    )


def test_no_change_group_confirmed_without_new_revision(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # 如实上报现状，无任何变化
    payload = {
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": _ep("SW2", "p1")},
            {"device": "SW2", "port": "p1", "peer": _ep("SW1", "p1")},
        ],
    }
    data = client.post("/ledger/inspections", json=payload).json()
    assert data["accepted"] is True
    assert data["new_revision"] is None
    assert data["confirmed_groups"] == 1
    assert client.get("/ledger/revisions").json()["current_revision"] == 1


# ---------------------------------------------------------------- 改接与旧版次
def test_rewired_port_marks_group_rejected(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # 第一次巡检：p1 跳线双方核实为空口，生效出版次 2
    client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    })
    # 重启式旧版次提交：仍依据版次 1 查这两个端口，但它们自版次 1 起已改接
    data = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    }).json()
    assert data["accepted"] is False
    g = next(g for g in data["groups"] if g["status"] == "rejected")
    assert set(g["rewired"]) == {"SW1:p1", "SW2:p1"}
    assert data["new_revision"] is None


def test_old_base_revision_still_accepted_after_newer_commits(temp_store):
    """合格组与已改接端口互不牵连时，旧版次提交仍可生效。"""
    client.post("/ledger/init", json=_init_payload())
    # 版次 2：p1 组改空口
    client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    })
    # 依据版次 1 处理 p2 组（p2 自版次 1 起未改接），应照常生效出版次 3
    data = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p2", "peer": None},
            {"device": "SW2", "port": "p2", "peer": None},
        ],
    }).json()
    assert data["accepted"] is True
    assert data["base_revision"] == 1
    assert data["new_revision"] == 3
    detail = client.get("/ledger/revisions/2").json()
    assert "SW1:p2" not in detail["open_ports"]  # 版次 2 快照里 p2 仍连着
    current = client.get("/ledger/wiring").json()
    assert "SW1:p2" in current["open_ports"]


def test_stale_submission_blocked_when_peer_taken_by_newer_revision(temp_store):
    """旧版次互报的目标端口已在新版次被占用时，组不通过，避免半截接线。"""
    client.post("/ledger/init", json=_init_payload())
    # 版次 2：SW1:p3 <-> SW2:p3 新建跳线
    client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p3", "peer": _ep("SW2", "p3")},
            {"device": "SW2", "port": "p3", "peer": _ep("SW1", "p3")},
        ],
    })
    # 依据版次 1 上报：把 SW1:p1 改接到已被占用的 SW2:p3（SW2:p3 未在本次回报）
    data = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": _ep("SW2", "p3")},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    }).json()
    assert data["accepted"] is False
    rejected = [g for g in data["groups"] if g["status"] == "rejected"]
    assert rejected
    assert "SW1:p1" in rejected[0]["pending"]
    # 现行接线保持自洽
    wiring = client.get("/ledger/wiring").json()
    peer_map = {}
    for lk in wiring["links"]:
        a = f"{lk['a']['device']}:{lk['a']['port']}"
        b = f"{lk['b']['device']}:{lk['b']['port']}"
        peer_map[a], peer_map[b] = b, a
    assert peer_map["SW2:p3"] == "SW1:p3"


def test_revision_snapshots_are_immutable(temp_store):
    client.post("/ledger/init", json=_init_payload())
    client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    })
    rev1 = client.get("/ledger/revisions/1").json()
    rev2 = client.get("/ledger/revisions/2").json()
    assert any(lk["a"]["port"] == "p1" for lk in rev1["links"])
    assert all(lk["a"]["port"] != "p1" for lk in rev2["links"])
    assert "SW1:p1" in rev2["open_ports"]
    assert client.get("/ledger/revisions/99").status_code == 404


# ---------------------------------------------------------------- 预检端点
def test_topology_endpoint_for_precheck(temp_store):
    client.post("/ledger/init", json=_init_payload())
    topo = client.get("/ledger/topology").json()
    assert topo["revision"] == 1
    assert topo["devices"] == ["SW1", "SW2"]
    assert len(topo["links"]) == 2
    assert topo["duplicate_device_pairs"] == [["SW1", "SW2"]]


def test_topology_excludes_rejected_inflight_changes(temp_store):
    client.post("/ledger/init", json=_init_payload())
    client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [{"device": "SW1", "port": "p1", "peer": None}],
    })
    topo = client.get("/ledger/topology").json()
    # 未通过组的上报不得出现在设备链路端点中
    assert any(lk["a"]["port"] == "p1" for lk in topo["links"])


# ---------------------------------------------------------------- 提交校验
def test_submit_validation_errors(temp_store):
    client.post("/ledger/init", json=_init_payload())
    # 未登记端口
    r = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [{"device": "SW9", "port": "x", "peer": None}],
    })
    assert r.status_code == 422
    # 重复上报
    r = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW1", "port": "p1", "peer": None},
        ],
    })
    assert r.status_code == 422
    # 对端未登记
    r = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p3", "peer": _ep("SW9", "p9")},
        ],
    })
    assert r.status_code == 422
    # 依据版次不存在
    r = client.post("/ledger/inspections", json={
        "base_revision": 88,
        "observations": [{"device": "SW1", "port": "p1", "peer": None}],
    })
    assert r.status_code == 404
    # 空 observations
    r = client.post("/ledger/inspections", json={
        "base_revision": 1, "observations": [],
    })
    assert r.status_code == 422


def test_submission_records_queryable(temp_store):
    client.post("/ledger/init", json=_init_payload())
    resp = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
        "note": "跳线拆除",
    }).json()
    sid = resp["submission_id"]
    lst = client.get("/ledger/inspections").json()["submissions"]
    assert len(lst) == 1 and lst[0]["submission_id"] == sid
    detail = client.get(f"/ledger/inspections/{sid}").json()
    assert detail["note"] == "跳线拆除"
    assert len(detail["observations"]) == 2
    assert detail["groups"][0]["status"] == "applied"
    assert client.get("/ledger/inspections/999").status_code == 404


# ---------------------------------------------------------------- 并发
def test_concurrent_submissions_serialized(temp_store):
    """两个并发提交抢同一组：只有一个能生效，另一个成组失败，不出现半截接线。"""
    client.post("/ledger/init", json=_init_payload())

    barrier = threading.Barrier(2)
    results: list[dict] = []

    def worker(open_first: bool):
        barrier.wait()
        if open_first:
            obs = [
                {"device": "SW1", "port": "p1", "peer": None},
                {"device": "SW2", "port": "p1", "peer": None},
            ]
        else:
            obs = [
                {"device": "SW1", "port": "p1", "peer": _ep("SW2", "p3")},
                {"device": "SW2", "port": "p1", "peer": None},
                {"device": "SW2", "port": "p3", "peer": _ep("SW1", "p1")},
            ]
        r = client.post("/ledger/inspections", json={
            "base_revision": 1, "observations": obs,
        })
        results.append(r.json())

    t1 = threading.Thread(target=worker, args=(True,))
    t2 = threading.Thread(target=worker, args=(False,))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert len(results) == 2
    accepted = [r for r in results if r["accepted"]]
    rejected = [r for r in results if not r["accepted"]]
    assert len(accepted) == 1 and len(rejected) == 1
    # 后到的提交依据版次 1，而该组端口已在新版次改接 -> 列为 rewired
    rej_groups = [g for g in rejected[0]["groups"] if g["status"] == "rejected"]
    assert rej_groups and rej_groups[0]["rewired"]
    # 当前接线始终自洽：跳线两端互指或双双空口，不存在半截
    wiring = client.get("/ledger/wiring").json()
    peer_map = {}
    for lk in wiring["links"]:
        a = f"{lk['a']['device']}:{lk['a']['port']}"
        b = f"{lk['b']['device']}:{lk['b']['port']}"
        peer_map[a] = b
        peer_map[b] = a
    for a, b in peer_map.items():
        assert peer_map[b] == a


def test_concurrent_disjoint_groups_both_apply(temp_store):
    """并发提交处理互不牵连的两组，应各自生效且最终版次连续。"""
    client.post("/ledger/init", json=_init_payload())
    barrier = threading.Barrier(2)
    results = []

    def worker(ports):
        barrier.wait()
        r = client.post("/ledger/inspections", json={
            "base_revision": 1,
            "observations": [
                {"device": "SW1", "port": ports[0], "peer": None},
                {"device": "SW2", "port": ports[0], "peer": None},
            ],
        })
        results.append(r.json())

    t1 = threading.Thread(target=worker, args=(("p1",),))
    t2 = threading.Thread(target=worker, args=(("p2",),))
    t1.start(); t2.start(); t1.join(); t2.join()

    assert all(r["accepted"] for r in results)
    new_revs = sorted(r["new_revision"] for r in results)
    assert new_revs == [2, 3]
    wiring = client.get("/ledger/wiring").json()
    assert wiring["revision"] == 3
    assert {"SW1:p1", "SW2:p1", "SW1:p2", "SW2:p2"} <= set(wiring["open_ports"])


# ---------------------------------------------------------------- 重启持久化
def test_failed_submission_rolls_back(temp_store, monkeypatch):
    """提交落库阶段抛错时事务回滚，版次与接线保持原状。"""
    from app.ledger.models import InspectionSubmitRequest, PortObservation

    store, _ = temp_store
    client.post("/ledger/init", json=_init_payload())
    real_conn = store._conn

    class FlakyConn:
        """连接代理：仅在写提交记录时注入故障，其余调用透传。"""

        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO submissions"):
                raise RuntimeError("simulated disk failure")
            return real_conn.execute(sql, *args)

        def __getattr__(self, item):
            return getattr(real_conn, item)

    monkeypatch.setattr(store, "_conn", FlakyConn())
    req = InspectionSubmitRequest(
        base_revision=1,
        observations=[
            PortObservation(device="SW1", port="p1", peer=None),
            PortObservation(device="SW2", port="p1", peer=None),
        ],
    )
    with pytest.raises(RuntimeError):
        store.submit_inspection(req)
    monkeypatch.undo()
    # 回滚后仍是版次 1、原接线、零提交记录
    revs = client.get("/ledger/revisions").json()
    assert revs["current_revision"] == 1
    wiring = client.get("/ledger/wiring").json()
    assert any(lk["a"]["port"] == "p1" for lk in wiring["links"])
    assert client.get("/ledger/inspections").json()["submissions"] == []


def test_restart_preserves_ledger_and_accepts_old_base(temp_store):
    store, db = temp_store
    client.post("/ledger/init", json=_init_payload())
    client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p1", "peer": None},
            {"device": "SW2", "port": "p1", "peer": None},
        ],
    })
    # 模拟进程重启：丢弃连接与单例，用同一文件重新打开
    store_mod.override_store(None)
    reopened = LedgerStore(str(db))
    store_mod.override_store(reopened)

    revs = client.get("/ledger/revisions").json()
    assert revs["current_revision"] == 2
    wiring = client.get("/ledger/wiring").json()
    assert "SW1:p1" in wiring["open_ports"]
    # 重启后仍可按旧版次 1 提交未改接的 p2 组
    data = client.post("/ledger/inspections", json={
        "base_revision": 1,
        "observations": [
            {"device": "SW1", "port": "p2", "peer": None},
            {"device": "SW2", "port": "p2", "peer": None},
        ],
    }).json()
    assert data["accepted"] is True
    assert data["new_revision"] == 3
