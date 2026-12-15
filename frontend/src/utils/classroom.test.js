import test from 'node:test';
import assert from 'node:assert/strict';
import { formatClock, timerProgress } from './lessonTimer.js';
import { planPayload, toggleSlot } from './studyPlan.js';
import { filterSessions } from './lessonSelection.js';
import { continuationInstruction, looksLikeLearnerQuestion, nextAuthoritativeRealtimeTurn } from './realtimeProgression.js';
import { RealtimeClassroom } from '../services/realtimeClassroom.js';

test('lesson clock and progress', () => {
  assert.equal(formatClock(65), '1:05');
  assert.equal(formatClock(3661), '1:01:01');
  assert.equal(timerProgress(900, 1800), 50);
  assert.equal(timerProgress(9000, 1800), 100);
  assert.equal(timerProgress(5, 0), 0);
});

test('plan edits are immutable and empty days are dropped', () => {
  const before = { 0: [1] };
  assert.deepEqual(toggleSlot(before, 0, 1), { 0: [] });
  assert.deepEqual(before, { 0: [1] });
  assert.deepEqual(planPayload({ level: 9, subjects: [1], schedule: { 0: [], 2: [1] }, minutes: '45', startWeek: '' }),
    { level: 9, subject_ids: [1], schedule: { 2: [1] }, lesson_minutes: 45, start_week: null });
});

test('plan week is used when the curriculum has no authored week', () => {
  const rows = [{ subject_id: 1, unit_id: 1, curriculum_week: null, week: 10 }, { subject_id: 1, unit_id: 1, curriculum_week: 4, week: 4 }];
  assert.equal(filterSessions(rows, '', '10').length, 1);
});

test('interrupted teaching continues instead of restarting', () => {
  assert.equal(continuationInstruction('Teach.', ''), 'Teach.');
  assert.match(continuationInstruction('Teach.', 'Plants need light'), /already said: "Plants need light"\. Do not repeat/);
});

test('typed questions are told apart from answers', () => {
  assert.equal(looksLikeLearnerQuestion('What does that mean'), true);
  assert.equal(looksLikeLearnerQuestion('It is 12'), false);
});

test('after the notes review Ms Ade gives the summary', () => {
  assert.notEqual(nextAuthoritativeRealtimeTurn('NOTES_REVIEW', { current_phase: 'LESSON_SUMMARY' }), null);
});

const classroomWith = (micMode) => {
  const track = { enabled: true };
  const classroom = new RealtimeClassroom({}, { micMode });
  classroom.stream = { getAudioTracks: () => [track] };
  classroom.applyMicrophone();
  return { classroom, track };
};

test('tap to talk keeps the microphone shut until it is wanted', () => {
  const { classroom, track } = classroomWith('tap');
  assert.equal(track.enabled, false);
  classroom.setTalking(true);
  assert.equal(track.enabled, true);
  classroom.setTalking(false);
  assert.equal(track.enabled, false);
});

test('noisy room closes the microphone while Ms Ade speaks', () => {
  const { classroom, track } = classroomWith('noisy');
  assert.equal(track.enabled, true);
  classroom.setTutorSpeaking(true);
  assert.equal(track.enabled, false);
  classroom.setTutorSpeaking(false);
  assert.equal(track.enabled, true);
});

test('a muted class never reopens the microphone', () => {
  const { classroom, track } = classroomWith('auto');
  classroom.setMuted(true);
  classroom.setTutorSpeaking(false);
  assert.equal(track.enabled, false);
});
