"""Study plans, timer, materials, PDFs, chats and the teaching-engine fixes behind them."""
import datetime
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.database import Base, get_db
from backend.models import (Child, ChildSubject, Lesson, LessonDay, LessonMaterial, LessonSession, StudentProgress,
                            StudyChat, Subject, Unit, User)
from backend.routers import lessons as lessons_router
from backend.routers import student, study, voice
from backend.routers.auth import get_current_user
from backend.services import lesson_materials as materials_service

MONDAY = datetime.date(2026, 12, 14)


@pytest.fixture
def env(monkeypatch):
    engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    parent = User(email='p@example.test', name='P', role='parent', password_hash='x')
    other = User(email='o@example.test', name='O', role='parent', password_hash='x')
    learner = User(email='s@example.test', name='S', role='student', password_hash='x')
    db.add_all([parent, other, learner]); db.flush()
    child = Child(parent_id=parent.id, user_id=learner.id, name='Ada', level=9)
    db.add(child); db.flush()
    subjects = []
    for name in ('Mathematics', 'English Language', 'Science'):
        subject = Subject(title=name, slug=name.lower().replace(' ', '-')); db.add(subject); db.flush()
        unit = Unit(subject_id=subject.id, level=9, title='Unit 1', order_num=1); db.add(unit); db.flush()
        for number in range(1, 13):
            lesson = Lesson(unit_id=unit.id, level=9, title=f'{name} lesson {number}', topic=f'{name} topic', order_num=number,
                            learn_content='½ × 4 = 2 and √9 ≤ π²', objectives=['Know it'], key_points=['Remember it'])
            db.add(lesson); db.flush()
            db.add(LessonDay(lesson_id=lesson.id, day_number=1, activity_type='Weekly Lesson', title='Weekly', status='published',
                             key_concept='½ × 4 = 2 📐', practice_questions=['What is half of four?', 'What is half of ten?'],
                             ai_script='Welcome “learner” — let’s begin'))
        db.add(ChildSubject(child_id=child.id, subject_id=subject.id)); subjects.append(subject)
    db.commit()
    app = FastAPI()
    for router in (study.router, student.router, lessons_router.router, voice.router):
        app.include_router(router)
    user = {'now': parent}
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user['now']
    async def offline(*args, **kwargs): return None
    monkeypatch.setattr(materials_service, 'call_openai', offline)
    with TestClient(app) as client:
        yield type('Env', (), dict(db=db, client=client, child=child, subjects=subjects, user=user, parent=parent,
                                   other=other, learner=learner, engine=engine))
    db.close(); engine.dispose()


def first_lesson(env, number=1):
    return env.db.query(Lesson).filter(Lesson.title == f'Mathematics lesson {number}').one()


def plan(env, **changes):
    ids = [s.id for s in env.subjects]
    return {'level': 9, 'subject_ids': ids, 'schedule': {'0': ids[:2], '2': ids[2:]}, 'lesson_minutes': 45, 'start_week': 10, **changes}


def test_plan_drives_todays_subjects_week_and_lesson(env, monkeypatch):
    assert env.client.put(f'/api/study/plan/{env.child.id}', json=plan(env)).status_code == 200
    from backend.services.study_plan import today_payload
    today = today_payload(env.db, env.child, MONDAY)
    assert today['weekday'] == 'Monday' and today['lesson_minutes'] == 45
    assert [(i['subject'], i['week'], i['lesson_number']) for i in today['items']] == [('Mathematics', 10, 10), ('English Language', 10, 10)]
    tuesday = today_payload(env.db, env.child, MONDAY + datetime.timedelta(days=1))
    assert not tuesday['is_study_day'] and tuesday['next_study_day'] == 'Wednesday'


def test_finished_class_without_quiz_moves_to_next_lesson(env):
    from backend.services.study_plan import today_payload
    lesson = first_lesson(env)
    env.db.add(LessonSession(child_id=env.child.id, lesson_id=lesson.id, day_number=1, is_completed=True,
                             pedagogical_state={'practice_ready': True, 'completed_on': MONDAY.isoformat()})); env.db.commit()
    maths = lambda day: next(i for i in today_payload(env.db, env.child, day)['items'] if i['subject'] == 'Mathematics')
    assert maths(MONDAY)['status'] == 'completed' and maths(MONDAY)['lesson_number'] == 1
    assert maths(MONDAY + datetime.timedelta(days=1))['lesson_number'] == 2


def test_plan_permissions_and_validation(env):
    url = f'/api/study/plan/{env.child.id}'
    env.user['now'] = env.learner
    assert env.client.get(url).status_code == 200
    assert env.client.put(url, json=plan(env)).status_code == 403
    env.user['now'] = env.other
    assert env.client.get(url).status_code in {403, 404}
    env.user['now'] = env.parent
    for bad in ({'lesson_minutes': 5}, {'subject_ids': []}, {'schedule': {'9': []}}, {'subject_ids': [99999]},
                {'schedule': {'0': [99999]}}):
        assert env.client.put(url, json=plan(env, **bad)).status_code == 422, bad


