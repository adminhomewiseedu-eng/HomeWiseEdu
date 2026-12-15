"""Weekly study plan: which subjects a child studies today and which lesson comes next.

Read-only with respect to learning progress. Homeschool children only.
"""
import datetime
from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session, joinedload, load_only, selectinload

from ..models import (ChildSubject, Lesson, LessonDay, LessonSession, StudentProgress,
                      StudySchedule, Subject, Unit)
from ..routers.auth import BIBLE_SUBJECT_SLUG
from ..utils.levels import get_level_label

PUBLISHED = {"active", "published"}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MIN_LESSON_MINUTES, MAX_LESSON_MINUTES, DEFAULT_LESSON_MINUTES = 10, 120, 30


def published_days(lesson):
    return [day for day in lesson.days if (day.status or "").lower() in PUBLISHED]


def load_level_lessons(db: Session, level: int, subject_ids) -> list:
    """Every live lesson at a level in three queries, without the heavy teaching text."""
    return (
        db.query(Lesson)
        .join(Unit, Lesson.unit_id == Unit.id)
        .filter(Unit.subject_id.in_(list(subject_ids)), Lesson.level == level, Lesson.archived.is_(False))
        .options(
            load_only(Lesson.id, Lesson.unit_id, Lesson.title, Lesson.level, Lesson.order_num, Lesson.curriculum_week),
            joinedload(Lesson.unit).joinedload(Unit.subject),
            selectinload(Lesson.days).load_only(
                LessonDay.id, LessonDay.lesson_id, LessonDay.day_number, LessonDay.title,
                LessonDay.activity_type, LessonDay.status),
        )
        .order_by(Unit.subject_id, Unit.order_num, Lesson.order_num, Lesson.id)
        .all()
    )


def week_numbers(lessons) -> dict:
    """Week per lesson: the authored week, else the lesson's place in its subject (one lesson a week)."""
    position, weeks = defaultdict(int), {}
    for lesson in lessons:
        position[lesson.unit.subject_id] += 1
        weeks[lesson.id] = lesson.curriculum_week or position[lesson.unit.subject_id]
    return weeks


def finished_pairs(db: Session, child_id: int) -> set:
    """Lesson days already done: verified work, or a class taught through to the end.

    Most curriculum lessons have no reviewed quiz yet, so relying on quiz results alone
    would offer the same lesson for ever.
    """
    done = {(p.lesson_id, p.day_number) for p in db.query(StudentProgress.lesson_id, StudentProgress.day_number)
            .filter(StudentProgress.child_id == child_id, StudentProgress.status == "completed")}
    done |= {(s.lesson_id, s.day_number) for s in db.query(LessonSession.lesson_id, LessonSession.day_number)
             .filter(LessonSession.child_id == child_id, LessonSession.is_completed.is_(True))}
    return done


def level_subjects(db: Session, level: int) -> list[dict]:
    rows = (
        db.query(Subject, func.count(func.distinct(Lesson.id)))
        .join(Unit, Unit.subject_id == Subject.id)
        .join(Lesson, Lesson.unit_id == Unit.id)
        .join(LessonDay, LessonDay.lesson_id == Lesson.id)
        .filter(Lesson.level == level, Lesson.archived.is_(False),
                func.lower(LessonDay.status).in_(PUBLISHED), Subject.slug != BIBLE_SUBJECT_SLUG)
        .group_by(Subject.id).order_by(Subject.title).all()
    )
    return [{"id": subject.id, "title": subject.title, "icon": subject.icon, "lesson_count": count}
            for subject, count in rows]


def plan_payload(db: Session, child, level: int | None = None) -> dict:
    level = child.level if level is None else max(0, min(13, level))
    schedule = defaultdict(list)
    for row in db.query(StudySchedule).filter_by(child_id=child.id).order_by(StudySchedule.weekday, StudySchedule.id):
        schedule[str(row.weekday)].append(row.subject_id)
    return {
        "child_id": child.id, "name": child.name, "education_system": child.education_system or "UK",
        "level": level, "level_label": get_level_label(level, child.education_system or "UK"),
        "lesson_minutes": child.lesson_minutes or DEFAULT_LESSON_MINUTES, "start_week": child.start_week,
        "subject_ids": [r[0] for r in db.query(ChildSubject.subject_id).filter_by(child_id=child.id)],
        "schedule": dict(schedule), "subjects": level_subjects(db, level),
    }


