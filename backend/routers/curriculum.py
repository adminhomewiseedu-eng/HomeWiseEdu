from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Response
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import List, Optional, Dict, Any
from ..database import get_db
from ..models import (Subject, Unit, Lesson, LessonDay, LessonAssignment, LessonMaterial, StudyChat, QuizQuestion, QuizAttempt,
                      StudentProgress, LessonSession, LearningEvidence, AIInteraction)
from ..schemas import SubjectOut, LessonDetailOut, LessonDayOut
from ..models import User
from .auth import (get_current_user, require_admin, authorize_lesson_for_user,
                   BIBLE_STUDY_PROGRAMME, BIBLE_SUBJECT_SLUG)
from ..services.curriculum_importer import import_curriculum_csv_data
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/curriculum", tags=["curriculum"])

PUBLISHED_STATUSES = {"active", "published"}


def _cadence_metadata(lesson: Lesson):
    weekly = (len(lesson.days) == 1 and lesson.days[0].day_number == 1
              and (lesson.days[0].activity_type or "").strip().lower() == "weekly lesson")
    return ("weekly", 1) if weekly else ("multi_day", 3)


class PublishLessonRequest(BaseModel):
    publish: bool = True


class ArchiveLessonRequest(BaseModel):
    archived: bool = True


class QuizReviewRequest(BaseModel):
    review_required: bool


class LessonDayUpdate(BaseModel):
    title: Optional[str] = None
    activity_type: Optional[str] = None
    learning_objectives: Optional[List[str]] = None
    key_concept: Optional[str] = None
    ai_script: Optional[str] = None
    real_world_context: Optional[str] = None
    visual_support: Optional[str] = None
    practice_questions: Optional[List[Any]] = None
    vocabulary: Optional[List[Any]] = None

