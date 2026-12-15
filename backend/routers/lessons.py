import datetime
import json
import logging
import re
import secrets
import uuid
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from ..database import get_db
from ..config import settings
from ..models import Lesson, LessonDay, Child, StudentProgress, QuizQuestion, QuizAttempt, LessonSession, AIInteraction, User, Unit
from ..schemas import AITutorChatRequest, AITutorChatResponse, QuizSubmission, QuizResultOut
from ..services.openai_service import get_tutor_response, is_legacy_or_markdown_heavy, evaluate_academic_response
from ..utils.levels import get_level_label
from .auth import get_current_user, authorize_child_lesson
from ..utils.lesson_content import authored_worked_examples

router = APIRouter(prefix="/api/lessons", tags=["lessons"])
logger = logging.getLogger(__name__)

TAB_NAMES = ["Objectives", "Learn", "Examples", "Words", "Remember"]

ACKNOWLEDGEMENT_PHRASES = {
    "yes", "yeah", "yep", "yup", "okay", "ok", "i'm ready", "im ready", "ready",
    "let's go", "lets go", "sure", "i understand", "i can", "continue", "got it",
    "alright", "all right", "sounds good", "next", "i'm good", "im good", "good",
    "fine", "i am good", "i'm fine", "doing well", "great", "cool", "understood"
}

REPEAT_OR_CLARIFICATION_PHRASES = {
    re.sub(r'[^\w\s]', '', p.lower()) for p in [
        "repeat", "say that again", "say again", "repeat that", "repeat the question",
        "can you repeat", "could you repeat", "what did you say", "i missed that",
        "i didnt hear", "i didn't hear", "go again", "one more time", "pardon",
        "excuse me", "what was the question", "what was that", "can you say that again",
        "i was not paying attention", "i wasn't paying attention", "how many", "how many slices",
        "how much", "tell me again", "explain that again", "wait", "pause", "hold on",
        "help", "i need help", "i do not understand", "i don't understand"
    ]
}

ACKNOWLEDGEMENT_FILLER = {
    "yes", "ok", "okay", "ready", "sure", "good", "fine", "yeah", "yep", "yup", "got", "alright", "sounds",
    "understood", "it", "that", "to", "me", "im", "i", "am", "lets", "go", "all", "right", "thanks", "thank",
    "you", "ms", "ade", "miss", "great", "please", "very", "now", "cool", "learn",
}


def is_acknowledgement(text: Optional[str]) -> bool:
    """Classifies whether a student utterance is a conversational acknowledgement rather than academic evidence."""
    if not text:
        return False
    clean = re.sub(r'[^\w\s]', '', text.strip().lower())
    if clean in ACKNOWLEDGEMENT_PHRASES:
        return True
    words = clean.split()
    if not words:
        return False
    # "yes it is four" is an answer, not an acknowledgement: every word must be filler.
    if len(words) <= 4 and all(word in ACKNOWLEDGEMENT_FILLER for word in words) and (
        words[0] in {"yes", "ok", "okay", "ready", "sure", "good", "fine", "yeah", "yep", "got", "alright", "sounds", "understood"}
        or clean in {"okay sounds good", "sounds good to me", "yes im ready", "yes i am ready", "sure lets go", "alright lets go", "im ready to learn", "i am ready to learn"}
    ):
        return True
    return False

def is_repeat_or_clarification(text: Optional[str]) -> bool:
    """Classifies whether a student utterance is asking to repeat or clarify instructions."""
    if not text:
        return False
    clean = " ".join(re.sub(r'[^\w\s]', '', text.strip().lower()).split())
    # Long utterances are answers that merely contain a word such as "help" or "wait".
    if len(clean.split()) > 12:
        return False
    for phrase in REPEAT_OR_CLARIFICATION_PHRASES:
        if phrase in {"how many", "how much"}:
            matched = clean.startswith(phrase)
        elif phrase in {"help", "wait", "pause", "repeat", "pardon"}:
            matched = clean == phrase or (len(clean.split()) <= 4 and re.search(rf"\b{phrase}\b", clean))
        else:
            matched = re.search(rf"\b{re.escape(phrase)}\b", clean)
        if matched:
            return True
    return False

MAX_ATTEMPTS_PER_QUESTION = 3
NOTES_REVIEW_SECONDS = 5 * 60  # kept back for reading the notes, the summary and the goodbye


def _remaining_seconds(context: Optional[Dict[str, Any]]) -> Optional[int]:
    """Unpaused time left in the parent-set lesson, or None when the caller has no timer."""
    target = (context or {}).get("target_seconds")
    return None if not target else max(0, int(target) - int((context or {}).get("elapsed_seconds") or 0))


def _clear_active_question(state: Dict[str, Any]) -> None:
    asked = [q for q in state.get("asked_questions") or [] if q]
    if state.get("active_question"):
        asked.append(str(state["active_question"])[:300])
    state["asked_questions"] = asked[-12:]
    for key in ("active_question", "active_task", "active_expected_concept", "active_phase"):
        state[key] = ""
    state["question_attempts"] = 0


def _phase_after_mastery(context: Optional[Dict[str, Any]]) -> str:
    remaining = _remaining_seconds(context)
    if remaining is None:
        return "LESSON_SUMMARY"
    return "EXTENDED_PRACTICE" if remaining > NOTES_REVIEW_SECONDS else "NOTES_REVIEW"


def _record_failed_attempt(state: Dict[str, Any], eval_result: Optional[Dict[str, Any]]) -> None:
    """After several tries, teach the answer and move to a fresh question instead of looping.

    The phase does not change, so nothing is marked as understood without evidence.
    """
    if not eval_result or str(eval_result.get("reason", "")).startswith("Evaluation service offline"):
        return
    state["question_attempts"] = int(state.get("question_attempts") or 0) + 1
    if state["question_attempts"] >= MAX_ATTEMPTS_PER_QUESTION and state.get("active_question"):
        state["explain_question"] = state["active_question"]
        _clear_active_question(state)


