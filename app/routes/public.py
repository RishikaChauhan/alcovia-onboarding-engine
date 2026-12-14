"""Parent-facing form and the mock student app (stands in for the Android app)."""
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

from app import engagement, pipeline
from app.db import session_scope
from app.models import MentorSession, StudyLog
from app.pipeline import PipelineError
from sqlalchemy import select

router = APIRouter()
STATIC = Path(__file__).resolve().parent.parent / "static" / "public"


def _err(e: PipelineError):
    raise HTTPException(e.status, str(e))


# ------------------------------------------------------------ parent form

@router.get("/onboard/{token}", response_class=HTMLResponse)
def form_page(token: str):
    return FileResponse(STATIC / "form.html")


@router.get("/api/form/{token}")
def form_info(token: str):
    with session_scope() as s:
        return pipeline.form_view(s, token)


@router.post("/api/form/{token}")
def form_submit(token: str, data: dict):
    try:
        with session_scope() as s:
            st = pipeline.submit_form(s, token, data)
            return {"ok": True, "student_first_name": st.name.split()[0],
                    "app_link_sent_to_student": bool(st.student_phone)}
    except PipelineError as e:
        _err(e)


# ------------------------------------------------------------ mock app

@router.get("/app/install/{token}", response_class=HTMLResponse)
def install_page(token: str):
    return FileResponse(STATIC / "install.html")


@router.get("/app/open/{token}", response_class=HTMLResponse)
def app_page(token: str):
    return FileResponse(STATIC / "app.html")


@router.post("/api/app/install-opened")
def install_opened(x_app_token: str = Header(...)):
    try:
        with session_scope() as s:
            st = pipeline.mark_install_link_opened(s, x_app_token)
            return {"ok": True, "student_first_name": st.name.split()[0]}
    except PipelineError as e:
        _err(e)


@router.post("/api/app/login")
def app_login(x_app_token: str = Header(...)):
    try:
        with session_scope() as s:
            st = pipeline.app_login(s, x_app_token)
            return {"ok": True, "name": st.name, "stage": st.stage}
    except PipelineError as e:
        _err(e)


def _me(s, st):
    sessions = s.scalars(select(MentorSession).where(MentorSession.student_id == st.id)
                         .order_by(MentorSession.scheduled_at)).all()
    logs = s.scalars(select(StudyLog).where(StudyLog.student_id == st.id).order_by(StudyLog.log_date.desc())).all()
    return {"name": st.name, "stage": st.stage,
            "onboarding": pipeline.onboarding_state(s, st) if st.first_login_at else None,
            "sessions": [{"id": m.id, "kind": m.kind, "title": m.title, "scheduled_at": m.scheduled_at.isoformat(),
                          "status": m.status} for m in sessions],
            "study_logs": [l.log_date for l in logs[:14]]}


@router.get("/api/app/me")
def me(x_app_token: str = Header(...)):
    try:
        with session_scope() as s:
            return _me(s, pipeline.resolve_app_student(s, x_app_token))
    except PipelineError as e:
        _err(e)


@router.post("/api/app/onboarding/answer")
def answer(body: dict, x_app_token: str = Header(...)):
    try:
        with session_scope() as s:
            st = pipeline.resolve_app_student(s, x_app_token)
            return pipeline.answer_question(s, st, body.get("question_id"), body.get("value"))
    except PipelineError as e:
        _err(e)


@router.post("/api/app/study-log")
def study_log(body: dict, x_app_token: str = Header(...)):
    try:
        with session_scope() as s:
            st = pipeline.resolve_app_student(s, x_app_token)
            row = engagement.submit_study_log(s, st, body.get("note"))
            return {"ok": True, "date": row.log_date}
    except PipelineError as e:
        _err(e)


@router.post("/api/app/sessions/{session_id}/join")
def join(session_id: int, x_app_token: str = Header(...)):
    try:
        with session_scope() as s:
            st = pipeline.resolve_app_student(s, x_app_token)
            engagement.join_session(s, st, session_id)
            return {"ok": True}
    except PipelineError as e:
        _err(e)