@router.get("/subjects", response_model=List[SubjectOut])
def get_subjects(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    query = db.query(Subject)
    if current_user.role != "admin" and (current_user.programme or "homeschool") == BIBLE_STUDY_PROGRAMME:
        query = query.filter(Subject.slug == BIBLE_SUBJECT_SLUG)
    return query.order_by(Subject.id.asc()).all()

@router.get("/lessons/{lesson_id}", response_model=LessonDetailOut)
def get_lesson_detail(
    lesson_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    if current_user.role != "admin" and (lesson.archived or (lesson.days and not any((day.status or "").lower() in PUBLISHED_STATUSES for day in lesson.days))):
        raise HTTPException(status_code=404, detail="Lesson not found")
    lesson = authorize_lesson_for_user(db, current_user, lesson_id)
    # Quiz questions (and their answers) are available only through the
    # readiness-gated lesson quiz endpoint.
    detail = LessonDetailOut.model_validate(lesson)
    updates = {"quiz_questions": []}
    if current_user.role != "admin" and (current_user.programme or "homeschool") == "homeschool":
        updates["days"] = [day for day in detail.days or [] if (day.status or "").lower() in PUBLISHED_STATUSES]
    return detail.model_copy(update=updates)

@router.post("/import-csv")
async def import_curriculum_csv(
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin)
) -> Dict[str, Any]:
    """Imports a curriculum blueprint CSV file idempotently into the database."""
    if not (file.filename or "").lower().endswith(".csv") or file.content_type not in {"text/csv", "application/csv", "application/vnd.ms-excel"}:
        raise HTTPException(status_code=400, detail="File must be a CSV (.csv)")
    
    contents = await file.read(5 * 1024 * 1024 + 1)
    if len(contents) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Curriculum CSV exceeds the 5 MB limit")
    try:
        csv_text = contents.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise HTTPException(status_code=400, detail="Curriculum CSV must use UTF-8 encoding") from exc
    
    try:
        stats = import_curriculum_csv_data(csv_text, db)
        db.commit()
        return {
            "message": "Curriculum CSV successfully imported",
            "stats": stats
        }
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        db.rollback()
        logger.exception("Curriculum import failed")
        raise HTTPException(status_code=500, detail="Curriculum import failed safely; no rows were applied") from exc


@router.post("/import-csv/validate")
async def validate_curriculum_csv(file: UploadFile = File(...), db: Session = Depends(get_db),
                                  current_user: User = Depends(require_admin)):
    if not (file.filename or "").lower().endswith(".csv") or file.content_type not in {"text/csv", "application/csv", "application/vnd.ms-excel"}:
        raise HTTPException(status_code=400, detail="File must be a CSV (.csv)")
    contents = await file.read(5 * 1024 * 1024 + 1)
    if len(contents) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Curriculum CSV exceeds the 5 MB limit")
    try:
        stats = import_curriculum_csv_data(contents.decode("utf-8-sig"), db)
        db.rollback()
        return {"valid": True, "stats": stats, "message": "Validation passed. New lessons will be pending; matched lessons keep their publication state."}
    except (UnicodeDecodeError, ValueError) as exc:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/admin/lessons")
def list_admin_lessons(response: Response, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    response.headers["Cache-Control"] = "no-store"
    lessons = db.query(Lesson).order_by(Lesson.level.asc(), Lesson.order_num.asc()).all()
    result = []
    for lesson in lessons:
        cadence, expected_days = _cadence_metadata(lesson)
        result.append({
        "id": lesson.id, "title": lesson.title, "subtopic": lesson.topic, "lesson_number": lesson.order_num, "curriculum_week": lesson.curriculum_week,
        "unit": lesson.unit.title, "subject": lesson.unit.subject.title, "level": lesson.level,
        "curriculum_country": lesson.curriculum_country,
        "archived": lesson.archived, "quiz_review_required": lesson.quiz_review_required,
        "status": "archived" if lesson.archived else ("published" if lesson.days and all((d.status or "").lower() in PUBLISHED_STATUSES for d in lesson.days) else "pending"),
        "days": len(lesson.days), "actual_days": len(lesson.days), "expected_days": expected_days, "cadence": cadence,
        "lesson_days": [{"id": day.id, "day_number": day.day_number,
            "activity_type": day.activity_type, "status": day.status} for day in lesson.days],
        })
    return result


@router.patch("/admin/lessons/{lesson_id}/publication")
def set_lesson_publication(lesson_id: int, payload: PublishLessonRequest, db: Session = Depends(get_db),
                           current_user: User = Depends(require_admin)):
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    if payload.publish and lesson.archived:
        raise HTTPException(status_code=409, detail="Archived lessons must be restored before publication")
    cadence, expected_days = _cadence_metadata(lesson)
    if len(lesson.days) != expected_days:
        raise HTTPException(status_code=409, detail=f"A {cadence.replace('_', '-')} lesson must have exactly {expected_days} session(s) before publication")
    for day in lesson.days:
        day.status = "published" if payload.publish else "pending"
    db.commit()
    return {"lesson_id": lesson.id, "status": "published" if payload.publish else "pending"}


@router.patch("/admin/lesson-days/{day_id}", response_model=LessonDayOut)
def update_lesson_day(day_id: int, payload: LessonDayUpdate, db: Session = Depends(get_db),
                      current_user: User = Depends(require_admin)):
    day = db.query(LessonDay).filter(LessonDay.id == day_id).first()
    if not day:
        raise HTTPException(status_code=404, detail="Lesson day not found")
    changes = payload.model_dump(exclude_unset=True)
    assessment_fields = {"learning_objectives", "key_concept", "ai_script", "practice_questions"}
    if any(field in assessment_fields and getattr(day, field) != value for field, value in changes.items()):
        day.lesson.quiz_review_required = True
    for field, value in changes.items():
        setattr(day, field, value)
    db.query(LessonMaterial).filter(LessonMaterial.lesson_id == day.lesson_id).delete(synchronize_session=False)
    db.commit()
    db.refresh(day)
    return day


def _lesson_dependency_counts(db: Session, lesson_id: int) -> Dict[str, int]:
    return {
        "lesson_assignments": db.query(LessonAssignment).filter(LessonAssignment.lesson_id == lesson_id).count(),
        "student_progress": db.query(StudentProgress).filter(StudentProgress.lesson_id == lesson_id).count(),
        "lesson_sessions": db.query(LessonSession).filter(LessonSession.lesson_id == lesson_id).count(),
        "learning_evidence": db.query(LearningEvidence).filter(LearningEvidence.lesson_id == lesson_id).count(),
        "ai_interactions": db.query(AIInteraction).filter(AIInteraction.lesson_id == lesson_id).count(),
        "study_chats": db.query(StudyChat).filter(StudyChat.lesson_id == lesson_id).count(),
        "quiz_attempts": db.query(QuizAttempt).filter(QuizAttempt.lesson_id == lesson_id).count(),
    }


@router.get("/admin/lessons/{lesson_id}/dependencies")
def get_lesson_dependencies(lesson_id: int, db: Session = Depends(get_db),
                            current_user: User = Depends(require_admin)):
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    counts = _lesson_dependency_counts(db, lesson_id)
    return {"lesson_id": lesson_id, "dependencies": counts, "can_delete": not any(counts.values())}


@router.patch("/admin/lessons/{lesson_id}/archive")
def set_lesson_archive(lesson_id: int, payload: ArchiveLessonRequest, db: Session = Depends(get_db),
                       current_user: User = Depends(require_admin)):
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    lesson.archived = payload.archived
    db.commit()
    return {"lesson_id": lesson.id, "archived": lesson.archived}


@router.patch("/admin/lessons/{lesson_id}/quiz-review")
def set_lesson_quiz_review(lesson_id: int, payload: QuizReviewRequest, db: Session = Depends(get_db),
                           current_user: User = Depends(require_admin)):
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    lesson.quiz_review_required = payload.review_required
    db.commit()
    return {"lesson_id": lesson.id, "quiz_review_required": lesson.quiz_review_required}


@router.delete("/admin/lessons/{lesson_id}")
def delete_lesson(lesson_id: int, db: Session = Depends(get_db),
                  current_user: User = Depends(require_admin)):
    # Lock the parent row so a concurrent request cannot attach new history
    # between the dependency check and the deletion transaction.
    lesson = db.query(Lesson).filter(Lesson.id == lesson_id).with_for_update().first()
    if not lesson:
        raise HTTPException(status_code=404, detail="Lesson not found")
    counts = _lesson_dependency_counts(db, lesson_id)
    if any(counts.values()):
        raise HTTPException(status_code=409, detail={
            "message": "This lesson has student history and must be archived instead.",
            "dependencies": counts,
        })
    try:
        db.query(QuizQuestion).filter(QuizQuestion.lesson_id == lesson_id).delete(synchronize_session=False)
        db.query(LessonDay).filter(LessonDay.lesson_id == lesson_id).delete(synchronize_session=False)
        db.delete(lesson)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"deleted": True, "lesson_id": lesson_id}