def advance_pedagogical_state(
    current_state: Optional[Dict[str, Any]],
    user_prompt: Optional[str],
    is_opening_turn: bool = False,
    eval_result: Optional[Dict[str, Any]] = None,
    context: Optional[Dict[str, Any]] = None,
    event_type: Optional[str] = None
) -> Dict[str, Any]:
    """
    Advances the backend-authoritative pedagogical state machine.
    Enforces minimum 3 worked examples, validates academic response quality,
    prevents incorrect or acknowledgement responses from advancing, preserves active tasks
    across repetitions/clarifications, and ensures completion is strictly backend-governed.
    """
    state = dict(current_state or {})
    if not state or is_opening_turn:
        return {
            "current_phase": "GREETING",
            "current_objective": "",
            "worked_examples_required": 3,
            "worked_examples_completed": 0,
            "worked_examples_delivered": {"1": False, "2": False, "3": False},
            "understanding_check_status": "pending",
            "guided_practice_status": "pending",
            "application_status": "pending",
            "mastery_status": "in_progress",
            "remediation_count": 0,
            "active_task": "",
            "active_question": "",
            "active_expected_concept": "",
            "active_phase": "",
            "pending_delivery_token": "",
            "pending_delivery_phase": "",
            "is_repeat_turn": False,
            "practice_ready": False
        }

    phase = state.get("current_phase", "GREETING")
    state.pop("explain_question", None)

    # Teacher-led content advances only after the current authoritative playback
    # reports completion with its server-issued delivery token.
    if event_type == "teacher_delivery_completed":
        delivered = dict(state.get("worked_examples_delivered") or {"1": False, "2": False, "3": False})
        if phase == "GREETING":
            state["current_phase"] = "TEACHING"
        elif phase == "TEACHING":
            state["current_phase"] = "WORKED_EXAMPLE_1"
        elif phase == "WORKED_EXAMPLE_1":
            delivered["1"] = True
            state["worked_examples_completed"] = sum(bool(delivered[str(i)]) for i in (1, 2, 3))
            state["current_phase"] = "WORKED_EXAMPLE_2"
        elif phase == "WORKED_EXAMPLE_2":
            delivered["2"] = True
            state["worked_examples_completed"] = sum(bool(delivered[str(i)]) for i in (1, 2, 3))
            state["current_phase"] = "WORKED_EXAMPLE_3"
        elif phase == "WORKED_EXAMPLE_3":
            delivered["3"] = True
            state["worked_examples_completed"] = sum(bool(delivered[str(i)]) for i in (1, 2, 3))
            if state["worked_examples_completed"] >= state.get("worked_examples_required", 3):
                state["current_phase"] = "UNDERSTANDING_CHECK"
        elif phase == "LESSON_SUMMARY":
            state["practice_ready"] = True
            state["current_phase"] = "PRACTICE_READY"
            state["completed_on"] = datetime.datetime.now(datetime.UTC).date().isoformat()
        state["worked_examples_delivered"] = delivered
        state["pending_delivery_token"] = ""
        state["pending_delivery_phase"] = ""
        state["is_repeat_turn"] = False
        return state

    # Clarification/repeat requests MUST preserve active content and not advance or penalize
    if is_repeat_or_clarification(user_prompt):
        state["is_repeat_turn"] = True
        return state

    state["is_repeat_turn"] = False
    examples_done = state.get("worked_examples_completed", 0)
    examples_req = state.get("worked_examples_required", 3)
    user_ack = is_acknowledgement(user_prompt)

    if phase == "GREETING":
        state["current_phase"] = "TEACHING"

    elif phase in {"TEACHING", "WORKED_EXAMPLE_1", "WORKED_EXAMPLE_2", "WORKED_EXAMPLE_3", "LESSON_SUMMARY"}:
        # Student speech (including micro-interactions) never marks teacher content delivered.
        pass

    elif phase == "UNDERSTANDING_CHECK":
        if user_ack:
            # Acknowledgement is NOT academic proof of understanding
            state["understanding_check_status"] = "pending"
        elif evaluation_allows_advance(phase, eval_result):
            # Academic response verified as CORRECT -> advance to GUIDED_PRACTICE
            state["understanding_check_status"] = "passed"
            state["current_phase"] = "GUIDED_PRACTICE"
        else:
            # Incorrect or unverified response -> keep in phase for remediation
            state["understanding_check_status"] = "needs_remediation"
            state["remediation_count"] = state.get("remediation_count", 0) + 1
            _record_failed_attempt(state, eval_result)

    elif phase == "GUIDED_PRACTICE":
        if user_ack:
            # Acknowledgement cannot complete guided practice
            state["guided_practice_status"] = "pending"
        elif evaluation_allows_advance(phase, eval_result):
            # Guided participation verified -> advance to APPLICATION
            state["guided_practice_status"] = "passed"
            state["current_phase"] = "APPLICATION"
            if context:
                state["active_task"] = context.get("real_world_context", "") or "Real-world application task"
        else:
            state["guided_practice_status"] = "in_progress"
            state["remediation_count"] = state.get("remediation_count", 0) + 1
            _record_failed_attempt(state, eval_result)

    elif phase == "APPLICATION":
        if user_ack:
            # Acknowledgement is NOT reasoning
            state["application_status"] = "pending"
        elif evaluation_allows_advance(phase, eval_result):
            # Application verified -> advance to MASTERY_CHECK
            state["application_status"] = "passed"
            state["current_phase"] = "MASTERY_CHECK"
        else:
            state["application_status"] = "in_progress"
            state["remediation_count"] = state.get("remediation_count", 0) + 1
            _record_failed_attempt(state, eval_result)

    elif phase == "MASTERY_CHECK":
        if user_ack:
            state["mastery_status"] = "in_progress"
        elif evaluation_allows_advance(phase, eval_result):
            # Real evidence demonstrated & verified. With a timed lesson, use the remaining
            # time for more practice and a notes review before the summary.
            state["mastery_status"] = "mastered"
            state["current_phase"] = _phase_after_mastery(context)
        else:
            state["mastery_status"] = "in_progress"
            state["remediation_count"] = state.get("remediation_count", 0) + 1
            _record_failed_attempt(state, eval_result)

    elif phase == "EXTENDED_PRACTICE":
        # Extra questions fill the lesson length the parent chose. Mastery is already
        # recorded, so a second miss is explained and the class moves on.
        if not user_ack and eval_result:
            correct = evaluation_allows_advance(phase, eval_result)
            attempts = int(state.get("question_attempts") or 0) + 1
            state["question_attempts"] = attempts
            if correct or attempts >= 2:
                if not correct:
                    state["explain_question"] = state.get("active_question") or ""
                state["extended_rounds"] = int(state.get("extended_rounds") or 0) + 1
                _clear_active_question(state)
                state["current_phase"] = _phase_after_mastery(context)

    elif phase == "NOTES_REVIEW":
        # The learner reads the notes, then summarises them. One follow-up is allowed.
        if not user_ack and eval_result:
            attempts = int(state.get("question_attempts") or 0) + 1
            state["question_attempts"] = attempts
            if evaluation_allows_advance(phase, eval_result) or attempts >= 2:
                state["notes_review_status"] = "passed" if evaluation_allows_advance(phase, eval_result) else "needs_review"
                _clear_active_question(state)
                state["current_phase"] = "LESSON_SUMMARY"

    elif phase == "PRACTICE_READY":
        state["practice_ready"] = True

    if state["current_phase"] != phase and state.get("active_question"):
        # Remember it so later checkpoints ask something new.
        state["asked_questions"] = ([*(state.get("asked_questions") or []), str(state["active_question"])[:300]])[-12:]
        state["question_attempts"] = 0
    return state


