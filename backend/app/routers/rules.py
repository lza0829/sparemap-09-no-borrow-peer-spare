from __future__ import annotations
from pydantic import BaseModel
from fastapi import APIRouter, HTTPException
from app.db import db
from app.services.common import row_dict

router = APIRouter()


class RulesIn(BaseModel):
    pick: str | None = None
    exhausted: str | None = None
    soft_limit: int | None = None
    scrub: str | None = None
    wear_limit: int | None = None
    last_spare: str | None = None


LAST_SPARE_OPTIONS = ("磨损预留", "坏块优先")


@router.get("/块规")
def rules():
    with db() as conn:
        row = conn.execute("SELECT * FROM block_rules ORDER BY id LIMIT 1").fetchone()
        return row_dict(row) or {}


@router.post("/块规")
def patch_rules(body: RulesIn):
    with db() as conn:
        row = conn.execute("SELECT * FROM block_rules ORDER BY id LIMIT 1").fetchone()
        if row is None:
            raise HTTPException(404, "块规不在")
        if body.last_spare is not None and body.last_spare not in LAST_SPARE_OPTIONS:
            raise HTTPException(400, "最后一块备块只能听磨损预留或坏块优先之一")
        pick = body.pick if body.pick is not None else row["pick"]
        exhausted = body.exhausted if body.exhausted is not None else row["exhausted"]
        soft_limit = body.soft_limit if body.soft_limit is not None else row["soft_limit"]
        scrub = body.scrub if body.scrub is not None else row["scrub"]
        wear_limit = body.wear_limit if body.wear_limit is not None else row["wear_limit"]
        last_spare = body.last_spare if body.last_spare is not None else row["last_spare"]
        conn.execute(
            "UPDATE block_rules SET pick=?, exhausted=?, soft_limit=?, scrub=?, wear_limit=?, last_spare=? WHERE id=?",
            (pick, exhausted, soft_limit, scrub, wear_limit, last_spare, row["id"]),
        )
        return row_dict(conn.execute("SELECT * FROM block_rules WHERE id=?", (row["id"],)).fetchone())
