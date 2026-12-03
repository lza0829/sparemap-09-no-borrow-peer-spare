"""最后一块备块：磨损迁写与坏块命中的抢占账。"""
from __future__ import annotations
import os

os.environ.setdefault("SPAREMAP_DB", "/tmp/sparemap_test.db")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SPAREMAP_DB", str(tmp_path / "t.db"))
    import importlib

    import app.config
    import app.db
    import app.seed
    import app.main

    importlib.reload(app.config)
    importlib.reload(app.db)
    importlib.reload(app.seed)
    importlib.reload(app.main)
    return TestClient(app.main.app)


def maps(c):
    return {x["lba"]: x["phys_no"] for x in c.get("/api/映射").json()}


def free(c):
    return [x["phys_no"] for x in c.get("/api/备块").json() if x["kind"] == "备用"]


def dup(c):
    m = maps(c)
    return [v for v in set(m.values()) if list(m.values()).count(v) > 1]


def drain_to_one(c):
    for lba, phys in ((0, 0), (1, 1)):
        assert c.post("/api/磨损/到顶", json={"phys_no": phys}).status_code == 200
        assert c.post("/api/读写/写入", json={"lba": lba, "payload": "w"}).status_code == 200
    assert len(free(c)) == 1


def arm_wear(c):
    assert c.post("/api/磨损/到顶", json={"phys_no": 9}).status_code == 200


def test_both_entry_points_red_before_arm(client):
    c = client
    """缺磨损或缺坏块入口时对拍先红。"""
    cover = {x["项"]: x for x in c.get("/api/抢占/对拍").json()}
    assert cover["磨损入口"]["红"] is True
    assert cover["坏块入口"]["红"] is False
    r = c.post("/api/抢占/记", json={"label": 9})
    assert r.status_code == 409


@pytest.mark.parametrize("listen", ["磨损预留", "坏块优先"])
def test_last_spare_only_one_wins(client, listen):
    c = client
    c.post("/api/块规", json={"last_spare": listen})
    drain_to_one(c)
    arm_wear(c)
    assert len(free(c)) == 1
    r = c.post("/api/抢占/记", json={"label": 9})
    assert r.status_code == 200
    rec = r.json()
    assert rec["pre_free"] == 1 and rec["spare_after"] == 0
    if listen == "磨损预留":
        assert rec["wear_result"] == "成功" and rec["bad_result"] == "失败"
        assert rec["winner_phys"] == 15 and maps(c)[9] == 15 and maps(c)[4] == 4 and maps(c)[2] == 12
    else:
        assert rec["bad_result"] == "成功" and rec["wear_result"] == "失败"
        assert rec["winner_phys"] == 15 and maps(c)[4] == 15 and maps(c)[9] == 9 and maps(c)[2] == 12
    assert rec["state"] == "钉" and rec["disputes"] == []
    assert dup(c) == []


def test_loser_cannot_move_mapping_to_winner(client):
    c = client
    c.post("/api/块规", json={"last_spare": "磨损预留"})
    drain_to_one(c)
    arm_wear(c)
    r = c.post("/api/抢占/记", json={"label": 9}).json()
    assert r["winner_phys"] == 15
    assert r["bad_landed_phys"] == 4
    assert r["wear_landed_phys"] == 15
    assert maps(c)[4] == 4 and maps(c)[2] == 12


def test_read_only_does_not_preempt(client):
    c = client
    drain_to_one(c)
    arm_wear(c)
    before = (free(c), maps(c), c.get("/api/在途").json())
    for _ in range(3):
        c.post("/api/读写/读出", json={"lba": 9})
    assert before == (free(c), maps(c), c.get("/api/在途").json())


def test_inflight_rollback_keeps_free_and_map(client):
    c = client
    drain_to_one(c)
    before = (free(c), maps(c), c.get("/api/在途").json())
    r = c.post("/api/读写/半截", json={"lba": 3, "payload": "half"})
    assert r.status_code == 409
    assert before == (free(c), maps(c), c.get("/api/在途").json())


def test_two_spares_control_both_succeed(client):
    c = client
    c.post("/api/磨损/到顶", json={"phys_no": 0})
    c.post("/api/读写/写入", json={"lba": 0, "payload": "w"})
    assert len(free(c)) == 2
    arm_wear(c)
    r = c.post("/api/抢占/记", json={"label": 12})
    assert r.status_code == 200
    rec = r.json()
    assert rec["wear_result"] == "成功" and rec["bad_result"] == "成功"
    assert rec["state"] == "钉" and rec["disputes"] == []
    assert rec["wear_landed_phys"] != rec["bad_landed_phys"]
    assert dup(c) == []


def test_second_round_does_not_flip(client):
    c = client
    drain_to_one(c)
    arm_wear(c)
    first = c.post("/api/抢占/记", json={"label": 9}).json()
    assert first["winner_phys"] == 15
    # 第二轮：重新造出磨顶块（13）但只剩 0 块备块，听法不得翻。
    assert c.post("/api/磨损/到顶", json={"phys_no": 13}).status_code == 200
    second = c.post("/api/抢占/记", json={"label": 9})
    assert second.status_code == 200
    rec = second.json()
    assert rec.get("winner_phys") is None
    assert rec["state"] == "拒"
    assert rec["bad_receipt"] == "最后一块备块听磨损预留，坏块侧不得占用"
    assert dup(c) == []


def test_logic2_untouched(client):
    c = client
    before = maps(c)[2]
    drain_to_one(c)
    assert maps(c)[2] == before
    assert c.get("/api/介质").json()[0]["name"] == "主存卡"


def test_record_survives_reload(client):
    c = client
    drain_to_one(c)
    arm_wear(c)
    c.post("/api/抢占/记", json={"label": 9})
    pins = c.get("/api/抢占/钉").json()
    assert pins["pins"][0]["label"] == 9
    assert pins["pins"][0]["state"] == "钉"
    assert pins["当前卡名"] == "主存卡"


def test_cut_never_takes_last_spare(client):
    c = client
    drain_to_one(c)
    arm_wear(c)
    rec = c.post("/api/抢占/记", json={"label": 13}).json()
    assert rec["wear_result"] == "成功"
    assert rec["winner_phys"] == 15 and free(c) == []
    assert dup(c) == []


def test_red_line_duplicate_phys_rejected(client):
    c = client
    """核读投影不得出现两逻辑号对齐同一物理号；抢账也拒这种开抢。"""
    assert dup(c) == []
    proj = c.post("/api/核读/刷新", json={}).json()
    assert not any(x["kind"] == "红线" for x in proj)


def test_secondary_card_spares_untouched(client):
    """副卡备块不被主卡抢走，当前卡名保持主存卡。"""
    c = client
    drain_to_one(c)
    arm_wear(c)
    c.post("/api/抢占/记", json={"label": 9})
    media = c.get("/api/介质").json()
    assert [m["name"] for m in media if m["active"] == "是"] == ["主存卡"]
    secondary = next(m for m in media if m["name"] == "副卡")
    c.post("/api/介质/切换", json={"media_id": secondary["id"]})
    assert len(free(c)) == 3
    assert maps(c)[2] == 2
    back = next(m for m in media if m["name"] == "主存卡")
    c.post("/api/介质/切换", json={"media_id": back["id"]})