def evaluation_allows_advance(phase: str, eval_result: Optional[Dict[str, Any]]) -> bool:
    """Backend-enforced academic advancement policy; LLM can_advance is advisory only."""
    if not eval_result:
        return False
    result = str(eval_result.get("result", "unclear")).lower()
    if result == "correct":
        return True
    if phase == "NOTES_REVIEW" and result == "partially_correct":
        return True
    if phase == "GUIDED_PRACTICE" and result == "partially_correct":
        return bool(eval_result.get("guided_contribution_sufficient", False))
    return False


def _extract_active_question(text: str) -> str:
    """Returns the final spoken question without inventing curriculum content."""
    if not text:
        return ""
    matches = re.findall(r"([^?.!]*\?)", text.strip(), flags=re.MULTILINE)
    return matches[-1].strip() if matches else ""


def populate_active_academic_state(state: Dict[str, Any], guidance: Dict[str, Any], context: Dict[str, Any]) -> None:
    phase = state.get("current_phase", "")
    if phase not in ACADEMIC_PHASES:
        return
    # A repeat/remediation response reuses the authoritative original question.
    if state.get("is_repeat_turn") or (state.get("active_phase") == phase and state.get("active_question")):
        return
    tutor_text = guidance.get("tutor_reply", "").strip()
    question = _extract_active_question(tutor_text) or tutor_text
    state["active_question"] = question
    if phase == "APPLICATION":
        state["active_task"] = context.get("real_world_context", "") or question
    else:
        state["active_task"] = question
    objectives = context.get("learning_objectives") or []
    expected = context.get("key_concept") or (objectives[0] if isinstance(objectives, list) and objectives else str(objectives))
    state["active_expected_concept"] = str(expected)[:1000]
    state["active_phase"] = phase
    if phase == "NOTES_REVIEW":
        state["active_expected_concept"] = f"A summary, in the learner's own words, of: {expected}"[:1000]


def ensure_understanding_check_question(state: Dict[str, Any], context: Dict[str, Any]) -> None:
    """Create the first formal check as backend-owned state before Realtime speaks it."""
    if state.get("current_phase") == "EXTENDED_PRACTICE" and (
            state.get("active_phase") != "EXTENDED_PRACTICE" or not state.get("active_question")):
        seed = _unused_practice_question(state, context)
        if seed:
            state.update(active_question=seed, active_task=seed, active_phase="EXTENDED_PRACTICE",
                         active_expected_concept=str(context.get("key_concept") or "")[:1000])
        return
    if state.get("current_phase") != "UNDERSTANDING_CHECK":
        return
    if state.get("active_phase") == "UNDERSTANDING_CHECK" and state.get("active_question"):
        return

    practice_questions = context.get("practice_questions") or []
    authored_question = ""
    authored_answer = ""
    asked = {str(q).strip().lower() for q in state.get("asked_questions") or []}
    # Short lessons top up their worked examples with practice questions. Do not test the
    # learner on one Ms Ade has just solved aloud when another is available.
    fresh = [item for item in practice_questions if item not in (context.get("examples") or [])[:3]]
    for item in fresh or practice_questions:
        if isinstance(item, dict):
            candidate = next((str(item.get(key) or "").strip() for key in ("q", "question", "prompt", "text") if item.get(key)), "")
            answer = next((str(item.get(key) or "").strip() for key in ("answer", "expected_answer", "correct_answer") if item.get(key)), "")
        else:
            candidate = str(item).strip()
            answer = ""
        if candidate:
            candidate = candidate if candidate[-1] in "?.!" else f"{candidate}?"
            if candidate[:300].lower() in asked:
                continue
            authored_question = candidate
            authored_answer = answer
            break

    objectives = context.get("learning_objectives") or []
    objective = str(objectives[0] if isinstance(objectives, list) and objectives else objectives).strip()
    topic = str(context.get("lesson_topic") or "this lesson").strip()
    question = authored_question or f"Using the example we just studied, can you show the first step for {objective or topic}?"
    if not authored_question and question[:300].lower() in asked:
        question = f"What is the most important thing you have learned about {topic} so far, and why does it matter?"
    expected = authored_answer or str(context.get("key_concept") or objective or topic)[:1000]

    state["active_question"] = question
    state["active_task"] = question
    state["active_expected_concept"] = expected
    state["active_phase"] = "UNDERSTANDING_CHECK"

class SessionUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    child_id: int
    lesson_id: int
    day_number: int = 1
    current_tab: int = 0
    messages: Optional[List[Dict[str, str]]] = []


class RealtimePedagogyEvent(BaseModel):
    model_config = {"extra": "forbid"}
    child_id: int
    lesson_id: int
    day_number: int = 1
    event_type: str
    student_response: Optional[str] = None
    assistant_response: Optional[str] = None
    delivery_token: Optional[str] = None


ACADEMIC_PHASES = {"UNDERSTANDING_CHECK", "GUIDED_PRACTICE", "APPLICATION", "MASTERY_CHECK",
                   "EXTENDED_PRACTICE", "NOTES_REVIEW"}
TEACHER_DELIVERY_PHASES = {"GREETING", "TEACHING", "WORKED_EXAMPLE_1", "WORKED_EXAMPLE_2", "WORKED_EXAMPLE_3", "LESSON_SUMMARY"}


def _timing_context(child, session) -> Dict[str, int]:
    return {"target_seconds": (child.lesson_minutes or 30) * 60,
            "elapsed_seconds": int(session.active_seconds or 0) if session else 0}


def _unused_practice_question(state: Dict[str, Any], context: Dict[str, Any]) -> str:
    asked = {str(q).strip().lower().rstrip("?") for q in state.get("asked_questions") or []}
    for item in context.get("practice_questions") or []:
        if item in (context.get("examples") or [])[:3]:
            continue
        text = item if isinstance(item, str) else next(
            (item[k] for k in ("q", "question", "prompt", "text") if item.get(k)), "") if isinstance(item, dict) else ""
        text = str(text).strip()
        if text and text[:300].lower().rstrip("?") not in asked:
            return text
    return ""


def active_question_directive(state: Dict[str, Any], eval_result: Optional[Dict[str, Any]]) -> Optional[str]:
    """Keep the spoken question identical to the one the backend will mark.

    Asking a fresh question while the old one stays active made correct answers fail
    and sent learners round the same checkpoint again and again.
    """
    phase = state.get("current_phase")
    question = state.get("active_question")
    if phase not in ACADEMIC_PHASES or not question or state.get("active_phase") != phase:
        return None
    if not state.get("question_attempts"):
        # First time this question is asked: react to the previous answer, then pose it.
        before = ""
        if state.get("explain_question"):
            before = (f"First explain clearly, step by step, the answer to the question they found hard: "
                      f"'{state['explain_question']}'. ")
        elif eval_result and eval_result.get("result") == "correct":
            before = "Praise one specific thing about their last answer in a short sentence. "
        return before + f"Then invite the learner to answer this question, and stop and wait: '{question}'."
    if eval_result:
        return (
            f"The learner's last answer was judged '{eval_result.get('result', 'unclear')}'. "
            f"Hint to give: {eval_result.get('feedback_hint') or 'break the question into a smaller first step'}. "
            "Say briefly what was good in their answer, give that hint in new words (do not repeat an explanation you "
            f"have already given), then ask this same question again and stop: '{question}'."
        )
    return f"In a few words, invite the learner to answer this current question, then stop and wait: '{question}'."