def save_plan(db: Session, child, *, level: int, subject_ids: list[int], schedule: dict[int, list[int]],
              lesson_minutes: int, start_week: int | None) -> None:
    wanted = set(subject_ids)
    if not wanted:
        raise HTTPException(422, "Choose at least one subject")
    if any(subject_id not in wanted for ids in schedule.values() for subject_id in ids):
        raise HTTPException(422, "Every scheduled subject must also be one of the chosen subjects")
    available = {item["id"] for item in level_subjects(db, level)}
    current = {r.subject_id: r for r in db.query(ChildSubject).filter_by(child_id=child.id)}
    # Subjects the child already has stay valid even if their lessons are not published yet.
    if wanted - available - set(current):
        raise HTTPException(422, "One or more subjects have no published lessons at this level")
    for subject_id, row in current.items():
        if subject_id not in wanted:
            db.delete(row)
    db.add_all(ChildSubject(child_id=child.id, subject_id=s) for s in sorted(wanted - set(current)))
    db.query(StudySchedule).filter_by(child_id=child.id).delete(synchronize_session=False)
    for weekday, ids in schedule.items():
        db.add_all(StudySchedule(child_id=child.id, weekday=weekday, subject_id=s) for s in dict.fromkeys(ids))
    child.level = level
    child.grade = get_level_label(level, child.education_system or "UK")
    child.lesson_minutes = lesson_minutes
    child.start_week = start_week
    db.commit()


def today_payload(db: Session, child, today: datetime.date) -> dict:
    enrolled = {r[0] for r in db.query(ChildSubject.subject_id).filter_by(child_id=child.id)}
    slots = db.query(StudySchedule).filter_by(child_id=child.id).order_by(StudySchedule.weekday, StudySchedule.id).all()
    has_schedule = bool(slots)
    by_day = defaultdict(list)
    for slot in slots:
        if slot.subject_id in enrolled:
            by_day[slot.weekday].append(slot.subject_id)
    weekday = today.weekday()
    subject_ids = by_day[weekday] if has_schedule else sorted(enrolled)

    lessons = load_level_lessons(db, child.level or 0, subject_ids) if subject_ids else []
    weeks, done = week_numbers(lessons), finished_pairs(db, child.id)
    sessions = {(s.lesson_id, s.day_number): s for s in db.query(LessonSession).options(load_only(
        LessonSession.lesson_id, LessonSession.day_number, LessonSession.is_completed,
        LessonSession.pedagogical_state, LessonSession.active_seconds)).filter_by(child_id=child.id)}
    by_subject = defaultdict(list)
    for lesson in lessons:
        by_subject[lesson.unit.subject_id].append(lesson)

    items = []
    for subject_id in subject_ids:
        subject_lessons = by_subject.get(subject_id, [])
        steps = [(lesson, day) for lesson in subject_lessons for day in published_days(lesson)]
        if not steps:
            continue
        done_today = next(((l, d) for l, d in steps if (s := sessions.get((l.id, d.day_number)))
                           and s.is_completed and (s.pedagogical_state or {}).get("completed_on") == today.isoformat()), None)
        start = child.start_week or 1
        pending = [(l, d) for l, d in steps if (l.id, d.day_number) not in done]
        pick = done_today or next((x for x in pending if weeks[x[0].id] >= start), None) or (pending or [None])[0]
        if not pick:
            continue
        lesson, day = pick
        session = sessions.get((lesson.id, day.day_number))
        items.append({
            "id": lesson.id, "lesson_id": lesson.id, "day_number": day.day_number,
            "activity_type": day.activity_type, "title": lesson.title, "subject_id": subject_id,
            "subject": lesson.unit.subject.title, "icon": lesson.unit.subject.icon, "unit": lesson.unit.title,
            "week": weeks[lesson.id], "lesson_number": lesson.order_num, "order_num": lesson.order_num,
            "status": "completed" if done_today else "in_progress" if session else "not_started",
            "active_seconds": session.active_seconds if session else 0,
        })
    upcoming = next((WEEKDAYS[(weekday + n) % 7] for n in range(1, 8) if by_day[(weekday + n) % 7]), None)
    return {
        "date": today.isoformat(), "weekday": WEEKDAYS[weekday], "has_schedule": has_schedule,
        "is_study_day": bool(subject_ids), "next_study_day": upcoming,
        "lesson_minutes": child.lesson_minutes or DEFAULT_LESSON_MINUTES, "items": items,
    }