def test_replanning_never_touches_progress(env):
    env.db.add(StudentProgress(child_id=env.child.id, lesson_id=first_lesson(env).id, day_number=1, quiz_score=70)); env.db.commit()
    assert env.client.put(f'/api/study/plan/{env.child.id}', json=plan(env, subject_ids=[env.subjects[1].id], schedule={})).status_code == 200
    assert env.db.query(StudentProgress).one().quiz_score == 70


def test_lesson_options_query_count_does_not_grow_with_curriculum(env):
    counter = []
    event.listen(env.engine, 'before_cursor_execute', lambda *a: counter.append(1))
    response = env.client.get(f'/api/student/{env.child.id}/lesson-options')
    assert len(response.json()['sessions']) == 36 and response.json()['sessions'][11]['week'] == 12
    assert len(counter) < 20
    counter.clear()
    assert env.client.get(f'/api/student/dashboard/{env.child.id}').status_code == 200
    assert len(counter) < 30


def test_timer_counts_only_reported_time_and_cannot_be_rushed(env):
    lesson = first_lesson(env)
    body = {'child_id': env.child.id, 'lesson_id': lesson.id, 'day_number': 1, 'seconds': 15}
    assert env.client.post('/api/study/heartbeat', json=body).json() == {'active_seconds': 0, 'target_seconds': 1800}
    env.db.add(LessonSession(child_id=env.child.id, lesson_id=lesson.id, day_number=1)); env.db.commit()
    assert env.client.post('/api/study/heartbeat', json=body).json()['active_seconds'] == 15
    assert env.client.post('/api/study/heartbeat', json={**body, 'seconds': 3000}).json()['active_seconds'] <= 18


def test_pdfs_render_symbols_and_respect_ownership(env):
    lesson = first_lesson(env)
    for kind in ('notes', 'activity'):
        response = env.client.get(f'/api/study/lessons/{lesson.id}/{kind}.pdf', params={'child_id': env.child.id})
        assert response.status_code == 200 and response.content.startswith(b'%PDF')
    assert env.db.query(LessonMaterial).count() == 0  # fallback is never stored
    env.user['now'] = env.other
    assert env.client.get(f'/api/study/lessons/{lesson.id}/notes.pdf', params={'child_id': env.child.id}).status_code in {403, 404}


def test_materials_are_generated_once_and_chat_is_saved(env, monkeypatch):
    calls = []
    async def fake(messages, **kwargs):
        calls.append(messages)
        if kwargs.get('response_format'):
            return json.dumps({'activity': {'title': 'Halves hunt', 'minutes': 20, 'materials': ['Paper'], 'steps': ['Fold'], 'questions': ['Half of 8?']},
                               'reading': {'title': 'A Book', 'author': 'B', 'why': 'Good', 'questions': ['Who?']}})
        return 'Good thinking. What is half of 8?'
    monkeypatch.setattr(materials_service, 'call_openai', fake)
    ref = {'child_id': env.child.id, 'lesson_id': first_lesson(env).id, 'day_number': 1}
    assert env.client.post('/api/study/materials', json=ref).json()['activity']['title'] == 'Halves hunt'
    chat = env.client.post('/api/study/chat', json={**ref, 'kind': 'activity', 'message': 'Is it four?'})
    assert [m['sender'] for m in chat.json()['messages']] == ['me', 'tutor']
    assert env.client.post('/api/study/materials', json=ref).json()['chats']['activity'][0]['text'] == 'Is it four?'
    assert len(calls) == 2 and env.db.query(StudyChat).count() == 1


def test_failed_chat_is_not_saved(env):
    ref = {'child_id': env.child.id, 'lesson_id': first_lesson(env).id, 'day_number': 1, 'kind': 'reading', 'message': 'Hello'}
    assert env.client.post('/api/study/chat', json=ref).status_code == 503
    assert env.db.query(StudyChat).count() == 0


# --- teaching engine -------------------------------------------------------

def checkpoint(phase='GUIDED_PRACTICE', **extra):
    return {'current_phase': phase, 'active_phase': phase, 'active_question': 'What is half of four?', **extra}


CORRECT, WRONG = {'result': 'correct'}, {'result': 'incorrect', 'feedback_hint': 'Share it between two people', 'reason': 'No'}
TIMED = {'target_seconds': 1800, 'elapsed_seconds': 400, 'student_name': 'Ada', 'practice_questions': ['What is half of four?', 'What is half of ten?']}


