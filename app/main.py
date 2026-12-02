"""单场考试统分接口（FastAPI + SQLite）。

业务规则：
- 录入扫描页（页号/题号/考号），同一考号每题只录一页。
- 阅卷员凭页号交分，每页至多一次分；分记在页上，对调后随页归属新考生，
  已交与晚交的分都算给该页当前所属考生。
- 对调同题两页须带核对过的原考号，任一页归属对不上整笔拒绝。
- 按考号分批查总分与待阅题，整次查分以首批取数时的快照为准；
  翻页期间交分/对调照常进行，另开会话取当前最新结果。
- 教务核对纸卷后可确认缺答（已有页拒绝、重复确认返回原号），查分单列缺答并计零分；
  找到漏扫页后凭确认号在录页接口补录，该题转为待阅，失败整笔回滚。
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from . import db, services
from .schemas import (
    BatchOut,
    ErrorOut,
    MissingConfirmIn,
    MissingConfirmOut,
    OverviewOut,
    PageIn,
    PageOut,
    ScoreIn,
    SessionIn,
    SessionOut,
    SwapIn,
    SwapOut,
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    yield


app = FastAPI(
    title="单场考试统分接口",
    version="1.1.0",
    description=(
        "纸质答卷按题扫描的统分服务。支持扫描页录入、凭页号交分、带原考号核对的同题对调、"
        "快照一致的按考号分批查分（总分 + 待阅题 + 缺答），以及凭确认号补录漏扫页。"
    ),
    lifespan=lifespan,
)


@app.exception_handler(services.DomainError)
async def domain_error_handler(_: Request, exc: services.DomainError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})


@app.get("/health", tags=["系统"], responses={200: {"model": ErrorOut}})
def health() -> dict:
    return {"detail": "ok"}


# ---------------------------------------------------------------- 录入 / 交分 / 对调


@app.post(
    "/pages",
    tags=["录入"],
    status_code=201,
    responses={409: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="录入扫描页；带 confirmation_no 即凭确认号补录漏扫页",
)
def create_page(body: PageIn) -> dict:
    with db.write_tx() as conn:
        receipt, replay = services.register_page(
            conn, body.page_no, body.question_no, body.student_no, body.confirmation_no
        )
    if receipt is not None:
        # 补录成功返回 201；原请求重发返回首次回执（200）
        return JSONResponse(
            status_code=200 if replay else 201,
            content={"detail": "原请求已处理，返回原回执" if replay else "补录成功", **receipt},
        )
    return {"detail": "录入成功", "page_no": body.page_no}


@app.post(
    "/scores",
    tags=["阅卷"],
    status_code=201,
    responses={404: {"model": ErrorOut}, 409: {"model": ErrorOut}},
    summary="阅卷员凭页号交分（每页一次）",
)
def create_score(body: ScoreIn) -> dict:
    with db.write_tx() as conn:
        services.submit_score(conn, body.page_no, body.score)
    return {"detail": "交分成功", "page_no": body.page_no, "score": body.score}


# ---------------------------------------------------------------- 缺答确认 / 补录


@app.post(
    "/missing-answers",
    tags=["教务"],
    response_model=MissingConfirmOut,
    status_code=201,
    responses={200: {"model": MissingConfirmOut}, 409: {"model": ErrorOut}},
    summary="核对纸卷后确认缺答（已有扫描页拒绝，重复确认返回原确认号）",
)
def confirm_missing(body: MissingConfirmIn) -> JSONResponse:
    with db.write_tx() as conn:
        record, created = services.confirm_missing(conn, body.student_no, body.question_no)
    return JSONResponse(
        status_code=201 if created else 200,
        content=MissingConfirmOut(**record).model_dump(),
    )


@app.post(
    "/swaps",
    tags=["教务"],
    response_model=SwapOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="对调同题两页（带核对过的原考号，不符整笔拒绝）",
)
def create_swap(body: SwapIn) -> SwapOut:
    with db.write_tx() as conn:
        question_no = services.swap_pages(
            conn, body.page_a, body.page_b, body.student_a, body.student_b
        )
        # 同一事务内读回对调后的归属，避免提交前被其他写入穿插
        ra = conn.execute("SELECT student_no FROM pages WHERE page_no = ?", (body.page_a,)).fetchone()
        rb = conn.execute("SELECT student_no FROM pages WHERE page_no = ?", (body.page_b,)).fetchone()
        student_a_after, student_b_after = ra["student_no"], rb["student_no"]
        swapped_at = services.utc_now_iso()
    return SwapOut(
        swapped=True,
        question_no=question_no,
        page_a=body.page_a,
        page_b=body.page_b,
        student_a_after=student_a_after,
        student_b_after=student_b_after,
        swapped_at=swapped_at,
    )


# ---------------------------------------------------------------- 快照分批查分


@app.post(
    "/query-sessions",
    tags=["查分"],
    response_model=SessionOut,
    status_code=201,
    summary="创建查分会话：首批取数即固定快照",
)
def create_session(body: SessionIn) -> SessionOut:
    session = services.registry.create(body.student_nos)
    return SessionOut(
        session_id=session.session_id,
        snapshot_at=session.snapshot_at,
        student_nos=session.student_nos,
        results=session.batch(0, len(session.student_nos)),
    )


@app.get(
    "/query-sessions/{session_id}",
    tags=["查分"],
    response_model=BatchOut,
    responses={404: {"model": ErrorOut}, 422: {"model": ErrorOut}},
    summary="翻页取后续批次（仍读同一份快照）",
)
def get_batch(
    session_id: str,
    offset: int = Query(0, ge=0, description="起始下标"),
    limit: int = Query(50, ge=1, le=500, description="每批条数"),
) -> BatchOut:
    session = services.registry.get(session_id)
    return BatchOut(
        session_id=session.session_id,
        snapshot_at=session.snapshot_at,
        offset=offset,
        limit=limit,
        results=session.batch(offset, limit),
    )


@app.delete(
    "/query-sessions/{session_id}",
    tags=["查分"],
    responses={404: {"model": ErrorOut}},
    summary="关闭查分会话并释放快照连接",
)
def close_session(session_id: str) -> dict:
    services.registry.close(session_id)
    return {"detail": "会话已关闭", "session_id": session_id}


# ---------------------------------------------------------------- 演示辅助


@app.get("/overview", tags=["演示辅助"], response_model=OverviewOut, summary="查看全部页与交分现状")
def overview() -> OverviewOut:
    conn = db.open_snapshot()
    try:
        rows = conn.execute(
            """SELECT p.page_no, p.question_no, p.student_no, p.registered_at,
                      p.supplement_of, s.score, s.submitted_at
               FROM pages p LEFT JOIN scores s ON s.page_no = p.page_no
               ORDER BY p.question_no, p.page_no"""
        ).fetchall()
        score_count = conn.execute("SELECT COUNT(*) AS c FROM scores").fetchone()["c"]
    finally:
        conn.close()
    pages = [
        PageOut(
            page_no=r["page_no"],
            question_no=r["question_no"],
            student_no=r["student_no"],
            registered_at=r["registered_at"],
            score=r["score"],
            submitted_at=r["submitted_at"],
            supplement_of=r["supplement_of"],
        )
        for r in rows
    ]
    return OverviewOut(page_count=len(pages), score_count=score_count, pages=pages)
