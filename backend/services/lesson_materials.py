"""Activities and reading for a lesson, plus the written discussions about them."""
import json
import logging
import re
from typing import Any

from sqlalchemy.exc import IntegrityError

from ..models import LessonMaterial
from ..utils.lesson_content import authored_worked_examples
from .openai_service import call_openai

logger = logging.getLogger(__name__)


def as_list(value: Any) -> list:
    if not value:
        return []
    return [item for item in value if item] if isinstance(value, list) else [value]


def question_text(item: Any) -> str:
    if isinstance(item, dict):
        return str(next((item[k] for k in ("question", "q", "prompt", "text", "title") if item.get(k)), "")).strip()
    return str(item or "").strip()


def curriculum_brief(lesson, day, level_label: str) -> dict:
    return {
        "level": level_label,
        "subject": lesson.unit.subject.title if lesson.unit and lesson.unit.subject else "General",
        "lesson": lesson.title, "topic": lesson.topic or lesson.title,
        "objectives": as_list(day.learning_objectives if day else None) or as_list(lesson.objectives),
        "key_concept": ((day.key_concept if day else None) or lesson.learn_content or "")[:1500],
        "real_life": ((day.real_world_context if day else None) or "")[:600],
        "practice_questions": [question_text(q) for q in as_list(day.practice_questions if day else None)][:8],
        "authored_reading": as_list(day.reading_recommendations if day else None),
    }


def fallback_materials(brief: dict) -> dict:
    """Built only from stored curriculum, used while the AI service is unavailable."""
    tasks = [q for q in brief["practice_questions"] if q][:5] or [
        f"Explain in your own words: {o}" for o in brief["objectives"][:3]
    ] or [f"Write three things you learned about {brief['topic']}."]
    return {
        "activity": {
            "title": f"Activity: {brief['topic']}", "materials": ["Paper and a pencil"], "minutes": 15,
            "steps": ["Read the lesson notes once more.", "Answer each question below in full sentences or with your working.",
                      "Share your answers with Ms Ade in the activity chat."],
            "questions": tasks,
        },
        "reading": {"title": str(brief["authored_reading"][0]), "author": "", "why": "Recommended in your lesson plan.",
                    "questions": ["What was it about?", "How does it link to today's lesson?"]}
        if brief["authored_reading"] else None,
    }


def _clean(text: Any, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _validated(raw: str | None) -> dict | None:
    try:
        data = json.loads(raw or "")
        activity, reading = data["activity"], data.get("reading")
        result = {"activity": {
            "title": _clean(activity["title"], 140), "minutes": max(5, min(60, int(activity.get("minutes") or 15))),
            "materials": [_clean(x, 120) for x in as_list(activity.get("materials"))][:8],
            "steps": [_clean(x) for x in as_list(activity["steps"])][:8],
            "questions": [_clean(x) for x in as_list(activity["questions"])][:8],
        }, "reading": None}
        if isinstance(reading, dict) and reading.get("title"):
            result["reading"] = {
                "title": _clean(reading["title"], 160), "author": _clean(reading.get("author"), 100),
                "why": _clean(reading.get("why")), "questions": [_clean(x) for x in as_list(reading.get("questions"))][:4]}
        return result if result["activity"]["steps"] and result["activity"]["questions"] else None
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


async def lesson_materials(db, lesson, day, level_label: str) -> dict:
    day_number = day.day_number if day else 1
    saved = db.query(LessonMaterial).filter_by(lesson_id=lesson.id, day_number=day_number).first()
    if saved:
        return saved.content
    brief = curriculum_brief(lesson, day, level_label)
    raw = await call_openai([
        {"role": "system", "content": (
            "You write safe, age-appropriate homeschool activities in UK English. Return ONLY JSON: "
            '{"activity":{"title":str,"minutes":int,"materials":[str],"steps":[str],"questions":[str]},'
            '"reading":{"title":str,"author":str,"why":str,"questions":[str]}|null}. '
            "The activity must practise exactly this lesson, use only everyday items found at home, be safe without "
            "specialist equipment, and have 3 to 6 short steps and 4 to 6 questions that get gradually harder. "
            "For reading: if authored_reading is given, use its first item. Otherwise recommend one real, widely known, "
            "published book that suits the level and topic. Never invent a book or an author; return null if unsure."
        )},
        {"role": "user", "content": json.dumps(brief, ensure_ascii=False)},
    ], temperature=0.4, max_tokens=900, response_format={"type": "json_object"})
    content = _validated(raw)
    if not content:
        return fallback_materials(brief)  # not saved, so a later visit can still get the full version
    db.add(LessonMaterial(lesson_id=lesson.id, day_number=day_number, content=content))
    try:
        db.commit()
    except IntegrityError:  # another child opened the same lesson first
        db.rollback()
        content = db.query(LessonMaterial).filter_by(lesson_id=lesson.id, day_number=day_number).one().content
    return content


async def study_reply(kind: str, child_name: str, brief: dict, materials: dict, history: list[dict], message: str) -> str | None:
    focus = materials.get("activity") if kind == "activity" else materials.get("reading")
    role = (
        "Help the learner work through this activity. Look at their answer, say specifically what is right, give a hint "
        "for anything wrong instead of the full answer, then invite the next question or step."
        if kind == "activity" else
        "Discuss this recommended book with the learner. Ask about what they read, respond to their ideas, link it to "
        "the lesson, and give specific feedback. If they have not read it yet, encourage them and tell them what to look for. "
        "If you are not certain about a detail of the book, ask the learner instead of stating it."
    )
    messages = [{"role": "system", "content": (
        f"You are Ms Ade, a warm, child-safe homeschool teacher writing to {child_name}. {role} "
        "Use plain UK English suited to the level, two to five short sentences, no markdown, at most one question. "
        "Never repeat a question that has already been answered in this chat. Stay on this lesson; gently redirect "
        "anything else. Never ask for personal information. If the learner seems unsafe or upset, tell them to speak "
        f"to a trusted adult straight away. LESSON={json.dumps(brief, ensure_ascii=False)} "
        f"FOCUS={json.dumps(focus or {}, ensure_ascii=False)}"
    )}]
    messages += [{"role": "assistant" if m["sender"] == "tutor" else "user", "content": m["text"]} for m in history[-12:]]
    messages.append({"role": "user", "content": message})
    return await call_openai(messages, temperature=0.5, max_tokens=320)


def worked_examples(lesson, day) -> list:
    practice = {question_text(q).lower() for q in as_list(day.practice_questions if day else None)}
    return [e for e in authored_worked_examples(lesson, day) if question_text(e).lower() not in practice]
