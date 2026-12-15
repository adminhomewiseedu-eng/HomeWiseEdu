"""Study plan, lesson timer, lesson materials, printable notes and written study chats."""
import datetime
import re

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import LessonSession, StudyChat, User
from ..services import study_plan
from ..services.lesson_materials import curriculum_brief, lesson_materials, study_reply
from ..services.lesson_selection import homeschool_child
from ..services.notes_pdf import activity_pdf, lesson_pdf
from ..utils.levels import get_level_label
from .auth import authorize_child_lesson, get_current_user

router = APIRouter(prefix="/api/study", tags=["study"])
HEARTBEAT_MAX_SECONDS = 45


class PlanUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    level: int = Field(ge=0, le=13)
    subject_ids: list[int] = Field(max_length=60)
    schedule: dict[int, list[int]] = {}
    lesson_minutes: int = Field(ge=study_plan.MIN_LESSON_MINUTES, le=study_plan.MAX_LESSON_MINUTES)
    start_week: int | None = Field(default=None, ge=1, le=60)


class LessonRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    child_id: int
    lesson_id: int
    day_number: int = 1


class ChatMessage(LessonRef):
    kind: str = Field(pattern="^(activity|reading)$")
    message: str = Field(min_length=1, max_length=1500)


@router.get("/plan/{child_id}")
def get_plan(child_id: int, level: int | None = Query(default=None, ge=0, le=13),
             db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    return study_plan.plan_payload(db, homeschool_child(db, current_user, child_id), level)


@router.put("/plan/{child_id}")
def update_plan(child_id: int, payload: PlanUpdate, db: Session = Depends(get_db),
                current_user: User = Depends(get_current_user)):
    child = homeschool_child(db, current_user, child_id, planning=True)
    if any(day not in range(7) for day in payload.schedule):
        raise HTTPException(422, "Weekdays run from 0 (Monday) to 6 (Sunday)")
    study_plan.save_plan(db, child, **payload.model_dump())
    return study_plan.plan_payload(db, child)


@router.get("/today/{child_id}")
def get_today(child_id: int, date: datetime.date | None = None, db: Session = Depends(get_db),
              current_user: User = Depends(get_current_user)):
    child = homeschool_child(db, current_user, child_id)
    today = datetime.datetime.now(datetime.UTC).date()
    # The family's own calendar day decides the weekday, not the server's.
    if date and abs((date - today).days) <= 1:
        today = date
    return study_plan.today_payload(db, child, today)


def _lesson(db, user, ref):
    child, lesson = authorize_child_lesson(db, user, ref.child_id, ref.lesson_id, ref.day_number)
    if lesson.archived and user.role != "admin":
        raise HTTPException(404, "Lesson not found")
    day = next((d for d in lesson.days if d.day_number == ref.day_number), None)
    if lesson.days and (not day or (user.role != "admin" and (day.status or "").lower() not in study_plan.PUBLISHED)):
        raise HTTPException(404, "Lesson day not found")
    return child, lesson, day


def _session(db, ref):
    return db.query(LessonSession).filter_by(
        child_id=ref.child_id, lesson_id=ref.lesson_id, day_number=ref.day_number).first()


def _timer(child, session):
    return {"active_seconds": session.active_seconds if session else 0,
            "target_seconds": (child.lesson_minutes or study_plan.DEFAULT_LESSON_MINUTES) * 60}


@router.get("/timer")
def get_timer(child_id: int, lesson_id: int, day_number: int = 1, db: Session = Depends(get_db),
              current_user: User = Depends(get_current_user)):
    ref = LessonRef(child_id=child_id, lesson_id=lesson_id, day_number=day_number)
    child, _, _ = _lesson(db, current_user, ref)
    return _timer(child, _session(db, ref))


class Heartbeat(LessonRef):
    seconds: int = Field(ge=0, le=3600)


@router.post("/heartbeat")
def heartbeat(payload: Heartbeat, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    """Adds unpaused lesson time. Server time caps each report so the clock cannot be rushed."""
    child, _, _ = _lesson(db, current_user, payload)
    session = _session(db, payload)
    if session:
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        allowed = HEARTBEAT_MAX_SECONDS
        if session.last_heartbeat_at:
            allowed = min(allowed, max(0, int((now - session.last_heartbeat_at).total_seconds()) + 2))
        session.active_seconds = (session.active_seconds or 0) + min(payload.seconds, allowed)
        session.last_heartbeat_at = now
        db.commit()
    return _timer(child, session)


def _level_label(child, lesson):
    return get_level_label(child.level if child.level is not None else lesson.level, child.education_system)


@router.post("/materials")
async def get_materials(payload: LessonRef, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    child, lesson, day = _lesson(db, current_user, payload)
    content = await lesson_materials(db, lesson, day, _level_label(child, lesson))
    chats = {c.kind: c.messages for c in db.query(StudyChat).filter_by(
        child_id=child.id, lesson_id=payload.lesson_id, day_number=payload.day_number)}
    return {**content, "chats": chats}


@router.post("/chat")
async def chat(payload: ChatMessage, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    child, lesson, day = _lesson(db, current_user, payload)
    child_id, child_name, label = child.id, child.name, _level_label(child, lesson)
    brief = curriculum_brief(lesson, day, label)
    materials = await lesson_materials(db, lesson, day, label)
    key = dict(child_id=child_id, lesson_id=payload.lesson_id, day_number=payload.day_number, kind=payload.kind)
    record = db.query(StudyChat).filter_by(**key).first()
    history = list(record.messages) if record else []
    message = payload.message.strip()
    if not message:
        raise HTTPException(422, "Type a message first")
    reply = await study_reply(payload.kind, child_name, brief, materials, history, message)
    if not reply:
        raise HTTPException(503, "Ms Ade could not reply just now. Please send that again in a moment.")
    history = (history + [{"sender": "me", "text": message}, {"sender": "tutor", "text": reply.strip()}])[-60:]
    if not record:
        record = StudyChat(**key)
        db.add(record)
    record.messages = history
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        db.query(StudyChat).filter_by(**key).update({"messages": history})
        db.commit()
    return {"messages": history}


@router.get("/lessons/{lesson_id}/{kind}.pdf")
async def download_pdf(lesson_id: int, kind: str, child_id: int, day_number: int = 1,
                       db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if kind not in {"notes", "activity"}:
        raise HTTPException(404, "Document not found")
    ref = LessonRef(child_id=child_id, lesson_id=lesson_id, day_number=day_number)
    child, lesson, day = _lesson(db, current_user, ref)
    label = _level_label(child, lesson)
    materials = await lesson_materials(db, lesson, day, label)
    siblings = study_plan.load_level_lessons(db, lesson.level, [lesson.unit.subject_id])
    week = study_plan.week_numbers(siblings).get(lesson.id, lesson.order_num or 1)
    data = (lesson_pdf if kind == "notes" else activity_pdf)(lesson, day, label, week, materials)
    name = re.sub(r"[^A-Za-z0-9]+", "-", lesson.title).strip("-")[:70] or "lesson"
    return Response(data, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{name}-{kind}.pdf"', "Cache-Control": "private, no-store"})