def new_question_directive(state: Dict[str, Any], context: Dict[str, Any]) -> str:
    """Directive for a checkpoint that has no active question yet."""
    phase = state.get("current_phase")
    parts = []
    if state.get("explain_question"):
        parts.append(f"First explain clearly, step by step, the answer to the question they found hard: "
                     f"'{state['explain_question']}'.")
    if phase == "NOTES_REVIEW":
        parts.append(
            "Ask the learner to open and read the lesson notes on their screen (or the downloaded PDF) and take their time. "
            "Then ask: 'When you have finished reading, can you tell me in your own words what today's lesson was about?' "
            "Stop and wait."
        )
        return " ".join(parts)
    if phase == "EXTENDED_PRACTICE":
        seed = _unused_practice_question(state, context)
        parts.append(f"Give the learner this next practice question: '{seed}'." if seed else
                     "Give the learner one new practice question on this lesson, a little different or harder than before.")
    if state.get("asked_questions"):
        parts.append("Do not reuse any of these earlier questions: " + json.dumps(state["asked_questions"], ensure_ascii=True))
    return " ".join(parts)


def _lesson_context(lesson, active_day, child) -> Dict[str, Any]:
    level_num = child.level if child.level is not None else lesson.level
    return {
        "student_name": child.name,
        "level": level_num,
        "level_label": get_level_label(level_num, child.education_system),
        "subject": lesson.unit.subject.title if lesson.unit and lesson.unit.subject else "General",
        "unit_title": lesson.unit.title if lesson.unit else "General Unit",
        "lesson_title": lesson.title,
        "lesson_topic": lesson.topic or lesson.title,
        "day_number": active_day.day_number if active_day else 1,
        "activity_type": active_day.activity_type if active_day else "Explore",
        "curriculum_country": lesson.curriculum_country or "",
        "learning_objectives": (active_day.learning_objectives if active_day else None) or lesson.objectives or [],
        "key_concept": (active_day.key_concept if active_day else None) or lesson.learn_content or "",
        "ai_script": active_day.ai_script if active_day else "",
        "examples": authored_worked_examples(lesson, active_day),
        "practice_questions": active_day.practice_questions if active_day else [],
        "real_world_context": (active_day.real_world_context if active_day else None) or "Use an age-appropriate everyday example.",
    }


def _realtime_phase_directive(
    state: Dict[str, Any],
    context: Dict[str, Any],
    eval_result: Optional[Dict[str, Any]] = None,
) -> str:
    phase = state.get("current_phase", "GREETING")
    curriculum_anchor = json.dumps({
        "lesson_topic": context.get("lesson_topic"),
        "ai_script": context.get("ai_script"),
        "examples": context.get("examples"),
        "real_world_context": context.get("real_world_context"),
    }, ensure_ascii=True)
    examples = context.get("examples") or []
    example_one = json.dumps(examples[0], ensure_ascii=True) if len(examples) > 0 else "the first curriculum example"
    example_two = json.dumps(examples[1], ensure_ascii=True) if len(examples) > 1 else "the second curriculum example"
    remaining = _remaining_seconds(context)
    example_three = json.dumps(examples[2], ensure_ascii=True) if len(examples) > 2 else "the third curriculum example"
    common = (
        f"Authoritative phase: {phase}. Do not advance beyond this phase yourself. "
        f"The learner's name is {context.get('student_name', 'Student')}. Address the learner by name naturally "
        "in the greeting and regularly in encouragement or transitions, without repeating it in every sentence. "
        f"Adapt vocabulary, pace, and scaffolding dynamically for learner level {context.get('level')} "
        f"({context.get('level_label')}) and objectives {json.dumps(context.get('learning_objectives') or [])}. "
        f"CURRICULUM_ANCHOR={curriculum_anchor}. "
        "Speak natural UK English only. Never switch language or translate, even if the learner's audio is unclear "
        "or appears to contain another language. "
        "Every teaching sentence must be directly supported by this curriculum anchor. Silently check the topic "
        "before speaking. Never introduce an unrelated concept, analogy, subject, activity, or vocabulary. If the "
        "learner introduces an unrelated topic, answer briefly and immediately return to the anchored lesson topic. "
        "Outside GREETING, do not ask whether the learner is ready. Never ask the learner to find, fetch, or describe "
        "objects around them; use only the authored examples in CURRICULUM_ANCHOR. "
        "If the learner asks you to continue, go on, carry on, proceed, or resume, immediately continue this phase's "
        "actual lesson content from the interrupted point. Never produce a standalone acknowledgement such as "
        "'Okay, let's go' and stop. In the same response, teach the remaining content and end with the required "
        "phase content; ask a direct question only when the authoritative phase requires one. "
        "Keep the spoken turn concise and natural. Never repeat an explanation, example or question you have "
        "already given unless the learner asks you to. If you hear only background noise, do not comment on it; "
        "carry on from where you stopped. "
    )
    if remaining is not None:
        common += (
            f"The parent set this lesson to {context['target_seconds'] // 60} minutes and about {remaining // 60} "
            "minutes are left, so pace yourself to match. If asked, tell the learner how long is left. "
        )
    directives = {
        "GREETING": (
            f"Warmly welcome {context.get('student_name', 'the learner')} by name as their teacher, Ms Ade. "
            f"Say that you are happy they are here, introduce today's exact topic—{context.get('lesson_topic')}—"
            "in one inviting sentence, and ask if they are ready to begin. Do not start an example yet."
        ),
        "TEACHING": (
            "Use STRUCTURED_CURRICULUM.teaching_script, the key concept, and objectives to introduce the concept "
            "briefly. Explain its meaning or core rule at the supplied learner level, but do not perform a detailed "
            "demonstration and do not use or preview any authored worked example. Reserve all detailed examples in "
            "CURRICULUM_ANCHOR for WORKED_EXAMPLE_1 through WORKED_EXAMPLE_3. Do not ask the learner to find or "
            "provide materials. Do not ask an abstract reflection or formal mastery question. Finish with a clear "
            "transition into the three teacher-led worked examples, then stop."
        ),
        "WORKED_EXAMPLE_1": (
            f"Briefly acknowledge the learner, then fully demonstrate this exact authored worked example: {example_one}. "
            "Include the setup, reasoning, and answer. The teacher must do the example rather than asking the "
            "learner to supply any part of it. End with one complete transition sentence, then stop."
        ),
        "WORKED_EXAMPLE_2": (
            f"Briefly acknowledge the learner, then fully demonstrate this exact authored worked example: {example_two}. "
            "Include the setup, reasoning, and answer without asking the learner to supply any part of it. End with "
            "one complete transition sentence, then stop."
        ),
        "WORKED_EXAMPLE_3": (
            f"Briefly acknowledge the learner, then fully demonstrate this exact authored worked example: {example_three}. "
            "Include the setup, reasoning, and answer. This remains a teacher-led demonstration: do not ask the "
            "formal understanding-check question and do not use the learner's response as evidence. End with one "
            "complete transition sentence, then stop. The app will separately authorize the understanding check."
        ),
        "UNDERSTANDING_CHECK": (
            f"Ask this exact backend-owned understanding-check question: '{state.get('active_question')}'. "
            "Ask it once, then stop and wait for the learner. Do not add a second question."
        ),
        "GUIDED_PRACTICE": "Give one guided-practice task, ask one question, and wait for the learner.",
        "APPLICATION": "Give one curriculum-grounded real-life application task and wait for the learner.",
        "MASTERY_CHECK": "Ask exactly one independent mastery question and wait for the learner.",
        "LESSON_SUMMARY": "Give a brief lesson summary and encouragement, then stop speaking.",
        "PRACTICE_READY": (
            f"Tell {context.get('student_name', 'the learner')} clearly: 'Well done, "
            f"{context.get('student_name', 'Student')}! You have completed today's class. Your practice quiz is now "
            "ready.' Do not ask another question."
        ),
    }
    evaluation = ""
    if eval_result:
        evaluation = (
            " Backend evaluation result: "
            f"{eval_result.get('result', 'unclear')}. "
            f"Feedback basis: {eval_result.get('feedback_hint') or eval_result.get('reason', '')}. "
            "Follow this result; do not replace it with your own mastery decision."
        )
    if state.get("is_repeat_turn"):
        return common + "Repeat or rephrase the preserved active question/task without changing it."
    held_question = active_question_directive(state, eval_result)
    if held_question:
        return common + held_question
    if phase in ACADEMIC_PHASES:
        return common + evaluation + " " + " ".join(filter(None, [
            new_question_directive(state, context),
            directives.get(phase, "") if phase not in {"EXTENDED_PRACTICE", "NOTES_REVIEW"} else "",
        ]))
    return common + directives.get(phase, "Continue only within the current phase and ask one question at a time.") + evaluation


