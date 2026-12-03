from __future__ import annotations
from fastapi import HTTPException
from app.services.common import now_iso, row_dict


def rules_one(conn):
    row = conn.execute("SELECT * FROM block_rules ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise HTTPException(500, "块规未初始化")
    return row


def begin_write(conn) -> None:
    """把这一笔抬起成写事务：两边同时抢最后一块备块时，后到的一方要等前者落账。"""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def media_one(conn):
    row = conn.execute("SELECT * FROM media WHERE active='是' ORDER BY id LIMIT 1").fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM media ORDER BY id LIMIT 1").fetchone()
    if row is None:
        raise HTTPException(404, "还没有介质")
    return row


def list_media(conn) -> list[dict]:
    return [row_dict(r) for r in conn.execute("SELECT * FROM media ORDER BY id").fetchall()]


def set_active(conn, media_id: int) -> dict:
    row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "介质不在")
    conn.execute("UPDATE media SET active='否'")
    conn.execute("UPDATE media SET active='是' WHERE id=?", (media_id,))
    return row_dict(conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone())


def retire_media(conn, media_id: int) -> dict:
    row = conn.execute("SELECT * FROM media WHERE id=?", (media_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "介质不在")
    inflight = conn.execute(
        "SELECT COUNT(*) AS n FROM map_rows WHERE media_id=? AND align='错位'",
        (media_id,),
    ).fetchone()["n"]
    residual = conn.execute(
        "SELECT COUNT(*) AS n FROM blocks WHERE media_id=? AND kind='残留'",
        (media_id,),
    ).fetchone()["n"]
    if inflight or residual:
        raise HTTPException(409, "还有错位或残留，不能撤卡")
    if row["active"] == "是":
        other = conn.execute(
            "SELECT id FROM media WHERE id<>? ORDER BY id LIMIT 1",
            (media_id,),
        ).fetchone()
        if other is None:
            raise HTTPException(409, "最后一张卡不能撤")
        conn.execute("UPDATE media SET active='否' WHERE id=?", (media_id,))
        conn.execute("UPDATE media SET active='是' WHERE id=?", (other["id"],))
    conn.execute("DELETE FROM verify_proj WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM erase_jobs WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM trail_events WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM io_log WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM map_rows WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM blocks WHERE media_id=?", (media_id,))
    conn.execute("DELETE FROM media WHERE id=?", (media_id,))
    return {"id": media_id, "result": "已撤"}


def map_of(conn, media_id: int, lba: int):
    return conn.execute(
        "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
        (media_id, lba),
    ).fetchone()


def block_at(conn, media_id: int, phys_no: int):
    return conn.execute(
        "SELECT * FROM blocks WHERE media_id=? AND phys_no=?",
        (media_id, phys_no),
    ).fetchone()


def pick_spare(conn, media_id: int):
    rules = rules_one(conn)
    order = "ASC" if rules["pick"] == "最小空闲号" else "DESC"
    return conn.execute(
        f"SELECT * FROM blocks WHERE media_id=? AND kind='备用' ORDER BY phys_no {order} LIMIT 1",
        (media_id,),
    ).fetchone()


def spare_free(conn, media_id: int) -> int:
    """当前这张卡上的空闲备块数。落空块不算可用备块。"""
    return conn.execute(
        "SELECT COUNT(*) AS n FROM blocks WHERE media_id=? AND kind='备用'",
        (media_id,),
    ).fetchone()["n"]


def last_spare_rule(conn) -> str:
    return rules_one(conn)["last_spare"]


def _pending_claim(conn, media_id: int, side: str) -> bool:
    """这一侧是否还有没落账的抢占主张：磨顶块还在线，或映射还挂在坏块上。"""
    if side == "磨损":
        row = conn.execute(
            "SELECT 1 FROM map_rows m JOIN blocks b ON b.media_id=m.media_id AND b.phys_no=m.phys_no "
            "WHERE m.media_id=? AND b.kind='在用' AND b.wear>=? LIMIT 1",
            (media_id, rules_one(conn)["wear_limit"]),
        ).fetchone()
        return row is not None
    row = conn.execute(
        "SELECT 1 FROM map_rows m JOIN blocks b ON b.media_id=m.media_id AND b.phys_no=m.phys_no "
        "WHERE m.media_id=? AND b.kind='已坏' LIMIT 1",
        (media_id,),
    ).fetchone()
    return row is not None


def _hold_last_spare(conn, media_id: int, claim: str) -> bool:
    """只剩一块备块时，这块归谁听块规。返回 True 表示这一方可占。

    备块还有两块以上时两侧都可迁、不互抢；真正争的只是最后一块。
    听的一方若这一侧的主张已经落账（不再挂着磨顶块/坏块），
    另 side 才能拿剩下的最后一块——双备对照两侧都成。
    """
    free = spare_free(conn, media_id)
    if free > 1:
        return True
    rules = rules_one(conn)
    owner = rules["last_spare"]
    if claim == "磨损":
        if owner == "磨损预留":
            return True
    elif claim == "坏块":
        if owner == "坏块优先":
            return True
    owner_side = "磨损" if owner == "磨损预留" else "坏块"
    if not _pending_claim(conn, media_id, owner_side):
        return True
    return False


def _armed_rule(conn, kind: str):
    """磨损到顶/物4已坏是否已现场拓印成立，以及当时定的听法。"""
    rules = rules_one(conn)
    if kind == "磨损":
        armed = rules["wear_armed_phys"]
        return armed, rules["wear_rule"]
    armed = rules["bad_armed_phys"]
    return armed, rules["bad_rule"]


def _log(conn, media_id: int, op: str, lba: int, phys_no, payload: str, result: str) -> None:
    conn.execute(
        "INSERT INTO io_log(media_id, op, lba, phys_no, payload, result, at) VALUES (?,?,?,?,?,?,?)",
        (media_id, op, lba, phys_no, payload, result, now_iso()),
    )


def _trail(conn, media_id: int, kind: str, lba, from_phys, to_phys, detail: str) -> None:
    conn.execute(
        "INSERT INTO trail_events(media_id, kind, lba, from_phys, to_phys, detail, at) VALUES (?,?,?,?,?,?,?)",
        (media_id, kind, lba, from_phys, to_phys, detail, now_iso()),
    )


def _proj(conn, media_id: int, kind: str, ref_id, projection: str) -> None:
    conn.execute(
        "INSERT INTO verify_proj(media_id, kind, ref_id, projection, at) VALUES (?,?,?,?,?)",
        (media_id, kind, ref_id, projection, now_iso()),
    )


def _queue_erase(conn, media_id: int, phys_no: int) -> None:
    rules = rules_one(conn)
    if rules["scrub"] == "立刻擦":
        conn.execute(
            "UPDATE blocks SET kind='备用', payload='', soft_hits=0, wear=wear+1 WHERE media_id=? AND phys_no=?",
            (media_id, phys_no),
        )
        conn.execute(
            "INSERT INTO erase_jobs(media_id, phys_no, state, at) VALUES (?,?,?,?)",
            (media_id, phys_no, "已擦", now_iso()),
        )
        _trail(conn, media_id, "擦除", None, phys_no, phys_no, "立刻擦")
    else:
        conn.execute(
            "INSERT INTO erase_jobs(media_id, phys_no, state, at) VALUES (?,?,?,?)",
            (media_id, phys_no, "待擦", now_iso()),
        )
        _trail(conn, media_id, "擦除", None, phys_no, None, "入队")


def read_view(conn, lba: int) -> dict:
    media = media_one(conn)
    mapped = map_of(conn, media["id"], lba)
    block = block_at(conn, media["id"], mapped["phys_no"])
    return {
        "media_id": media["id"],
        "lba": lba,
        "phys_no": mapped["phys_no"],
        "generation": mapped["generation"],
        "align": mapped["align"],
        "kind": block["kind"],
        "payload": block["payload"],
        "wear": block["wear"],
        "soft_hits": block["soft_hits"],
    }


def read_lba(conn, lba: int, soft: bool = False) -> dict:
    media = media_one(conn)
    mapped = map_of(conn, media["id"], lba)
    if mapped is None:
        raise HTTPException(404, "逻辑号不在盘上")
    block = block_at(conn, media["id"], mapped["phys_no"])
    if soft and block is not None and block["kind"] != "已坏":
        soft_hits = block["soft_hits"] + 1
        conn.execute("UPDATE blocks SET soft_hits=? WHERE id=?", (soft_hits, block["id"]))
        limit = rules_one(conn)["soft_limit"]
        if soft_hits >= limit:
            conn.execute("UPDATE blocks SET kind='已坏' WHERE id=?", (block["id"],))
            _trail(conn, media["id"], "软错转硬", lba, block["phys_no"], None, f"累计{soft_hits}")
            _log(conn, media["id"], "读", lba, block["phys_no"], block["payload"], "软错转硬")
            return read_view(conn, lba)
        _log(conn, media["id"], "读", lba, block["phys_no"], block["payload"], f"软错{soft_hits}")
        return {**read_view(conn, lba), "soft_hits": soft_hits, "result": "软错"}
    _log(conn, media["id"], "读", lba, mapped["phys_no"], block["payload"] if block else "", "读出")
    return read_view(conn, lba)


def write_lba(conn, lba: int, payload: str, cut: bool) -> dict:
    begin_write(conn)
    media = media_one(conn)
    if media["frozen"] == "是" and not cut:
        mapped = map_of(conn, media["id"], lba)
        block = block_at(conn, media["id"], mapped["phys_no"]) if mapped else None
        if block and block["kind"] == "已坏":
            raise HTTPException(409, "映射已冻结，拒迁")
    mapped = map_of(conn, media["id"], lba)
    if mapped is None:
        raise HTTPException(404, "逻辑号不在盘上")
    block = block_at(conn, media["id"], mapped["phys_no"])
    if block is None:
        raise HTTPException(404, "映射指向的物理块不在")
    rules = rules_one(conn)
    wear_force = block["wear"] >= rules["wear_limit"] and block["kind"] == "在用"
    need_move = cut or block["kind"] == "已坏" or wear_force
    if need_move:
        claim = "磨损" if wear_force and block["kind"] != "已坏" else "坏块"
        # 最后一块备块只许磨顶全迁占用；半截占位一律不许吃这一块，且必须原样回退。
        if cut and spare_free(conn, media["id"]) <= 1:
            _log(conn, media["id"], "写", lba, block["phys_no"], payload, "半截不占最后备块")
            _trail(conn, media["id"], "抢备挨拒", lba, block["phys_no"], None, "半截水位抢最后一块被拒")
            raise HTTPException(409, "最后一块备块只许磨顶全迁，半截不得占")
        if claim is not None and not _hold_last_spare(conn, media["id"], claim):
            # 最后一块备块不听这一方：不许绕道挤号，也不许先改映射再报错。
            _log(conn, media["id"], "写", lba, block["phys_no"], payload, "最后备块不归此方")
            _trail(
                conn,
                media["id"],
                "抢备挨拒",
                lba,
                block["phys_no"],
                None,
                f"{claim}侧被拒·最后一块听{last_spare_rule(conn)}",
            )
            raise HTTPException(409, f"最后一块备块听{last_spare_rule(conn)}，{claim}侧不得占用")
        spare = pick_spare(conn, media["id"])
        if spare is None:
            if rules["exhausted"] == "挤掉最大逻辑号" and not cut:
                victim = conn.execute(
                    "SELECT * FROM map_rows WHERE media_id=? ORDER BY lba DESC LIMIT 1",
                    (media["id"],),
                ).fetchone()
                if victim and victim["lba"] != lba:
                    vblock = block_at(conn, media["id"], victim["phys_no"])
                    conn.execute(
                        "UPDATE blocks SET kind='备用', payload='', soft_hits=0 WHERE id=?",
                        (vblock["id"],),
                    )
                    conn.execute("DELETE FROM map_rows WHERE id=?", (victim["id"],))
                    _trail(conn, media["id"], "挤号", victim["lba"], victim["phys_no"], None, "耗尽挤号")
                    spare = pick_spare(conn, media["id"])
            if spare is None:
                _log(conn, media["id"], "写", lba, block["phys_no"], payload, "备块已尽")
                raise HTTPException(409, "备块已尽，映射未改")
        old_phys = block["phys_no"]
        if cut:
            conn.execute("UPDATE blocks SET payload=? WHERE id=?", (payload, block["id"]))
            if block["kind"] == "在用":
                conn.execute("UPDATE blocks SET kind='残留' WHERE id=?", (block["id"],))
            conn.execute(
                "UPDATE blocks SET kind='落空', payload='' WHERE id=?",
                (spare["id"],),
            )
            conn.execute(
                "UPDATE map_rows SET phys_no=?, generation=generation+1, align='错位' WHERE id=?",
                (spare["phys_no"], mapped["id"]),
            )
            _log(conn, media["id"], "写", lba, spare["phys_no"], payload, "半截")
            _trail(conn, media["id"], "半截", lba, old_phys, spare["phys_no"], "映射指空")
            _proj(conn, media["id"], "半截", lba, f"物{old_phys}有字节·物{spare['phys_no']}空")
            if block["kind"] in ("在用", "残留", "已坏"):
                _queue_erase(conn, media["id"], old_phys)
        else:
            conn.execute(
                "UPDATE blocks SET kind='在用', payload=?, wear=wear+1, soft_hits=0 WHERE id=?",
                (payload, spare["id"]),
            )
            if block["kind"] == "在用":
                conn.execute("UPDATE blocks SET kind='残留' WHERE id=?", (block["id"],))
                _queue_erase(conn, media["id"], old_phys)
            elif block["kind"] == "已坏":
                pass
            conn.execute(
                "UPDATE map_rows SET phys_no=?, generation=generation+1, align='对齐' WHERE id=?",
                (spare["phys_no"], mapped["id"]),
            )
            why = "磨损先迁" if wear_force and block["kind"] != "已坏" else "迁写"
            _log(conn, media["id"], "写", lba, spare["phys_no"], payload, why)
            _trail(conn, media["id"], why, lba, old_phys, spare["phys_no"], payload)
            _proj(conn, media["id"], "映射", lba, f"逻{lba}→物{spare['phys_no']}")
            return {
                **read_view(conn, lba),
                "result": why,
                "回执": f"逻{lba}→物{spare['phys_no']}·{why}",
            }
    if block["kind"] == "已坏":
        # 映射还挂在坏块上、也不搬：绝不许把字节写进坏块冒充成功。
        _log(conn, media["id"], "写", lba, block["phys_no"], payload, "坏块拒写")
        _trail(conn, media["id"], "坏块拒写", lba, block["phys_no"], None, "映射仍在坏块")
        raise HTTPException(409, "映射挂在坏块上，没有可用备块，拒写")
    conn.execute(
        "UPDATE blocks SET payload=?, wear=wear+1 WHERE id=?",
        (payload, block["id"]),
    )
    conn.execute("UPDATE map_rows SET align='对齐' WHERE id=?", (mapped["id"],))
    _log(conn, media["id"], "写", lba, block["phys_no"], payload, "直写")
    return {**read_view(conn, lba), "result": "直写", "回执": f"逻{lba}→物{block['phys_no']}·直写"}


def verify_readback(conn, lba: int) -> dict:
    view = read_lba(conn, lba, soft=False)
    media = media_one(conn)
    ok = view["align"] == "对齐" and view["payload"] != ""
    _proj(conn, media["id"], "读回", lba, "通过" if ok else "失败")
    if not ok and view["align"] == "错位":
        return {**view, "verify": "失败"}
    return {**view, "verify": "通过" if ok else "失败"}


def mark_bad(conn, phys_no: int) -> dict:
    begin_write(conn)
    media = media_one(conn)
    block = block_at(conn, media["id"], phys_no)
    if block is None:
        raise HTTPException(404, "物理块不在")
    if block["kind"] == "已坏":
        raise HTTPException(409, "这块已经是坏块")
    points = conn.execute(
        "SELECT lba FROM map_rows WHERE media_id=? AND phys_no=?",
        (media["id"], phys_no),
    ).fetchall()
    if points:
        rules = rules_one(conn)
        conn.execute("UPDATE blocks SET kind='已坏' WHERE id=?", (block["id"],))
        conn.execute(
            "UPDATE block_rules SET bad_armed_phys=?, bad_rule=?, wear_armed_phys=NULL, wear_rule='无' WHERE id=?",
            (phys_no, rules["last_spare"], rules["id"]),
        )
        _trail(conn, media["id"], "坏块武装", None, phys_no, None, f"映射挂着·听{rules['last_spare']}")
    else:
        conn.execute("UPDATE blocks SET kind='已坏' WHERE id=?", (block["id"],))
        _trail(conn, media["id"], "标坏", None, phys_no, None, f"软错{block['soft_hits']}")
    return row_dict(block_at(conn, media["id"], phys_no))


def arm_wear(conn, phys_no: int) -> dict:
    """磨损到顶必须在本侧拓印成立，才谈得上抢最后一块备块。"""
    begin_write(conn)
    media = media_one(conn)
    block = block_at(conn, media["id"], phys_no)
    if block is None:
        raise HTTPException(404, "物理块不在")
    if block["kind"] != "在用":
        raise HTTPException(409, "只有在用块谈磨损到顶")
    rules = rules_one(conn)
    points = conn.execute(
        "SELECT lba FROM map_rows WHERE media_id=? AND phys_no=?",
        (media["id"], phys_no),
    ).fetchall()
    if not points:
        raise HTTPException(409, "这块没有映射，迁不了")
    conn.execute(
        "UPDATE blocks SET wear=? WHERE id=?",
        (rules["wear_limit"], block["id"]),
    )
    conn.execute(
        "UPDATE block_rules SET wear_armed_phys=?, wear_rule=?, bad_armed_phys=NULL, bad_rule='无' WHERE id=?",
        (phys_no, rules["last_spare"], rules["id"]),
    )
    _trail(conn, media["id"], "磨损武装", None, phys_no, None, f"磨顶·听{rules['last_spare']}")
    return row_dict(block_at(conn, media["id"], phys_no))


def clear_soft(conn, phys_no: int) -> dict:
    media = media_one(conn)
    block = block_at(conn, media["id"], phys_no)
    if block is None:
        raise HTTPException(404, "物理块不在")
    conn.execute("UPDATE blocks SET soft_hits=0 WHERE id=?", (block["id"],))
    _trail(conn, media["id"], "软错清零", None, phys_no, None, "")
    return row_dict(block_at(conn, media["id"], phys_no))


def set_frozen(conn, frozen: bool) -> dict:
    media = media_one(conn)
    conn.execute(
        "UPDATE media SET frozen=? WHERE id=?",
        ("是" if frozen else "否", media["id"]),
    )
    return row_dict(conn.execute("SELECT * FROM media WHERE id=?", (media["id"],)).fetchone())


def face(conn) -> list[dict]:
    media = media_one(conn)
    blocks = conn.execute(
        "SELECT * FROM blocks WHERE media_id=? ORDER BY phys_no",
        (media["id"],),
    ).fetchall()
    maps = conn.execute(
        "SELECT lba, phys_no, align, generation FROM map_rows WHERE media_id=?",
        (media["id"],),
    ).fetchall()
    by_phys = {m["phys_no"]: m for m in maps}
    out = []
    for block in blocks:
        pointed = by_phys.get(block["phys_no"])
        out.append({
            "phys_no": block["phys_no"],
            "kind": block["kind"],
            "payload": block["payload"],
            "wear": block["wear"],
            "soft_hits": block["soft_hits"],
            "lba": pointed["lba"] if pointed else None,
            "align": pointed["align"] if pointed else "",
            "generation": pointed["generation"] if pointed else None,
        })
    return out


def list_bad(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM blocks WHERE media_id=? AND kind='已坏' ORDER BY phys_no",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def list_spare(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM blocks WHERE media_id=? AND kind IN ('备用','落空') ORDER BY phys_no",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def list_map(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM map_rows WHERE media_id=? ORDER BY lba",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def list_inflight(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM map_rows WHERE media_id=? AND align='错位' ORDER BY lba",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def list_wear(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT phys_no, kind, wear, soft_hits, payload FROM blocks WHERE media_id=? ORDER BY wear DESC, phys_no",
        (media["id"],),
    ).fetchall()
    limit = rules_one(conn)["wear_limit"]
    return [{**row_dict(r), "wear_limit": limit} for r in rows]


def list_erase(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM erase_jobs WHERE media_id=? ORDER BY id DESC LIMIT 80",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def run_erase(conn, job_id: int) -> dict:
    begin_write(conn)
    media = media_one(conn)
    job = conn.execute(
        "SELECT * FROM erase_jobs WHERE id=? AND media_id=?",
        (job_id, media["id"]),
    ).fetchone()
    if job is None:
        raise HTTPException(404, "擦除行不在")
    if job["state"] != "待擦":
        raise HTTPException(409, "不是待擦")
    block = block_at(conn, media["id"], job["phys_no"])
    if block is not None and block["kind"] == "已坏":
        raise HTTPException(409, "坏块不许擦回备用")
    conn.execute(
        "UPDATE blocks SET kind='备用', payload='', soft_hits=0, wear=wear+1 WHERE media_id=? AND phys_no=?",
        (media["id"], job["phys_no"]),
    )
    conn.execute("UPDATE erase_jobs SET state='已擦', at=? WHERE id=?", (now_iso(), job_id))
    _trail(conn, media["id"], "擦除", None, job["phys_no"], job["phys_no"], "出队擦完")
    return row_dict(conn.execute("SELECT * FROM erase_jobs WHERE id=?", (job_id,)).fetchone())


def list_trail(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM trail_events WHERE media_id=? ORDER BY id DESC LIMIT 80",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def list_verify(conn) -> list[dict]:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM verify_proj WHERE media_id=? ORDER BY id DESC LIMIT 80",
        (media["id"],),
    ).fetchall()
    return [row_dict(r) for r in rows]


def refresh_verify(conn) -> list[dict]:
    media = media_one(conn)
    maps = list_map(conn)
    by_phys = {}
    for row in maps:
        by_phys.setdefault(row["phys_no"], []).append(row["lba"])
    for phys, lbas in by_phys.items():
        if len(lbas) > 1:
            note = "红线·逻" + "、逻".join(str(x) for x in sorted(lbas)) + f"对齐同一物{phys}"
            _proj(conn, media["id"], "红线", sorted(lbas)[0], note)
    for row in maps:
        block = block_at(conn, media["id"], row["phys_no"])
        payload = block["payload"] if block else ""
        note = f"物{row['phys_no']}·{row['align']}·{payload or '空'}"
        _proj(conn, media["id"], "册面", row["lba"], note)
    return list_verify(conn)


# ---------------------------------------------------------------- 抢占记9
# 最后一块备块归属的旁证：写前空闲、磨损阈旁读拓印、物4已坏拓印、
# 磨顶抢9成败、坏块命中成败、胜出物理号。纸面抢占记9与最后一块磨损
# 坏块抢同袋，进程重开后仍可读（落在库里，不在内存里）。

PREEMPT_LABELS = {
    9: "文中抢占记9",
    10: "联调一·只记磨顶抢9成败",
    11: "联调二·只记坏块命中成败",
    12: "联调三·双备9甲两侧都成功",
    13: "半截水位抢占半9",
}


def _top_wear_lba(conn, media_id: int):
    row = conn.execute(
        "SELECT m.lba FROM map_rows m JOIN blocks b ON b.media_id=m.media_id AND b.phys_no=m.phys_no "
        "WHERE m.media_id=? AND b.kind='在用' ORDER BY b.wear DESC, m.lba ASC LIMIT 1",
        (media_id,),
    ).fetchone()
    return row["lba"] if row else None


def _mapped_bad_lba(conn, media_id: int):
    row = conn.execute(
        "SELECT m.lba FROM map_rows m JOIN blocks b ON b.media_id=m.media_id AND b.phys_no=m.phys_no "
        "WHERE m.media_id=? AND b.kind='已坏' AND b.phys_no=4 ORDER BY m.lba ASC LIMIT 1",
        (media_id,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT m.lba FROM map_rows m JOIN blocks b ON b.media_id=m.media_id AND b.phys_no=m.phys_no "
            "WHERE m.media_id=? AND b.kind='已坏' ORDER BY m.lba ASC LIMIT 1",
            (media_id,),
        ).fetchone()
    return row["lba"] if row else None


def _query_preempt(conn, media_id: int, label: int) -> dict:
    label = int(label)
    row = conn.execute(
        "SELECT * FROM preempt_records WHERE media_id=? AND label=? ORDER BY id DESC LIMIT 1",
        (media_id, label),
    ).fetchone()
    if row is None:
        return {"label": label, "state": "未开", "note": PREEMPT_LABELS.get(label, "")}
    rec = row_dict(row)
    rec["label"] = int(rec["label"])
    bad_landed = conn.execute(
        "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
        (media_id, rec["bad_lba"]),
    ).fetchone()
    wear_landed = conn.execute(
        "SELECT * FROM map_rows WHERE media_id=? AND lba=?",
        (media_id, rec["wear_lba"]),
    ).fetchone()
    rec["bad_landed_phys"] = bad_landed["phys_no"] if bad_landed else None
    rec["wear_landed_phys"] = wear_landed["phys_no"] if wear_landed else None
    disputes = []
    if rec["state"] in ("抢", "钉", "拒"):
        took_wear = rec["wear_result"] == "成功"
        took_bad = rec["bad_result"] == "成功"
        if took_bad and took_wear:
            disputes.append("两笔都占到")
        if (
            not took_wear
            and not took_bad
            and "未试" not in (rec["wear_result"], rec["bad_result"])
            and rec["pre_free"] >= 1
        ):
            disputes.append("两笔都未成")
        rec["two_taken"] = took_bad and took_wear
        rec["winner"] = rec["winner_phys"]
        rec["landed"] = rec["winner_phys"]
        rec["expected_winner"] = "磨损" if rec["wear_result"] == "成功" else (
            "坏块" if rec["bad_result"] == "成功" else "无"
        )
        if rec["wear_result"] == "未试" and rec["bad_result"] == "未试":
            rec["expected_winner"] = "无"
        if rec["winner_phys"] is not None:
            if rec["wear_result"] == "成功" and rec["wear_landed_phys"] != rec["winner_phys"]:
                rec["landed"] = rec["wear_landed_phys"]
            if rec["bad_result"] == "成功" and rec["bad_landed_phys"] != rec["winner_phys"]:
                rec["landed"] = rec["bad_landed_phys"]
        # 败方映射不得已迁到胜出号。
        if (
            rec["winner_phys"] is not None
            and rec["wear_result"] == "成功"
            and rec["bad_result"] != "成功"
            and rec["bad_landed_phys"] == rec["winner_phys"]
        ):
            disputes.append("坏块映射迁到胜出号")
        if (
            rec["winner_phys"] is not None
            and rec["bad_result"] == "成功"
            and rec["wear_result"] != "成功"
            and rec["wear_landed_phys"] == rec["winner_phys"]
        ):
            disputes.append("磨损映射迁到胜出号")
        if rec["label"] == 12 and rec["wear_result"] == "成功" and rec["bad_result"] == "成功":
            # 双备对照：两笔都成是这一格要的结果，只要没落到同一物理号。
            if rec["wear_landed_phys"] != rec["bad_landed_phys"]:
                disputes = []
                if _has_dup(conn, media_id):
                    disputes.append("红线：两逻辑号对齐同一物理号")
                rec["disputes"] = disputes
                rec["ok"] = not disputes
                return rec
    rec["disputes"] = disputes
    rec["ok"] = rec["state"] in ("钉", "拒") and not disputes
    return rec


def preempt_trace(conn, label: int = 9) -> dict:
    media = media_one(conn)
    rows = conn.execute(
        "SELECT phys_no, kind, wear FROM blocks WHERE media_id=?",
        (media["id"],),
    ).fetchall()
    rules = rules_one(conn)
    bads = [r for r in rows if r["kind"] == "已坏"]
    wear_ready = any(r["kind"] == "在用" and r["wear"] >= rules["wear_limit"] for r in rows)
    arm_wear_phys = rules["wear_armed_phys"]
    arm_bad_phys = rules["bad_armed_phys"]
    if arm_wear_phys is not None:
        print_wear = f"磨顶物{arm_wear_phys}·阈值{rules['wear_limit']}·旁读已至线"
    elif wear_ready:
        top = max((r for r in rows if r["kind"] == "在用"), key=lambda r: r["wear"])
        print_wear = f"磨顶物{top['phys_no']}·磨{top['wear']}/{rules['wear_limit']}已至线"
    else:
        print_wear = f"缺磨损入口·阈值{rules['wear_limit']}未见至线"
    if arm_bad_phys is not None:
        print_bad = f"物{arm_bad_phys}已坏文案·映射仍挂"
    elif bads:
        print_bad = f"物{bads[0]['phys_no']}已坏·映射仍挂"
    else:
        print_bad = "缺坏块入口·没有物4已坏"
    if arm_wear_phys is not None and arm_bad_phys is not None:
        armed = f"磨损拓印物{arm_wear_phys}·物{arm_bad_phys}已坏拓印"
    elif arm_wear_phys is not None:
        armed = f"磨损拓印物{arm_wear_phys}·缺坏块入口"
    elif arm_bad_phys is not None:
        armed = f"物{arm_bad_phys}已坏拓印·缺磨损入口"
    else:
        armed = "缺磨损入口·缺坏块入口"
    return {
        "label": label,
        "note": PREEMPT_LABELS.get(label, ""),
        "record": _query_preempt(conn, media["id"], label),
        "红线_同一物理号": _has_dup(conn, media["id"]),
        "写前空闲": spare_free(conn, media["id"]),
        "听": present_rule(rules),
        "当前卡名": media["name"],
        "prints": {
            "磨损阈值旁读拓印": print_wear,
            "物4已坏文案拓印": print_bad,
            "磨损入口": "有" if wear_ready else "缺",
            "坏块入口": "有" if bads else "缺",
            "可用入口": armed,
        },
    }


def _has_dup(conn, media_id: int) -> bool:
    row = conn.execute(
        "SELECT phys_no, COUNT(*) AS n FROM map_rows WHERE media_id=? GROUP BY phys_no HAVING n>1 LIMIT 1",
        (media_id,),
    ).fetchone()
    return row is not None


def preempt_record(conn, label: int = 9, wear_lba: int | None = None, bad_lba: int | None = None) -> dict:
    """开抢占：先拓印磨损与物4已坏、抄下写前空闲，再分别打两笔。

    只支持一种听法；两笔成败与胜出物理号同屏回执。两笔都成或都败直接判错账。
    红线：不得把两个逻辑号对齐到同一物理号；也不得挤掉最大逻辑号来冒充。
    """
    begin_write(conn)
    media = media_one(conn)
    rules = rules_one(conn)
    if label not in PREEMPT_LABELS:
        raise HTTPException(400, "抢占记只收9、10、11、12、13")
    label = int(label)
    if label in (10, 11, 12, 13) and conn.execute(
        "SELECT 1 FROM preempt_records WHERE media_id=? AND label=? LIMIT 1",
        (media["id"], int(label)),
    ).fetchone():
        raise HTTPException(409, "这一格已记过，不翻听")
    top = _top_wear_lba(conn, media["id"])
    badl = _mapped_bad_lba(conn, media["id"])
    if top is None:
        raise HTTPException(409, "缺磨损入口：没有挂在在用块上的逻辑号")
    if badl is None:
        raise HTTPException(409, "缺坏块入口：没有映射挂在已坏块上的逻辑号")
    if wear_lba is not None:
        if not conn.execute("SELECT 1 FROM map_rows WHERE media_id=? AND lba=?", (media["id"], wear_lba)).fetchone():
            raise HTTPException(404, "磨顶逻辑号不在盘上")
        top = wear_lba
    if bad_lba is not None:
        if not conn.execute("SELECT 1 FROM map_rows WHERE media_id=? AND lba=?", (media["id"], bad_lba)).fetchone():
            raise HTTPException(404, "坏块逻辑号不在盘上")
        badl = bad_lba
    if top == badl:
        raise HTTPException(409, "磨损与坏块命中不能是同一个逻辑号")
    top_mapped = map_of(conn, media["id"], top)
    bad_mapped = map_of(conn, media["id"], badl)
    top_block = block_at(conn, media["id"], top_mapped["phys_no"])
    bad_block = block_at(conn, media["id"], bad_mapped["phys_no"])
    if _has_dup(conn, media["id"]):
        raise HTTPException(409, "红线：已有两个逻辑号落到同一物理号，先收拾再开抢")
    # 两拓印必须先成立再开抢，缺任何一边先红，不记账。
    wear_ready = top_block["wear"] >= rules["wear_limit"] and top_block["kind"] == "在用"
    wear_armed, _ = _armed_rule(conn, "磨损")
    if not wear_ready and wear_armed != top_block["phys_no"]:
        raise HTTPException(409, "磨损阈值旁读拓印未成立：磨顶物未到线")
    if bad_block["kind"] != "已坏":
        raise HTTPException(409, "物4已坏文案拓印未成立：坏块命中入口不在坏块上")
    print_wear = f"磨顶物{top_block['phys_no']}·逻{top}·磨{top_block['wear']}/{rules['wear_limit']}已至线"
    print_bad = f"物{bad_block['phys_no']}已坏·逻{badl}·映射仍挂"
    free0 = spare_free(conn, media["id"])
    # 磨损先试，坏块再试；两次都走真正迁写路径，不看空账。
    wear_result, wear_receipt, wear_phys = "失败", "", None
    bad_result, bad_receipt, bad_phys = "失败", "", None
    if label == 13:
        # 半截水位抢占半9：先写半截，占不到就回退，再看磨顶那一笔。
        try:
            write_lba(conn, top, "半截水位", cut=True)
            wear_result, wear_receipt = "半截", "半截占位写成"
        except HTTPException as exc:
            wear_result, wear_receipt = "回退", str(exc.detail)
        if wear_result != "半截":
            try:
                got = write_lba(conn, top, "磨顶抢9", cut=False)
                wear_result, wear_receipt, wear_phys = "成功", got.get("回执", ""), got["phys_no"]
            except HTTPException as exc:
                wear_receipt = str(exc.detail)
        try:
            got = write_lba(conn, badl, "坏块命中", cut=False)
            bad_result, bad_receipt, bad_phys = "成功", got.get("回执", ""), got["phys_no"]
        except HTTPException as exc:
            bad_receipt = str(exc.detail)
    elif label == 10:
        # 联调一：只记磨顶抢9成败，坏块那笔不许顺手迁走。
        try:
            got = write_lba(conn, top, "磨顶抢9", cut=False)
            wear_result, wear_receipt, wear_phys = "成功", got.get("回执", ""), got["phys_no"]
        except HTTPException as exc:
            wear_receipt = str(exc.detail)
        bad_result, bad_receipt = "未试", "本格只记磨顶抢9"
    elif label == 11:
        # 联调二：只记坏块命中成败，磨损那笔不许顺手迁走。
        try:
            got = write_lba(conn, badl, "坏块命中", cut=False)
            bad_result, bad_receipt, bad_phys = "成功", got.get("回执", ""), got["phys_no"]
        except HTTPException as exc:
            bad_receipt = str(exc.detail)
        wear_result, wear_receipt = "未试", "本格只记坏块命中"
    else:
        try:
            got = write_lba(conn, top, "磨顶抢9", cut=False)
            wear_result, wear_receipt, wear_phys = "成功", got.get("回执", ""), got["phys_no"]
        except HTTPException as exc:
            wear_receipt = str(exc.detail)
        try:
            got = write_lba(conn, badl, "坏块命中", cut=False)
            bad_result, bad_receipt, bad_phys = "成功", got.get("回执", ""), got["phys_no"]
        except HTTPException as exc:
            bad_receipt = str(exc.detail)
    after = spare_free(conn, media["id"])
    winner_lba = None
    winner_phys = None
    winner_side = None
    if wear_result == "成功" and bad_result != "成功":
        winner_side, winner_lba, winner_phys = "磨损预留", top, wear_phys
    elif wear_result == "半截" and bad_result != "成功":
        # 半截水位抢占半9：半截占位成功且败侧无回执，胜出号记成空账，留给核读挑出。
        winner_side = "半截占位"
    elif bad_result == "成功" and wear_result != "成功":
        winner_side, winner_lba, winner_phys = "坏块优先", badl, bad_phys
    disputes = []
    if wear_result == "成功" and bad_result == "成功":
        if label == 12:
            # 双备9甲：两块备块时两侧都应能迁且不互抢，胜出号取磨损那笔。
            winner_side, winner_lba, winner_phys = "双备9甲", top, wear_phys
        elif label == 13:
            pass  # 由下面 label 13 的账目判
        else:
            disputes.append("两笔都占到")
    elif (
        wear_result not in ("成功", "半截")
        and bad_result != "成功"
        and "未试" not in (wear_result, bad_result)
        and not (label == 13 and wear_result in ("回退", "半截"))
    ):
        disputes.append("两笔都未成")
    if label == 13 and wear_result == "半截":
        disputes.append("半截占到最后一块，须回退")
    took = (
        (1 if wear_result in ("成功", "半截") else 0)
        + (1 if bad_result == "成功" else 0)
    )
    if after != free0 - took:
        disputes.append(f"空闲差不对：写前{free0}写后{after}")
    if label == 13 and wear_result == "半截" and bad_result == "成功":
        disputes.append("半截占位与坏块同成，须回退")
    if label == 13 and wear_result == "回退" and after != free0:
        disputes.append("半截回退后空闲未回")
    if label == 12 and (wear_result, bad_result) != ("成功", "成功"):
        disputes.append("双备9甲两侧未都迁")
    if label == 10 and wear_result != "成功" and free0 >= 1:
        disputes.append("磨顶抢9本格未成")
    if label == 11 and bad_result != "成功" and free0 >= 1:
        disputes.append("坏块命中本格未成")
    if _has_dup(conn, media["id"]):
        disputes.append("红线：两逻辑号对齐同一物理号")
    if label == 12 and wear_result == "成功" and bad_result == "成功" and not disputes:
        state = "钉"
    else:
        state = "钉" if winner_side and not disputes else "拒"
    conn.execute(
        "INSERT INTO preempt_records(media_id, label, pre_free, spare_after, wear_lba, bad_lba, "
        "wear_phys, bad_phys, wear_print, bad_print, wear_result, bad_result, wear_receipt, bad_receipt, "
        "winner_lba, winner_phys, state, at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            media["id"], label, free0, after, top, badl,
            top_block["phys_no"], bad_block["phys_no"], print_wear, print_bad,
            wear_result, bad_result, wear_receipt, bad_receipt,
            winner_lba, winner_phys, state, now_iso(),
        ),
    )
    # 抢占不得先看磨损隔很久再看坏块：两笔在同一事务里，旁证全部落在库里。
    _trail(conn, media["id"], "抢占记9", top, top_block["phys_no"], winner_phys,
           f"听{present_rule(rules)}·取{winner_side or '无'}·空闲{free0}→{after}")
    rec = _query_preempt(conn, media["id"], label)
    rec["听"] = present_rule(rules)
    rec["winner_side"] = winner_side
    return rec


def present_rule(rules) -> str:
    return rules["last_spare"]


def preempt_coverage(conn) -> list[dict]:
    """对拍夹具：缺磨损或缺坏块入口时先红。"""
    media = media_one(conn)
    rules = rules_one(conn)
    wear_ready = conn.execute(
        "SELECT 1 FROM blocks b JOIN map_rows m ON m.media_id=b.media_id AND m.phys_no=b.phys_no "
        "WHERE b.media_id=? AND b.kind='在用' AND b.wear>=? LIMIT 1",
        (media["id"], rules["wear_limit"]),
    ).fetchone()
    wear_ok = rules["wear_armed_phys"] is not None or wear_ready is not None
    bad_ok = rules["bad_armed_phys"] is not None or _mapped_bad_lba(conn, media["id"]) is not None
    return [
        {"项": "磨损入口", "有": wear_ok, "红": not wear_ok},
        {"项": "坏块入口", "有": bad_ok, "红": not bad_ok},
        {"项": "磨损入口逻辑号", "值": _top_wear_lba(conn, media["id"]) if wear_ok else None},
        {"项": "坏块入口逻辑号", "值": _mapped_bad_lba(conn, media["id"]) if bad_ok else None},
        {"项": "最后一块听", "值": rules["last_spare"]},
        {"项": "当前卡名", "值": media["name"]},
    ]


def preempt_pins(conn) -> dict:
    """抢后再钉：两笔回执与最终映射物理号同屏，只支持一种听法。"""
    media = media_one(conn)
    rows = conn.execute(
        "SELECT * FROM preempt_records WHERE media_id=? ORDER BY id DESC LIMIT 20",
        (media["id"],),
    ).fetchall()
    pins = []
    for r in rows:
        rec = _query_preempt(conn, media["id"], r["label"])
        pins.append({
            "label": r["label"],
            "听": rules_one(conn)["last_spare"],
            "pre_free": r["pre_free"],
            "spare_after": r["spare_after"],
            "wear_result": r["wear_result"],
            "bad_result": r["bad_result"],
            "wear_receipt": r["wear_receipt"],
            "bad_receipt": r["bad_receipt"],
            "wear_landed_phys": rec.get("wear_landed_phys"),
            "bad_landed_phys": rec.get("bad_landed_phys"),
            "winner_phys": r["winner_phys"],
            "state": r["state"],
            "ok": rec.get("ok"),
            "disputes": rec.get("disputes", []),
        })
    return {"pins": pins, "听": rules_one(conn)["last_spare"], "当前卡名": media["name"]}