def test_wrong_answer_reasks_the_question_that_will_be_marked():
    state = lessons_router.advance_pedagogical_state(checkpoint(), 'three', eval_result=WRONG, context=TIMED)
    text = lessons_router._realtime_phase_directive(state, TIMED, WRONG)
    assert "ask this same question again and stop: 'What is half of four?'" in text
    assert 'Share it between two people' in text and 'Give one guided-practice task' not in text


def test_three_misses_explain_and_change_question_without_granting_mastery():
    state = checkpoint('MASTERY_CHECK')
    for _ in range(3):
        state = lessons_router.advance_pedagogical_state(state, 'three', eval_result=WRONG, context=TIMED)
    assert state['current_phase'] == 'MASTERY_CHECK' and state.get('mastery_status') != 'mastered'
    assert state['active_question'] == '' and not state.get('practice_ready')
    text = lessons_router._realtime_phase_directive(state, TIMED, WRONG)
    assert 'First explain clearly' in text and 'Do not reuse any of these earlier questions' in text


def test_outage_does_not_count_as_a_miss():
    offline = {'result': 'unclear', 'reason': 'Evaluation service offline or unable to verify response'}
    state = lessons_router.advance_pedagogical_state(checkpoint(question_attempts=2), 'two', eval_result=offline, context=TIMED)
    assert state['active_question'] and state['question_attempts'] == 2


def test_lesson_fills_chosen_length_then_reviews_notes_then_completes():
    advance = lessons_router.advance_pedagogical_state
    state = advance(checkpoint('MASTERY_CHECK'), 'two', eval_result=CORRECT, context=TIMED)
    assert state['current_phase'] == 'EXTENDED_PRACTICE' and state['mastery_status'] == 'mastered'
    lessons_router.ensure_understanding_check_question(state, TIMED)
    assert state['active_question'] == 'What is half of ten?'
    assert "'What is half of ten?'" in lessons_router._realtime_phase_directive(state, TIMED, CORRECT)
    state = advance(state, 'five', eval_result=CORRECT, context=TIMED)
    lessons_router.ensure_understanding_check_question(state, TIMED)  # nothing unused is left, so no repeat
    assert state['current_phase'] == 'EXTENDED_PRACTICE' and not state['active_question']
    late = {**TIMED, 'elapsed_seconds': 1600}
    state = advance({**state, 'active_question': 'Q', 'active_phase': 'EXTENDED_PRACTICE'}, 'five', eval_result=CORRECT, context=late)
    assert state['current_phase'] == 'NOTES_REVIEW'
    assert 'lesson notes' in lessons_router._realtime_phase_directive(state, late, CORRECT)
    state = advance({**state, 'active_question': 'Summary?', 'active_phase': 'NOTES_REVIEW'}, 'It was about halves', eval_result=CORRECT, context=late)
    assert state['current_phase'] == 'LESSON_SUMMARY' and state['notes_review_status'] == 'passed'
    state = advance(state, None, event_type='teacher_delivery_completed', context=late)
    assert state['practice_ready'] and state['completed_on']


@pytest.mark.parametrize('text,expected', [
    ('Yes it is four', False), ('good food helps', False), ('okay', True), ("yes I'm ready", True), ('...', False)])
def test_acknowledgements(text, expected):
    assert lessons_router.is_acknowledgement(text) is expected


@pytest.mark.parametrize('text,expected', [
    ('The plants help each other by sharing water', False), ('You wait until the water boils and then add salt', False),
    ('help', True), ('wait please', True), ('can you repeat that', True), ("I don't understand this one", True)])
def test_clarifications(text, expected):
    assert lessons_router.is_repeat_or_clarification(text) is expected


def test_resuming_inside_a_question_returns_that_question(env):
    lesson = first_lesson(env)
    env.db.add(LessonSession(child_id=env.child.id, lesson_id=lesson.id, day_number=1, pedagogical_state=checkpoint())); env.db.commit()
    data = env.client.post('/api/lessons/realtime-event', json={'child_id': env.child.id, 'lesson_id': lesson.id, 'event_type': 'start_class'}).json()
    assert data['delivery_token'] is None and "'What is half of four?'" in data['phase_instruction']


def test_mic_profiles_ignore_more_noise_when_asked():
    profiles = voice.MIC_PROFILES
    assert profiles['noisy']['threshold'] > profiles['auto']['threshold'] > 0.5 and not profiles['noisy']['interrupt']


def test_typed_chat_works_when_optional_lesson_fields_are_blank(env):
    """Blank visual support used to crash the typed and fallback tutor, so the learner got no reply."""
    lesson = first_lesson(env)
    assert lesson.days[0].visual_support is None
    response = env.client.post('/api/lessons/chat-guidance', json={'child_id': env.child.id, 'lesson_id': lesson.id, 'day_number': 1,
                                                                 'current_tab': 0})
    assert response.status_code == 200 and response.json()['tutor_reply']