@router.post("/realtime-event")
async def realtime_pedagogy_event(
    payload: RealtimePedagogyEvent,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Compact authoritative state bridge for the persistent Realtime classroom."""
    child, lesson = authorize_child_lesson(db, current_user, payload.child_id, payload.lesson_id, payload.day_number)
    if lesson.archived and current_user.role != "admin":
        raise HTTPException(status_code=404, detail="Lesson not found")
    active_day = next((day for day in lesson.days if day.day_number == payload.day_number), None)
    if lesson.days and not active_day:
        raise HTTPException(status_code=404, detail="Lesson day not found")
    if active_day and current_user.role != "admin" and (active_day.status or "").lower() not in {"active", "published"}:
        raise HTTPException(status_code=404, detail="Lesson day not found")

    session = db.query(LessonSession).filter(
        LessonSession.child_id == payload.child_id,
        LessonSession.lesson_id == payload.lesson_id,
        LessonSession.day_number == payload.day_number,
    ).first()
    state = dict(session.pedagogical_state or {}) if session else {}
    previous_phase = state.get("current_phase")
    previous_token_present = bool(state.get("pending_delivery_token"))
    response_phase = state.get("current_phase")
    context = {**_lesson_context(lesson, active_day, child), **_timing_context(child, session)}
    eval_result = None

    if payload.event_type == "start_class":
        if not state:
            state = advance_pedagogical_state(None, None, is_opening_turn=True)
    elif payload.event_type == "teacher_delivery_completed":
        if state.get("current_phase") not in TEACHER_DELIVERY_PHASES:
            raise HTTPException(status_code=409, detail="No teacher delivery is awaiting completion")
        expected = state.get("pending_delivery_token")
        if not expected or not secrets.compare_digest(payload.delivery_token or "", expected):
            raise HTTPException(status_code=409, detail="Stale or invalid teacher delivery token")
        if state.get("pending_delivery_phase") != state.get("current_phase"):
            raise HTTPException(status_code=409, detail="Teacher delivery phase is stale")
        state = advance_pedagogical_state(
            state,
            None,
            context=context,
            event_type="teacher_delivery_completed",
        )
        ensure_understanding_check_question(state, context)
    elif payload.event_type == "academic_response":
        phase = state.get("current_phase")
        if phase not in ACADEMIC_PHASES:
            raise HTTPException(status_code=409, detail="The current phase is not accepting academic evidence")
        response_text = (payload.student_response or "").strip()
        if not response_text:
            raise HTTPException(status_code=400, detail="Student response is required")
        clarification = is_repeat_or_clarification(response_text)
        acknowledgement = is_acknowledgement(response_text)
        if not clarification and not acknowledgement:
            eval_result = await evaluate_academic_response(
                student_name=child.name,
                context=context,
                phase=phase,
                student_response=response_text,
                last_tutor_question=state.get("active_question") or "",
            )
        state = advance_pedagogical_state(
            state,
            response_text,
            eval_result=eval_result,
            context=context,
        )
        ensure_understanding_check_question(state, context)
    elif payload.event_type == "assistant_response_completed":
        assistant_text = (payload.assistant_response or "").strip()
        if assistant_text:
            populate_active_academic_state(state, {"tutor_reply": assistant_text}, context)
    else:
        raise HTTPException(status_code=400, detail="Unsupported realtime pedagogy event")

    if state.get("current_phase") in TEACHER_DELIVERY_PHASES and not state.get("pending_delivery_token"):
        state["pending_delivery_token"] = secrets.token_urlsafe(24)
        state["pending_delivery_phase"] = state.get("current_phase")

    messages = list(session.messages or []) if session else []
    if payload.student_response:
        messages.append({"sender": "me", "text": payload.student_response})
    if payload.assistant_response:
        messages.append({
            "sender": "tutor",
            "text": payload.assistant_response,
            "phase": response_phase or state.get("current_phase"),
        })
    messages = messages[-80:]

    if not session:
        session = LessonSession(
            child_id=payload.child_id,
            lesson_id=payload.lesson_id,
            day_number=payload.day_number,
            current_tab=0,
            pedagogical_state=state,
            messages=messages,
            is_completed=state.get("practice_ready", False),
        )
        db.add(session)
    else:
        session.pedagogical_state = state
        session.messages = messages
        session.is_completed = bool(state.get("practice_ready"))
    db.commit()

    if settings.ENVIRONMENT.lower() in {"development", "test", "local"}:
        logger.info("realtime_pedagogy_transition %s", json.dumps({
            "session_id": session.id,
            "lesson_id": payload.lesson_id,
            "day_number": payload.day_number,
            "event_type": payload.event_type,
            "previous_phase": previous_phase,
            "new_phase": state.get("current_phase"),
            "worked_examples_delivered": state.get("worked_examples_delivered"),
            "delivery_token_created": bool(state.get("pending_delivery_token")) and (
                not previous_token_present or payload.event_type == "teacher_delivery_completed"
            ),
            "delivery_token_completed": payload.event_type == "teacher_delivery_completed",
            "active_question_set": bool(state.get("active_question")),
            "practice_ready": bool(state.get("practice_ready")),
        }, sort_keys=True))

    phase_instruction = _realtime_phase_directive(state, context, eval_result)
    if payload.event_type == "start_class" and state.get("current_phase") != "GREETING":
        phase_instruction = (
            f"First warmly welcome {child.name} back by name and say you are glad they are here. Then "
            + phase_instruction
        )

    return {
        "pedagogical_state": state,
        "practice_ready": bool(state.get("practice_ready")),
        "delivery_token": state.get("pending_delivery_token") or None,
        "phase_instruction": phase_instruction,
        "evaluation": eval_result,
    }

@router.post("/chat-guidance", response_model=AITutorChatResponse)
async def tutor_chat_guidance(
    req: AITutorChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    child, lesson = authorize_child_lesson(db, current_user, req.child_id, req.lesson_id, req.day_number)
    if lesson.archived and current_user.role != "admin":
        raise HTTPException(status_code=404, detail="Lesson not found")
    
    student_name = child.name
    edu_sys = child.education_system
    level_num = child.level if child.level is not None else lesson.level
    level_label = get_level_label(level_num, edu_sys)

    tab_idx = max(0, min(req.current_tab, 4))
    tab_name = TAB_NAMES[tab_idx]

    # Fetch active session to retrieve and advance authoritative pedagogical state
    session = db.query(LessonSession).filter(
        LessonSession.child_id == req.child_id,
        LessonSession.lesson_id == req.lesson_id,
        LessonSession.day_number == req.day_number
    ).first()

    current_ped_state = session.pedagogical_state if session and session.pedagogical_state else None
    opening_prompt = (req.user_prompt or "").strip().lower() in {
        "welcome", "hello", "hi", "hey", "good morning", "good afternoon",
        "start", "start lesson", "begin", "let's begin", "lets begin",
    }
    # Only a genuinely new session can be an opening turn. A later "hello"
    # must never reset an in-progress lesson back to GREETING.
    is_opening_turn = not req.event_type and not current_ped_state and (
        not req.user_prompt or opening_prompt
    )

    if req.event_type == "teacher_delivery_completed":
        if not current_ped_state:
            raise HTTPException(status_code=409, detail="No teacher delivery is awaiting completion")
        expected_token = current_ped_state.get("pending_delivery_token")
        expected_phase = current_ped_state.get("pending_delivery_phase")
        if not expected_token or not secrets.compare_digest(req.delivery_token or "", expected_token):
            raise HTTPException(status_code=409, detail="Stale or invalid teacher delivery token")
        if expected_phase != current_ped_state.get("current_phase"):
            raise HTTPException(status_code=409, detail="Teacher delivery phase is stale")

    active_day = next((d for d in lesson.days if d.day_number == req.day_number), None)
    if lesson.days and not active_day:
        raise HTTPException(status_code=404, detail="Lesson day not found")
    if active_day and current_user.role != "admin" and (active_day.status or "").lower() not in {"active", "published"}:
        raise HTTPException(status_code=404, detail="Lesson day not found")
    real_world_context = (
        (active_day.real_world_context if active_day else None)
        or "Use an age-appropriate everyday example (e.g. sharing snacks, measuring toys, or household objects)."
    )

    context = {
        "student_name": student_name,
        "level": level_num,
        "level_label": level_label,
        "subject": lesson.unit.subject.title if lesson.unit and lesson.unit.subject else "General",
        "unit_title": lesson.unit.title if lesson.unit else "General Unit",
        "lesson_title": lesson.title,
        "lesson_topic": lesson.title,
        "day_number": req.day_number,
        "activity_type": active_day.activity_type if active_day else "Explore",
        "curriculum_country": lesson.curriculum_country or "",
        "estimated_duration": active_day.estimated_duration if active_day else "20 mins",
        "learning_objectives": (active_day.learning_objectives if active_day else None) or lesson.objectives or [],
        "key_concept": (active_day.key_concept if active_day else None) or lesson.learn_content or "",
        "ai_script": active_day.ai_script if active_day else "",
        "visual_support": active_day.visual_support if active_day else "",
        "origin_of_knowledge": active_day.origin_of_knowledge if active_day else "",
        "video_url": active_day.video_url if active_day else "",
        "practice_questions": active_day.practice_questions if active_day else [],
        "examples": authored_worked_examples(lesson, active_day),
        "real_world_context": real_world_context,
        "vocabulary": (active_day.vocabulary if active_day and active_day.vocabulary else lesson.vocabulary) or [],
        "reading_recommendations": active_day.reading_recommendations if active_day else [],
        "key_points": lesson.key_points or [],
        "bible_reference": active_day.bible_reference if active_day else "",
        "biblical_theme": active_day.biblical_theme if active_day else "",
        "bible_reflection": (active_day.biblical_application if active_day else None) or lesson.bible_reflection or "",
        "character_connection": (active_day.character_reference if active_day else None) or lesson.character_connection or "",
        **_timing_context(child, session),
    }

    # Evaluate academic response quality if in an evaluative phase and input is not an acknowledgement or repeat request
    eval_result = None
    is_clarification = is_repeat_or_clarification(req.user_prompt)
    if current_ped_state and current_ped_state.get("current_phase") in ACADEMIC_PHASES and req.event_type != "resume" and (
        req.user_prompt or "").strip() and not is_opening_turn and not is_acknowledgement(req.user_prompt) and not is_clarification:
        last_tutor_msg = current_ped_state.get("active_question") or next(
            (m.get("text") for m in reversed(req.message_history or []) if m.get("sender") == "tutor"), None
        )
        eval_result = await evaluate_academic_response(
            student_name=student_name,
            context=context,
            phase=current_ped_state.get("current_phase"),
            student_response=req.user_prompt or "",
            last_tutor_question=last_tutor_msg
        )

    new_ped_state = advance_pedagogical_state(
        current_ped_state,
        req.user_prompt,
        is_opening_turn=is_opening_turn,
        eval_result=eval_result,
        context=context,
        event_type=req.event_type
    )
    # If the learner initiates the class with a greeting, acknowledge it and
    # launch the scheduled teaching content in the same response. Requiring a
    # second "proceed" turn creates a generic assistant-like opening.
    if is_opening_turn and req.user_prompt:
        new_ped_state = advance_pedagogical_state(
            new_ped_state,
            req.user_prompt,
            context=context,
        )
    ensure_understanding_check_question(new_ped_state, context)

    guidance = await get_tutor_response(
        student_name=student_name,
        context=context,
        # A delivery confirmation may arrive with the learner's response. Keep
        # that response in the conversational turn while the server advances
        # the already-delivered teacher phase.
        user_prompt=req.user_prompt or "Continue the current lesson from the authoritative phase.",
        history=req.message_history,
        pedagogical_state=new_ped_state,
        eval_result=eval_result,
        question_directive=(active_question_directive(new_ped_state, eval_result)
                            or new_question_directive(new_ped_state, context)
                            if new_ped_state.get("current_phase") in ACADEMIC_PHASES else None),
    )

    populate_active_academic_state(new_ped_state, guidance, context)

    requires_delivery_confirmation = new_ped_state.get("current_phase") in {
        "TEACHING", "WORKED_EXAMPLE_1", "WORKED_EXAMPLE_2", "WORKED_EXAMPLE_3", "LESSON_SUMMARY"
    }
    issued_delivery_token = None
    if requires_delivery_confirmation:
        issued_delivery_token = secrets.token_urlsafe(24)
        new_ped_state["pending_delivery_token"] = issued_delivery_token
        new_ped_state["pending_delivery_phase"] = new_ped_state.get("current_phase")

    # Persist updated pedagogical state into session
    if not session:
        session = LessonSession(
            child_id=req.child_id,
            lesson_id=req.lesson_id,
            day_number=req.day_number,
            current_tab=req.current_tab,
            pedagogical_state=new_ped_state,
            messages=req.message_history or [],
            is_completed=new_ped_state.get("practice_ready", False)
        )
        db.add(session)
    else:
        session.pedagogical_state = new_ped_state
        if new_ped_state.get("practice_ready", False):
            session.is_completed = True

    # Log interaction for audit
    interaction = AIInteraction(
        child_id=req.child_id,
        lesson_id=req.lesson_id,
        day_number=req.day_number,
        role="assistant",
        prompt=req.user_prompt or f"Tab guidance: {tab_name}",
        response=guidance["tutor_reply"]
    )
    db.add(interaction)
    db.commit()

    return AITutorChatResponse(
        tutor_reply=guidance["tutor_reply"],
        speech_text=guidance["speech_text"],
        pedagogical_state=new_ped_state,
        practice_ready=new_ped_state.get("practice_ready", False),
        delivery_token=issued_delivery_token,
        requires_delivery_confirmation=requires_delivery_confirmation
    )

@router.post("/session")
def update_lesson_session(
    sess_in: SessionUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Updates or creates a lightweight resumable lesson session."""
    authorize_child_lesson(db, current_user, sess_in.child_id, sess_in.lesson_id, sess_in.day_number)
    session = db.query(LessonSession).filter(
        LessonSession.child_id == sess_in.child_id,
        LessonSession.lesson_id == sess_in.lesson_id,
        LessonSession.day_number == sess_in.day_number
    ).first()

    if not session:
        session = LessonSession(
            child_id=sess_in.child_id,
            lesson_id=sess_in.lesson_id,
            day_number=sess_in.day_number,
            current_tab=sess_in.current_tab,
            pedagogical_state={},
            messages=sess_in.messages or [],
            is_completed=False
        )
        db.add(session)
    else:
        session.day_number = sess_in.day_number
        session.current_tab = sess_in.current_tab
        session.messages = sess_in.messages or []

    db.commit()
    return {"status": "saved", "current_tab": session.current_tab, "day_number": session.day_number, "pedagogical_state": session.pedagogical_state}

@router.get("/session/{child_id}/{lesson_id}/{day_number}")
def get_lesson_session(
    child_id: int,
    lesson_id: int,
    day_number: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Retrieves existing resumable session if student returns to this lesson, discarding contaminated legacy history."""
    authorize_child_lesson(db, current_user, child_id, lesson_id, day_number)
    session = db.query(LessonSession).filter(
        LessonSession.child_id == child_id,
        LessonSession.lesson_id == lesson_id,
        LessonSession.day_number == day_number
    ).first()

    if not session or not session.messages:
        state = session.pedagogical_state if session and session.pedagogical_state else {}
        return {
            "current_tab": 0,
            "day_number": day_number,
            "messages": [],
            "is_completed": session.is_completed if session else False,
            "pedagogical_state": state,
            "practice_ready": bool(state.get("practice_ready") or state.get("current_phase") == "PRACTICE_READY")
        }

    # If previous session messages contain bloated markdown or numbered lists, discard them so tutor starts fresh
    has_legacy = any(is_legacy_or_markdown_heavy(m.get("text", "")) for m in session.messages)
    if has_legacy:
        session.messages = []
        db.commit()
        return {
            "current_tab": 0,
            "day_number": day_number,
            "messages": [],
            "is_completed": False,
            "pedagogical_state": session.pedagogical_state or {},
            "practice_ready": bool((session.pedagogical_state or {}).get("practice_ready") or (session.pedagogical_state or {}).get("current_phase") == "PRACTICE_READY")
        }

    return {
        "current_tab": session.current_tab,
        "day_number": session.day_number,
        "messages": session.messages,
        "is_completed": session.is_completed,
        "pedagogical_state": session.pedagogical_state or {},
        "practice_ready": bool((session.pedagogical_state or {}).get("practice_ready") or (session.pedagogical_state or {}).get("current_phase") == "PRACTICE_READY")
    }

def _ready_session(db: Session, child_id: int, lesson_id: int, day_number: int) -> LessonSession:
    session = db.query(LessonSession).filter(
        LessonSession.child_id == child_id,
        LessonSession.lesson_id == lesson_id,
        LessonSession.day_number == day_number
    ).first()
    state = session.pedagogical_state if session else {}
    if not session or not (
        state.get("practice_ready") is True or state.get("current_phase") == "PRACTICE_READY"
    ):
        raise HTTPException(status_code=409, detail="Lesson is not ready for practice")
    return session


def _quiz_questions_for_lesson(db: Session, lesson: Lesson):
    """Return this lesson's quiz, or an exact structured-curriculum duplicate's quiz."""
    questions = db.query(QuizQuestion).filter(
        QuizQuestion.lesson_id == lesson.id
    ).order_by(QuizQuestion.id.asc()).all()
    if questions:
        return questions

    topic_key = " ".join((lesson.topic or "").lower().split())
    if not topic_key or not lesson.unit:
        return []

    candidates = db.query(Lesson).join(Unit).filter(
        Lesson.id != lesson.id,
        Lesson.level == lesson.level,
        Unit.subject_id == lesson.unit.subject_id,
    ).all()
    for candidate in candidates:
        if " ".join((candidate.topic or "").lower().split()) != topic_key:
            continue
        candidate_questions = db.query(QuizQuestion).filter(
            QuizQuestion.lesson_id == candidate.id
        ).order_by(QuizQuestion.id.asc()).all()
        if candidate_questions:
            return candidate_questions
    return []


def _require_published_day(lesson: Lesson, day_number: int, current_user: User) -> None:
    if lesson.archived and current_user.role != "admin":
        raise HTTPException(status_code=404, detail="Lesson day not found")
    day = next((item for item in lesson.days if item.day_number == day_number), None)
    if lesson.days and (not day or (current_user.role != "admin" and (day.status or "").lower() not in {"active", "published"})):
        raise HTTPException(status_code=404, detail="Lesson day not found")


def _award_quiz_xp(child: Child, amount: int) -> None:
    child.xp += amount


def _update_quiz_progress(db: Session, sub: QuizSubmission, child: Child, percentage: int, proposed_xp: int) -> int:
    progress = db.query(StudentProgress).filter(
        StudentProgress.child_id == sub.child_id,
        StudentProgress.lesson_id == sub.lesson_id,
        StudentProgress.day_number == sub.day_number,
    ).first()

    if not progress:
        lesson_day = db.query(LessonDay).filter(
            LessonDay.lesson_id == sub.lesson_id, LessonDay.day_number == sub.day_number
        ).first()
        progress = StudentProgress(
            child_id=sub.child_id,
            lesson_id=sub.lesson_id,
            day_number=sub.day_number,
            activity_type=lesson_day.activity_type if lesson_day else "Practice",
            status="completed" if percentage >= 60 else "in_progress",
            quiz_score=percentage,
            mastery_status="mastered" if percentage >= 80 else ("competent" if percentage >= 60 else "developing"),
            quiz_xp_awarded=True,
        )
        db.add(progress)
        _award_quiz_xp(child, proposed_xp)
        return proposed_xp

    if percentage >= 60:
        progress.status = "completed"
    progress.quiz_score = percentage
    progress.mastery_status = "mastered" if percentage >= 80 else ("competent" if percentage >= 60 else "developing")
    if not progress.quiz_xp_awarded:
        progress.quiz_xp_awarded = True
        _award_quiz_xp(child, proposed_xp)
        return proposed_xp
    return 0

@router.get("/{lesson_id}/quiz")
def get_quiz(
    lesson_id: int,
    child_id: int,
    day_number: int = 1,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    _, lesson = authorize_child_lesson(db, current_user, child_id, lesson_id, day_number)
    _require_published_day(lesson, day_number, current_user)
    _ready_session(db, child_id, lesson_id, day_number)
    questions = _quiz_questions_for_lesson(db, lesson)
    if not questions:
        raise HTTPException(status_code=409, detail="No reviewed quiz is configured for this lesson")
    return questions

@router.post("/submit-quiz", response_model=QuizResultOut)
def submit_quiz(
    sub: QuizSubmission,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    submission_id = (sub.submission_id or str(uuid.uuid4())).strip()
    if not submission_id or len(submission_id) > 64:
        raise HTTPException(status_code=422, detail="Invalid quiz submission ID")

    child, lesson = authorize_child_lesson(db, current_user, sub.child_id, sub.lesson_id, sub.day_number)
    _require_published_day(lesson, sub.day_number, current_user)
    
    existing_attempt = db.query(QuizAttempt).filter(QuizAttempt.submission_id == submission_id).first()
    if existing_attempt:
        if existing_attempt.child_id != sub.child_id:
            raise HTTPException(status_code=409, detail="Quiz submission ID is already in use")
        if existing_attempt.lesson_id != sub.lesson_id or existing_attempt.day_number != sub.day_number:
            raise HTTPException(status_code=409, detail="Quiz submission ID does not match this quiz")
        return _quiz_attempt_result(existing_attempt)

    _ready_session(db, sub.child_id, sub.lesson_id, sub.day_number)

    questions = _quiz_questions_for_lesson(db, lesson)
    if not questions:
        raise HTTPException(status_code=409, detail="No reviewed quiz is configured for this lesson")

    correct_count = 0
    total_questions = len(questions)
    raw_answer_map = {a.question_id: str(a.selected_answer) for a in sub.answers if a.selected_answer is not None}
    answer_map = {question_id: answer.strip().lower() for question_id, answer in raw_answer_map.items()}
    grading_snapshot = []

    for q in questions:
        expected = str(q.correct_answer).strip().lower()
        actual = answer_map.get(q.id)
        is_correct = actual == expected
        if is_correct:
            correct_count += 1
        grading_snapshot.append({
            "question_id": q.id,
            "selected_answer": raw_answer_map.get(q.id),
            "correct_answer": q.correct_answer,
            "is_correct": is_correct,
        })

    percentage = int((correct_count / total_questions) * 100) if total_questions > 0 else 100
    proposed_xp = 20 + (correct_count * 5)

    try:
        # Progress, XP, and immutable attempt are committed as one transaction.
        xp_earned = _update_quiz_progress(db, sub, child, percentage, proposed_xp)
        attempt = QuizAttempt(
            submission_id=submission_id,
            child_id=sub.child_id,
            lesson_id=sub.lesson_id,
            day_number=sub.day_number,
            score_percentage=percentage,
            correct_count=correct_count,
            total_questions=total_questions,
            submitted_answers=grading_snapshot,
            passed=percentage >= 60,
            xp_earned=xp_earned,
        )
        db.add(attempt)
        db.commit()
        db.refresh(attempt)
    except IntegrityError:
        db.rollback()
        concurrent_attempt = db.query(QuizAttempt).filter(QuizAttempt.submission_id == submission_id).first()
        if (
            concurrent_attempt
            and concurrent_attempt.child_id == sub.child_id
            and concurrent_attempt.lesson_id == sub.lesson_id
            and concurrent_attempt.day_number == sub.day_number
        ):
            return _quiz_attempt_result(concurrent_attempt)
        raise
    except Exception:
        db.rollback()
        raise

    return _quiz_attempt_result(attempt)


def _quiz_attempt_result(attempt: QuizAttempt) -> QuizResultOut:
    percentage = attempt.score_percentage
    return QuizResultOut(
        score=attempt.correct_count,
        total_questions=attempt.total_questions,
        percentage=percentage,
        xp_earned=attempt.xp_earned,
        passed=attempt.passed,
        feedback="Perfect score! You're ready to submit your learning evidence. 🏆" if percentage == 100 else f"You scored {percentage}% ({attempt.correct_count}/{attempt.total_questions})! Great practice—let's prove your learning.",
        attempt_id=attempt.id,
        submission_id=attempt.submission_id,
    )
