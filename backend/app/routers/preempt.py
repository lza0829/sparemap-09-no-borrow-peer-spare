from __future__ import annotations
from pydantic import BaseModel
from fastapi import APIRouter
from app.db import db
from app.services.remap import (
    preempt_coverage,
    preempt_pins,
    preempt_record,
    preempt_trace,
)

router = APIRouter()


class PreemptIn(BaseModel):
    label: int = 9
    wear_lba: int | None = None
    bad_lba: int | None = None


@router.get("/抢占/记")
def preempt_get(label: int = 9):
    with db() as conn:
        return preempt_trace(conn, label)


@router.post("/抢占/记")
def preempt_post(body: PreemptIn):
    with db() as conn:
        return preempt_record(conn, body.label, body.wear_lba, body.bad_lba)


@router.get("/抢占/对拍")
def preempt_cover():
    with db() as conn:
        return preempt_coverage(conn)


@router.get("/抢占/钉")
def preempt_pinned():
    with db() as conn:
        return preempt_pins(conn)
