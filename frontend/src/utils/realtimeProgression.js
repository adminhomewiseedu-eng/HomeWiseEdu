export const ACADEMIC_PHASE_LIST = [
  'UNDERSTANDING_CHECK',
  'GUIDED_PRACTICE',
  'APPLICATION',
  'MASTERY_CHECK',
  'EXTENDED_PRACTICE',
  'NOTES_REVIEW',
];

export const TEACHER_DELIVERY_PHASE_LIST = [
  'GREETING',
  'TEACHING',
  'WORKED_EXAMPLE_1',
  'WORKED_EXAMPLE_2',
  'WORKED_EXAMPLE_3',
  'LESSON_SUMMARY',
];

const TEACHER_PHASES = new Set([
  'TEACHING',
  'WORKED_EXAMPLE_1',
  'WORKED_EXAMPLE_2',
  'WORKED_EXAMPLE_3',
  'LESSON_SUMMARY',
]);

const ACADEMIC_PHASES = new Set(ACADEMIC_PHASE_LIST);

// Tells Ms Ade what the learner has already heard, so an interruption does not
// restart the whole section.
export function continuationInstruction(instruction, alreadySaid = '') {
  const said = String(alreadySaid || '').trim();
  if (!said) return instruction || '';
  return `${instruction || ''}\nYou were interrupted. You have already said: "${said.slice(-700)}". Do not repeat that. `
    + 'Pick up from the last unfinished idea and complete this phase.';
}

// A typed question should be answered before the lesson moves on.
export function looksLikeLearnerQuestion(text) {
  const value = String(text || '').trim().toLowerCase();
  return value.endsWith('?')
    || /^(what|why|how|who|when|where|which|can you|could you|please explain|explain|i don'?t (understand|get)|help)\b/.test(value);
}

export function nextAuthoritativeRealtimeTurn(previousPhase, state) {
  const phase = state?.current_phase;
  if (!phase || state?.practice_ready) return null;

  // The opening greeting intentionally waits for the learner. Every later
  // teacher-led boundary continues from backend authority without requiring a
  // meaningless "continue" utterance.
  if (TEACHER_PHASES.has(phase) && previousPhase !== 'GREETING') {
    return { tag: 'teacher_delivery', phase };
  }

  // A newly-entered academic phase needs its backend-bound question spoken
  // once. Once active_question is persisted, silence is intentional.
  if (ACADEMIC_PHASES.has(phase)
    && (previousPhase !== phase || state.active_phase !== phase || !state.active_question)) {
    return { tag: 'academic_prompt', phase };
  }

  return null;
}

export function shouldAcknowledgeTeacherDelivery(responseTag, completed, hadAudio, transcriptLooksComplete) {
  return responseTag === 'teacher_delivery' && completed && hadAudio && transcriptLooksComplete;
}

export function isCurrentAuthoritativeResponse(metadata, state, deliveryToken) {
  return Boolean(
    metadata?.requestKey
    && metadata?.deliveryToken
    && metadata.authoritativePhase === state?.current_phase
    && metadata.deliveryToken === deliveryToken
  );
}

export function parseRealtimeToolArguments({
  rawArguments,
  responseStatus,
  interrupted = false,
  cancelled = false,
}) {
  if (responseStatus !== 'completed' || interrupted || cancelled) {
    return { ok: false, reason: 'incomplete_response', arguments: null };
  }
  try {
    return { ok: true, reason: null, arguments: JSON.parse(rawArguments || '{}') };
  } catch (_) {
    return { ok: false, reason: 'malformed_arguments', arguments: null };
  }
}
