import React, { useState, useEffect, useCallback, useRef } from 'react';
import LessonDocView from '../organisms/LessonDocView';
import ClassroomPanel from '../organisms/ClassroomPanel';
import StudyMaterials from '../organisms/StudyMaterials';
import { curriculumAPI, lessonAPI, studyAPI, voiceAPI } from '../../services/api';
import { speechService } from '../../services/speech';
import { RealtimeClassroom } from '../../services/realtimeClassroom';
import { getLevelLabel } from '../../utils/levels';
import { resolveLessonResume } from '../../utils/lessonResume';
import { adaptiveSilenceMs, isStableBargeCandidate, looksLikeTeacherEcho } from '../../utils/voiceTurn';
import { teacherDeliveryLooksComplete } from '../../utils/teacherDelivery';
import {
  nextAuthoritativeRealtimeTurn,
  shouldAcknowledgeTeacherDelivery,
  isCurrentAuthoritativeResponse,
  parseRealtimeToolArguments,
  continuationInstruction,
  looksLikeLearnerQuestion,
  ACADEMIC_PHASE_LIST,
  TEACHER_DELIVERY_PHASE_LIST,
} from '../../utils/realtimeProgression';
import { deferRealtimeCompletion, drainRealtimeCompletion } from '../../utils/realtimeCompletionQueue';
import { RealtimeRequestLedger } from '../../utils/realtimeRequestLedger';
import { formatClock, timerProgress } from '../../utils/lessonTimer';
import BrandLogo from '../molecules/BrandLogo';

const realtimeTraceEnabled = () => {
  try { return new URLSearchParams(window.location.search).get('realtimeTrace') === '1'; } catch (_) { return false; }
};
const traceRealtimeAuthority = (event, details = {}) => {
  if (realtimeTraceEnabled()) console.info('[HWE Authority]', { event, ...details });
};

const MIC_MODES = ['auto', 'noisy', 'tap'];
const savedMicMode = () => {
  try { return MIC_MODES.find((mode) => mode === localStorage.getItem('hwe.micMode')) || 'auto'; } catch (_) { return 'auto'; }
};
const MIC_BLOCKED = /not-allowed|service-not-allowed|audio-capture|NotAllowedError|NotFoundError|not supported/i;
const HEARTBEAT_SECONDS = 15;
const LEARNER_SILENCE_MS = 12000;

export default function LessonPlayerScreen({
  lessonId = 1,
  dayNumber = 1,
  activityType = 'Explore',
  child,
  onExit,
  onProceedToQuiz
}) {
  const [lesson, setLesson] = useState(null);
  const [voiceStatus, setVoiceStatus] = useState('ready'); // ready | connecting | speaking | listening | thinking | reconnecting | paused
  const [isVoicePaused, setIsVoicePaused] = useState(false);
  const [micActive, setMicActive] = useState(false);
  const [lastSpokenText, setLastSpokenText] = useState('');
  const [hasStartedVoice, setHasStartedVoice] = useState(false);
  const [practiceReady, setPracticeReady] = useState(false);
  const [conversationMessages, setConversationMessages] = useState([]);
  const [caption, setCaption] = useState('');
  const [chatError, setChatError] = useState('');
  const [textOnly, setTextOnly] = useState(false);
  const [userPaused, setUserPaused] = useState(false);
  const [awaitingContinue, setAwaitingContinue] = useState(false);
  const [micMode, setMicMode] = useState(savedMicMode);
  const [talking, setTalking] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [targetSeconds, setTargetSeconds] = useState(0);
  const [mobileTab, setMobileTab] = useState('chat');
  const [loadError, setLoadError] = useState('');

  // In-memory conversation history (NO UI transcripts rendered to the student)
  const historyRef = useRef([]);
  const audioCtxRef = useRef(null);
  const audioPlayerRef = useRef(null);
  const isMountedRef = useRef(true);
  const isProcessingRef = useRef(false);
  const isVoicePausedRef = useRef(false);
  const recognitionRestartTimerRef = useRef(null);
  const silenceTimerRef = useRef(null);
  const accumulatedTranscriptRef = useRef('');
  const activeLessonRef = useRef(null);
  const guidanceRequestRef = useRef(0);
  const mountCycleRef = useRef(0);
  const voiceStatusRef = useRef('thinking');
  const currentTutorSpeechRef = useRef('');
  const bargeInTriggeredRef = useRef(false);
  const tutorPlaybackStartedAtRef = useRef(0);
  const listeningSeedRef = useRef('');
  const openingGraceTimerRef = useRef(null);
  const pendingResumeRef = useRef({ mode: 'new', state: {} });
  const bargeCandidateRef = useRef('');
  const bargeCandidateTimerRef = useRef(null);
  const pendingDeliveryRef = useRef(null);
  const realtimeRef = useRef(null);
  const realtimeBaseInstructionsRef = useRef('');
  const realtimeStateRef = useRef({});
  const realtimeDeliveryTokenRef = useRef(null);
  const lastRealtimeStudentTranscriptRef = useRef('');
  const realtimeEventInFlightRef = useRef(false);
  const pendingRealtimeTutorDoneRef = useRef(null);
  const realtimePhaseInstructionRef = useRef('');
  const realtimeRequestedTurnRef = useRef(new RealtimeRequestLedger());
  const transcriptHandlerRef = useRef(null);
  const textOnlyRef = useRef(false);
  const micBlockedRef = useRef(false);
  const micModeRef = useRef(micMode);
  const talkingRef = useRef(false);
  const partialSpeechRef = useRef('');
  const interruptedSpeechRef = useRef('');
  const learnerSilenceTimerRef = useRef(null);
  const reaskCountRef = useRef(0);
  const unsentSecondsRef = useRef(0);
  const startingRef = useRef(false);

  const studentName = child?.name || 'Student';
  const eduSys = child?.education_system || 'UK';
  const childLevel = child?.level !== undefined ? child.level : 0;
  const levelLabel = child?.level_label || getLevelLabel(childLevel, eduSys);

  const updateVoiceStatus = useCallback((status) => {
    voiceStatusRef.current = status;
    setVoiceStatus(status);
  }, []);

  // Ensure Web Audio context is initialized/resumed on user gesture
  const ensureAudioContext = useCallback(() => {
    try {
      if (!audioCtxRef.current) {
        audioCtxRef.current = new (window.AudioContext || window.webkitAudioContext)();
      }
      if (audioCtxRef.current.state === 'suspended') {
        audioCtxRef.current.resume().catch(() => {});
      }
    } catch (e) {
      console.warn('AudioContext init note:', e);
    }
  }, []);

  // Halt all audio playback, timers, and microphone listeners immediately
  const stopAllAudioAndMic = useCallback(() => {
    if (silenceTimerRef.current) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
    if (recognitionRestartTimerRef.current) {
      clearTimeout(recognitionRestartTimerRef.current);
      recognitionRestartTimerRef.current = null;
    }
    if (openingGraceTimerRef.current) {
      clearTimeout(openingGraceTimerRef.current);
      openingGraceTimerRef.current = null;
    }
    if (bargeCandidateTimerRef.current) {
      clearTimeout(bargeCandidateTimerRef.current);
      bargeCandidateTimerRef.current = null;
    }
    bargeCandidateRef.current = '';
    accumulatedTranscriptRef.current = '';

    if (audioPlayerRef.current) {
      try {
        audioPlayerRef.current.pause();
        audioPlayerRef.current.currentTime = 0;
      } catch (e) {}
    }
    speechService.stop();
    speechService.stopListening();
    setMicActive(false);
  }, []);

  // Step 2 & 6: Automated Hands-Free Voice Listener Loop with 1.8s Speech Pause Buffer (VAD Debounce)
  // The class carries on without a microphone: Ms Ade still speaks, the learner types.
  const reportBlockedMic = () => {
    micBlockedRef.current = true;
    if (!isMountedRef.current) return;
    setMicActive(false);
    setChatError('We cannot hear you because the microphone is off or blocked. You can type your answers here instead.');
    if (voiceStatusRef.current !== 'speaking') updateVoiceStatus('ready');
  };

  const startContinuousListening = useCallback((initialTranscript = '') => {
    if (!isMountedRef.current || isVoicePausedRef.current || isProcessingRef.current) {
      return;
    }

    if (textOnlyRef.current || (micBlockedRef.current && !realtimeRef.current?.connected)) {
      updateVoiceStatus('ready');
      return;
    }
    if (realtimeRef.current?.connected) {
      updateVoiceStatus('listening');
      setMicActive(true);
      return;
    }
    if (micModeRef.current === 'tap' && !talkingRef.current) {
      updateVoiceStatus('ready');
      return;
    }

    if (silenceTimerRef.current) {
      clearTimeout(silenceTimerRef.current);
      silenceTimerRef.current = null;
    }
    if (recognitionRestartTimerRef.current) {
      clearTimeout(recognitionRestartTimerRef.current);
      recognitionRestartTimerRef.current = null;
    }
    listeningSeedRef.current = initialTranscript.trim();
    accumulatedTranscriptRef.current = listeningSeedRef.current;

    const finalizeAfterPause = () => {
      if (silenceTimerRef.current) clearTimeout(silenceTimerRef.current);
      const pendingSpoken = accumulatedTranscriptRef.current.trim();
      if (!pendingSpoken) return;
      silenceTimerRef.current = setTimeout(() => {
        const finalSpoken = accumulatedTranscriptRef.current.trim();
        if (finalSpoken && isMountedRef.current && !isVoicePausedRef.current && !isProcessingRef.current) {
          listeningSeedRef.current = '';
          stopAllAudioAndMic();
          handleStudentVoiceInput(finalSpoken);
        }
      }, adaptiveSilenceMs(pendingSpoken));
    };

    updateVoiceStatus('listening');
    setMicActive(true);

    speechService.startListening({
      continuous: true,
      interimResults: true,
      onStart: () => {
        if (!isMountedRef.current || isVoicePausedRef.current) return;
        updateVoiceStatus('listening');
        setMicActive(true);
        if (listeningSeedRef.current) finalizeAfterPause();
      },
      onResult: (transcript) => {
        if (!isMountedRef.current || isVoicePausedRef.current || isProcessingRef.current) return;
        if (transcript && transcript.trim()) {
          if (openingGraceTimerRef.current) {
            clearTimeout(openingGraceTimerRef.current);
            openingGraceTimerRef.current = null;
          }
          accumulatedTranscriptRef.current = [listeningSeedRef.current, transcript.trim()].filter(Boolean).join(' ');
          // Wait through natural pauses so a child's full thought is captured.
          finalizeAfterPause();
        }
      },
      onError: (err) => {
        if (!isMountedRef.current || isVoicePausedRef.current) return;
        if (MIC_BLOCKED.test(String(err?.name || err))) {
          reportBlockedMic();
          return;
        }
        if (isProcessingRef.current) return;
        // If silence / no-speech and no pending transcript, smoothly restart listening loop
        if ((err === 'no-speech' || err === 'network') && !silenceTimerRef.current) {
          if (err === 'network') updateVoiceStatus('reconnecting');
          if (recognitionRestartTimerRef.current) clearTimeout(recognitionRestartTimerRef.current);
          recognitionRestartTimerRef.current = setTimeout(() => {
            if (isMountedRef.current && !isVoicePausedRef.current && !isProcessingRef.current && !silenceTimerRef.current) {
              startContinuousListening();
            }
          }, 350);
        }
      },
      onEnd: () => {
        setMicActive(false);
        // If recognition ended naturally without active text processing, loop again
        if (isMountedRef.current && !isVoicePausedRef.current && !isProcessingRef.current) {
          if (!silenceTimerRef.current) {
            if (recognitionRestartTimerRef.current) clearTimeout(recognitionRestartTimerRef.current);
            recognitionRestartTimerRef.current = setTimeout(() => {
              if (isMountedRef.current && !isVoicePausedRef.current && !isProcessingRef.current && !silenceTimerRef.current) {
                startContinuousListening();
              }
            }, 350);
          }
        }
      }
    });
  }, [stopAllAudioAndMic, updateVoiceStatus]);

  // Keep recognition open during teacher playback so clear student speech can
  // interrupt naturally. Echo-like transcripts are ignored so Ms. Ade does not
  // interrupt herself through the speakers.
  const startBargeInListening = useCallback(() => {
    if (!isMountedRef.current || isVoicePausedRef.current || bargeInTriggeredRef.current) return;
    if (realtimeRef.current?.connected) return;
    // Outside a quiet room the microphone stays closed while Ms Ade speaks.
    if (micModeRef.current !== 'auto' || micBlockedRef.current) return;

    speechService.startListening({
      continuous: true,
      interimResults: true,
      onStart: () => setMicActive(true),
      onResult: (transcript, meta = {}) => {
        if (!isMountedRef.current || isVoicePausedRef.current || bargeInTriggeredRef.current) return;
        // Briefly ignore startup leakage from the newly-started speaker, but do
        // not impose a noticeable wake-word window on the student.
        if (Date.now() - tutorPlaybackStartedAtRef.current < 500) return;
        const spoken = (meta.latestTranscript || transcript).trim();
        if (!spoken) return;
        const interruptMatch = spoken.match(/^(stop|wait|pause|sorry|excuse me|ms ade)\b[,.! ]*(.*)$/i);
        const explicitInterrupt = Boolean(interruptMatch);
        if (!explicitInterrupt && looksLikeTeacherEcho(spoken, currentTutorSpeechRef.current)) return;

        const takeFloor = (capturedSpeech) => {
          if (bargeInTriggeredRef.current) return;
          bargeInTriggeredRef.current = true;
          guidanceRequestRef.current += 1;
          speechService.cancelAllSpeech();
          speechService.stopListening();
          setMicActive(false);
          isProcessingRef.current = false;
          updateVoiceStatus('listening');
          const wordsAfterInterrupt = explicitInterrupt ? (interruptMatch?.[2] || '').trim() : capturedSpeech;
          startContinuousListening(wordsAfterInterrupt);
        };

        if (explicitInterrupt || meta.latestIsFinal) {
          takeFloor(spoken);
          return;
        }

        // A stable interim phrase may take the floor without a wake word. This
        // avoids waiting for Chrome's sometimes-delayed final-result event.
        if (!isStableBargeCandidate(bargeCandidateRef.current, spoken)) {
          bargeCandidateRef.current = spoken;
          return;
        }
        bargeCandidateRef.current = spoken;
        if (bargeCandidateTimerRef.current) clearTimeout(bargeCandidateTimerRef.current);
        bargeCandidateTimerRef.current = setTimeout(() => takeFloor(bargeCandidateRef.current), 500);
      },
      onError: (err) => { if (MIC_BLOCKED.test(String(err?.name || err))) reportBlockedMic(); },
      onEnd: () => {
        setMicActive(false);
        if (micBlockedRef.current) return;
        if (isMountedRef.current && voiceStatusRef.current === 'speaking' && !bargeInTriggeredRef.current) {
          updateVoiceStatus('reconnecting');
          recognitionRestartTimerRef.current = setTimeout(startBargeInListening, 300);
        }
      }
    });
  }, [startContinuousListening, updateVoiceStatus]);

  // Play audio safely using authoritative single audio controller
  const playTutorVoice = useCallback(async (textToSpeak, afterCurrentPlayback = null) => {
    if (!textToSpeak || !isMountedRef.current) return;

    if (textOnlyRef.current) {
      isProcessingRef.current = false;
      setLastSpokenText(textToSpeak);
      if (afterCurrentPlayback) afterCurrentPlayback();
      else startContinuousListening();
      return;
    }

    if (realtimeRef.current?.connected) {
      currentTutorSpeechRef.current = textToSpeak;
      updateVoiceStatus('speaking');
      setLastSpokenText(textToSpeak);
      const completed = await realtimeRef.current.speak(textToSpeak);
      isProcessingRef.current = false;
      if (!isMountedRef.current || isVoicePausedRef.current) return;
      if (completed && afterCurrentPlayback) afterCurrentPlayback();
      else startContinuousListening();
      return;
    }

    stopAllAudioAndMic();
    bargeInTriggeredRef.current = false;
    currentTutorSpeechRef.current = textToSpeak;
    updateVoiceStatus('speaking');
    setLastSpokenText(textToSpeak);

    const onPlaybackComplete = () => {
      isProcessingRef.current = false;
      if (isMountedRef.current && !isVoicePausedRef.current) {
        if (afterCurrentPlayback) afterCurrentPlayback();
        else startContinuousListening();
      }
    };

    await speechService.playAuthoritativeAudio(
      textToSpeak,
      () => {
        if (isMountedRef.current) {
          tutorPlaybackStartedAtRef.current = Date.now();
          updateVoiceStatus('speaking');
          startBargeInListening();
        }
      },
      onPlaybackComplete
    );
  }, [stopAllAudioAndMic, startContinuousListening, startBargeInListening, updateVoiceStatus]);

  // Request next spoken guidance turn from backend AI Tutor (Ms. Ade)
  const triggerGuidance = useCallback(async (
    userPrompt = null,
    currentLesson = activeLessonRef.current,
    eventType = null,
    deliveryToken = null
  ) => {
    if (!currentLesson || isProcessingRef.current) return false;

    setChatError('');
    setAwaitingContinue(false);
    ensureAudioContext();
    stopAllAudioAndMic();
    isProcessingRef.current = true;
    const requestId = ++guidanceRequestRef.current;
    updateVoiceStatus('thinking');

    try {
      const currentHistory = historyRef.current;
      const updatedHistory = userPrompt
        ? [...currentHistory, { sender: 'me', text: userPrompt }]
        : currentHistory;
      setConversationMessages(updatedHistory);

      const res = await lessonAPI.getChatGuidance(
        child?.id || 1,
        currentLesson.id,
        dayNumber,
        0,
        userPrompt,
        updatedHistory,
        eventType,
        deliveryToken
      );

      if (!isMountedRef.current || requestId !== guidanceRequestRef.current) return true;

      const {
        tutor_reply,
        speech_text,
        practice_ready,
        delivery_token,
        requires_delivery_confirmation
      } = res.data;
      setPracticeReady(practice_ready === true);
      const newHistory = [
        ...updatedHistory,
        {
          sender: 'tutor',
          text: tutor_reply,
          speech_text,
          phase: res.data.pedagogical_state?.current_phase || '',
        }
      ];
      historyRef.current = newHistory;
      setConversationMessages(newHistory);

      // Asynchronously record session
      lessonAPI.updateSession({
        child_id: child?.id || 1,
        lesson_id: currentLesson.id,
        day_number: dayNumber,
        current_tab: 0,
        messages: newHistory,
      }).catch(() => {});

      // Speak response out loud
      const textToSpeak = speech_text || tutor_reply;
      const afterPlayback = requires_delivery_confirmation && delivery_token
        ? () => {
            pendingDeliveryRef.current = delivery_token;
            setAwaitingContinue(true);
            startContinuousListening();
          }
        : null;
      await playTutorVoice(textToSpeak, afterPlayback);
      // The welcome has no delivery to confirm, so offer Continue there as well.
      if (textOnlyRef.current && res.data.pedagogical_state?.current_phase === 'GREETING') setAwaitingContinue(true);
      return true;
    } catch (e) {
      console.error('Tutor guidance voice error:', e);
      if (!isMountedRef.current || requestId !== guidanceRequestRef.current) return false;
      setConversationMessages(historyRef.current);
      setChatError('Ms Ade could not reply just now. Please send that again.');
      if (deliveryToken) setAwaitingContinue(true);
      if (deliveryToken) pendingDeliveryRef.current = deliveryToken;
      isProcessingRef.current = false;
      updateVoiceStatus('listening');
      startContinuousListening();
      return false;
    }
  }, [child, dayNumber, ensureAudioContext, stopAllAudioAndMic, playTutorVoice, startContinuousListening, updateVoiceStatus]);

  // Student spoken input received from microphone
  const handleStudentVoiceInput = (transcript) => {
    if (!transcript || isVoicePausedRef.current) return false;
    // A question about the current explanation is answered before moving on.
    const deliveryToken = looksLikeLearnerQuestion(transcript) ? null : pendingDeliveryRef.current;
    if (deliveryToken) pendingDeliveryRef.current = null;
    return triggerGuidance(
      transcript,
      activeLessonRef.current,
      deliveryToken ? 'teacher_delivery_completed' : null,
      deliveryToken
    );
  };
  transcriptHandlerRef.current = handleStudentVoiceInput;

  // Instant interruption: student clicks microphone orb to speak immediately
  const handleManualInterrupt = () => {
    guidanceRequestRef.current += 1;
    ensureAudioContext();
    stopAllAudioAndMic();
    isProcessingRef.current = false;
    isVoicePausedRef.current = false;
    setIsVoicePaused(false);
    if (realtimeRef.current?.connected) {
      realtimeRef.current.silence();
      scheduleResumeAfterSilence();
      updateVoiceStatus('listening');
      setMicActive(true);
      return;
    }
    startContinuousListening();
  };

  const clearResumeTimer = () => {
    if (learnerSilenceTimerRef.current) clearTimeout(learnerSilenceTimerRef.current);
    learnerSilenceTimerRef.current = null;
  };

  // After an interruption the learner has the floor. Ms Ade only carries on by
  // herself if nothing is said, so she never talks over a child who is answering.
  const scheduleResumeAfterSilence = (realtime = realtimeRef.current) => {
    clearResumeTimer();
    learnerSilenceTimerRef.current = setTimeout(() => {
      learnerSilenceTimerRef.current = null;
      if (!isMountedRef.current || isVoicePausedRef.current || !realtime?.connected || talkingRef.current
        || realtime.hasActiveResponse() || realtimeEventInFlightRef.current) return;
      resumeCurrentTurn(realtime);
    }, LEARNER_SILENCE_MS);
  };

  const resumeCurrentTurn = (realtime = realtimeRef.current) => {
    const instructions = continuationInstruction(realtimePhaseInstructionRef.current, interruptedSpeechRef.current);
    const phase = realtimeStateRef.current?.current_phase;
    if (TEACHER_DELIVERY_PHASE_LIST.includes(phase)) return requestCurrentTeacherTurn(instructions, phase, realtime);
    if (ACADEMIC_PHASE_LIST.includes(phase)) {
      return realtime.createResponse(realtimePhaseInstructionRef.current, 'academic_feedback');
    }
    return false;
  };

  // Moving into a teacher-led phase must not speak that phase twice.
  const academicFollowUp = (data) => (
    TEACHER_DELIVERY_PHASE_LIST.includes(data.pedagogical_state?.current_phase)
      ? 'In one short sentence, tell the learner what was good about their answer. Do not summarise the lesson yet. Then stop.'
      : data.phase_instruction
  );

  const applyRealtimeAuthority = useCallback((data, realtime = realtimeRef.current) => {
    if (!data) return;
    const state = data.pedagogical_state || {};
    realtimeStateRef.current = state;
    realtimeDeliveryTokenRef.current = data.delivery_token || null;
    realtimePhaseInstructionRef.current = data.phase_instruction || '';
    setPracticeReady(data.practice_ready === true);
    traceRealtimeAuthority('backend.state', {
      phase: state.current_phase || null,
      workedExamplesDelivered: state.worked_examples_delivered || null,
      awaitingStudent: Boolean(state.active_question && state.active_phase === state.current_phase),
      teacherLed: ['GREETING', 'TEACHING', 'WORKED_EXAMPLE_1', 'WORKED_EXAMPLE_2', 'WORKED_EXAMPLE_3', 'LESSON_SUMMARY'].includes(state.current_phase),
      hasDeliveryToken: Boolean(data.delivery_token),
    });
    if (realtime?.connected) {
      realtime.updateInstructions(
        `${realtimeBaseInstructionsRef.current}\nCURRENT_AUTHORITATIVE_STATE=${JSON.stringify(state)}\n${data.phase_instruction || ''}`
      );
    }
  }, []);

  const continueFromAuthority = useCallback((previousPhase, data, realtime = realtimeRef.current) => {
    const nextTurn = nextAuthoritativeRealtimeTurn(previousPhase, data?.pedagogical_state);
    if (!nextTurn || !realtime?.connected) return false;
    const requestKey = `${previousPhase || 'RECOVERY'}->${nextTurn.phase}:${nextTurn.tag}`;
    const metadata = realtimeRequestedTurnRef.current.reserve({
      requestKey,
      responseTag: nextTurn.tag,
      authoritativePhase: nextTurn.phase,
      deliveryToken: nextTurn.tag === 'teacher_delivery' ? (data.delivery_token || null) : null,
    });
    if (!metadata) {
      traceRealtimeAuthority('request_key.blocked', { requestKey, phase: nextTurn.phase });
      return false;
    }
    traceRealtimeAuthority('request_key.acquired', { requestKey, phase: nextTurn.phase, hasDeliveryToken: Boolean(metadata.deliveryToken) });
    const requested = realtime.createResponse(data.phase_instruction, nextTurn.tag, metadata);
    if (!requested) {
      realtimeRequestedTurnRef.current.release(requestKey);
      traceRealtimeAuthority('request_key.released', { requestKey, reason: 'create_failed' });
    }
    return requested;
  }, []);

  const requestCurrentTeacherTurn = useCallback((instructions, previousPhase, realtime = realtimeRef.current) => {
    const phase = realtimeStateRef.current?.current_phase || null;
    const token = realtimeDeliveryTokenRef.current || null;
    if (!phase || !token || !realtime?.connected) return false;
    const requestKey = `${previousPhase || phase}->${phase}:teacher_delivery`;
    const metadata = realtimeRequestedTurnRef.current.reserve({
      requestKey,
      responseTag: 'teacher_delivery',
      authoritativePhase: phase,
      deliveryToken: token,
    });
    if (!metadata) return false;
    traceRealtimeAuthority('request_key.acquired', { requestKey, phase, hasDeliveryToken: true });
    const requested = realtime.createResponse(instructions, 'teacher_delivery', metadata);
    if (!requested) {
      realtimeRequestedTurnRef.current.release(requestKey);
      traceRealtimeAuthority('request_key.released', { requestKey, reason: 'create_failed' });
    }
    return requested;
  }, []);

  const postRealtimeEvent = useCallback(async (event) => {
    const response = await lessonAPI.sendRealtimePedagogyEvent({
      child_id: child?.id || 1,
      lesson_id: activeLessonRef.current?.id || lessonId,
      day_number: dayNumber,
      ...event,
    });
    return response.data;
  }, [child, lessonId, dayNumber]);

  // Tool and VAD continuations are conversational. Only
  // requestCurrentTeacherTurn/continueFromAuthority may create a delivery-tagged
  // response because those paths bind the backend phase token and request key.
  const realtimeResponseTag = (_state, fallback = 'academic_prompt') => fallback;

  const beginClass = () => {
    setUserPaused(false);
    isVoicePausedRef.current = false;
    setIsVoicePaused(false);
    setHasStartedVoice(true);
    setChatError('');
    setCaption('');
    setMobileTab('chat');
  };

  const handleStartTyping = async () => {
    if (!lesson || hasStartedVoice) return;
    textOnlyRef.current = true;
    setTextOnly(true);
    beginClass();
    updateVoiceStatus('ready');
    isProcessingRef.current = false;
    const resume = pendingResumeRef.current || { mode: 'new' };
    if (resume.mode === 'active_question') {
      const alreadyShown = historyRef.current.at(-1)?.sender === 'tutor';
      if (!alreadyShown) {
        historyRef.current = [...historyRef.current, { sender: 'tutor', text: resume.question, phase: resume.state?.current_phase || '' }];
        setConversationMessages(historyRef.current);
      }
      return;
    }
    if (resume.mode === 'complete') return;
    await triggerGuidance(null, lesson, resume.mode === 'resume_phase' ? 'resume' : null);
  };

  const handleStartClass = async () => {
    if (!lesson || hasStartedVoice || startingRef.current) return;
    startingRef.current = true;
    textOnlyRef.current = false;
    setTextOnly(false);
    try { await startVoiceClass(); } finally { startingRef.current = false; }
  };

  const startVoiceClass = async () => {
    // Invalidate late REST/TTS work and silence every provider before opening
    // the single authoritative Realtime voice.
    guidanceRequestRef.current += 1;
    realtimeRef.current?.close();
    realtimeRef.current = null;
    realtimeRequestedTurnRef.current.clear();
    stopAllAudioAndMic();
    ensureAudioContext();
    beginClass();
    micBlockedRef.current = false;
    updateVoiceStatus('connecting');
    const stillWanted = () => isMountedRef.current && !isVoicePausedRef.current && !textOnlyRef.current;

    let realtimeStarted = false;
    try {
      const tokenResponse = await voiceAPI.createRealtimeSession(child?.id || 1, lesson.id, dayNumber, micModeRef.current);
      realtimeBaseInstructionsRef.current = tokenResponse.data.base_instructions || '';
      realtimeStateRef.current = tokenResponse.data.pedagogical_state || {};
      let realtime;
      realtime = new RealtimeClassroom({
        onSpeechStarted: () => {
          if (!isMountedRef.current || isVoicePausedRef.current) return;
          clearResumeTimer();
          updateVoiceStatus('listening');
          setMicActive(true);
        },
        onSpeechStopped: () => {
          if (isMountedRef.current && !isVoicePausedRef.current) updateVoiceStatus('thinking');
        },
        onTranscript: (text) => {
          lastRealtimeStudentTranscriptRef.current = text;
          if (isMountedRef.current) setConversationMessages((messages) => [...messages, { sender: 'me', text }]);
        },
        onTutorCaption: (text) => {
          partialSpeechRef.current = text;
          if (isMountedRef.current && !isVoicePausedRef.current) setCaption(text);
        },
        onTutorSpeaking: () => {
          if (isMountedRef.current) updateVoiceStatus('speaking');
        },
        onResponseInterrupted: (metadata) => {
          realtimeRequestedTurnRef.current.release(metadata?.requestKey);
          traceRealtimeAuthority('request_key.released', { requestKey: metadata?.requestKey || null, reason: 'interrupted' });
        },
        onResponseFailed: (metadata) => {
          realtimeRequestedTurnRef.current.release(metadata?.requestKey);
          traceRealtimeAuthority('request_key.released', { requestKey: metadata?.requestKey || null, reason: 'response_failed' });
          if (metadata?.deliveryToken === realtimeDeliveryTokenRef.current
            && metadata?.authoritativePhase === realtimeStateRef.current?.current_phase) {
            requestCurrentTeacherTurn(
              realtimePhaseInstructionRef.current,
              metadata.authoritativePhase,
              realtime,
            );
          }
        },
        onToolCall: async ({
          name, callId, arguments: rawArguments, responseMetadata,
          responseStatus, interrupted, cancelled,
        }) => {
          const originatingRequestKey = responseMetadata?.requestKey || null;
          if (originatingRequestKey) {
            realtimeRequestedTurnRef.current.release(originatingRequestKey);
            traceRealtimeAuthority('request_key.released', {
              requestKey: originatingRequestKey,
              reason: 'function_call',
            });
          }
          setCaption('');
          if (name !== 'submit_academic_response') return;
          const parsedCall = parseRealtimeToolArguments({
            rawArguments, responseStatus, interrupted, cancelled,
          });
          if (!parsedCall.ok) {
            if (parsedCall.reason === 'malformed_arguments') {
              console.warn('Realtime academic tool arguments were incomplete; preserving the active question.');
              realtime.sendFunctionOutput(callId, {
                error: 'The answer was not captured completely. Do not evaluate or advance.',
              }, 'Ask the learner to repeat their answer to the current question. Do not mark it incorrect or advance.');
            }
            return;
          }
          const authoritativePhase = realtimeStateRef.current?.current_phase;
          const academicPhases = ACADEMIC_PHASE_LIST;
          if (!academicPhases.includes(authoritativePhase)) {
            realtime.sendFunctionOutput(callId, {
              accepted_as_academic_evidence: false,
              authoritative_phase: authoritativePhase,
              instruction: 'This is a teacher-led phase. Respond naturally without evaluating mastery or mentioning submission.',
            }, (
              'The learner was heard clearly. This is still a teacher-led phase, so do not submit or evaluate the '
              + 'answer. Briefly acknowledge what the learner said, continue the current authoritative teaching '
              + 'phase, and never mention a tool, submission, technical problem, or failure.'
            ), realtimeResponseTag(realtimeStateRef.current, 'teacher_conversation'));
            lastRealtimeStudentTranscriptRef.current = '';
            return;
          }
          if (realtimeEventInFlightRef.current) {
            realtime.sendFunctionOutput(callId, {
              error: 'Authoritative validation is already in progress. Do not evaluate or advance.',
            }, 'Briefly ask the learner to wait a moment. Do not mention a tool, submission, or technical failure.');
            return;
          }
          realtimeEventInFlightRef.current = true;
          try {
            const args = parsedCall.arguments;
            const studentResponse = String(args.student_response || lastRealtimeStudentTranscriptRef.current || '').trim();
            const data = await postRealtimeEvent({
              event_type: 'academic_response',
              student_response: studentResponse,
            });
            applyRealtimeAuthority(data, realtime);
            realtime.sendFunctionOutput(callId, {
              authoritative_state: data.pedagogical_state,
              evaluation: data.evaluation,
              instruction: data.phase_instruction,
            }, academicFollowUp(data), realtimeResponseTag(data.pedagogical_state, 'academic_feedback'));
            lastRealtimeStudentTranscriptRef.current = '';
          } catch (error) {
            console.warn('Realtime academic tool failed safely:', error);
            realtime.sendFunctionOutput(callId, {
              error: 'Academic validation was unavailable. Do not advance or grant mastery. Ask the learner to try again.',
            }, 'Backend validation failed. Do not advance. Briefly ask the learner to try the same question again.');
          } finally {
            realtimeEventInFlightRef.current = false;
            drainRealtimeCompletion(
              pendingRealtimeTutorDoneRef,
              isMountedRef.current && realtime.connected,
              (pendingCompletion) => realtime.handlers.onTutorDone?.(pendingCompletion),
            );
          }
        },
        onTutorDone: async ({ completed, interrupted, transcript, hadAudio, responseTag, responseMetadata }) => {
          if (!isMountedRef.current || isVoicePausedRef.current) return;
          setCaption('');
          updateVoiceStatus('listening');
          setMicActive(true);
          const requestKey = responseMetadata?.requestKey || null;
          if (!completed || !hadAudio) {
            realtimeRequestedTurnRef.current.release(requestKey);
            traceRealtimeAuthority('request_key.released', { requestKey, reason: completed ? 'no_audio' : 'not_completed' });
            if (interrupted) {
              // Remember only teaching that was cut off, not a cut-off side remark.
              if (responseTag === 'teacher_delivery') interruptedSpeechRef.current = transcript || partialSpeechRef.current;
              if (transcript) {
                setConversationMessages((messages) => [...messages, { sender: 'tutor', text: `${transcript} …` }]);
              }
              scheduleResumeAfterSilence(realtime);
              return;
            }
            if (responseMetadata?.deliveryToken === realtimeDeliveryTokenRef.current
              && responseMetadata?.authoritativePhase === realtimeStateRef.current?.current_phase) {
              requestCurrentTeacherTurn(
                realtimePhaseInstructionRef.current,
                responseMetadata.authoritativePhase,
                realtime,
              );
            }
            return;
          }
          if (realtimeEventInFlightRef.current) {
            deferRealtimeCompletion(
              pendingRealtimeTutorDoneRef,
              { completed, transcript, hadAudio, responseTag, responseMetadata },
            );
            return;
          }
          const completedPhase = responseMetadata?.authoritativePhase
            || realtimeStateRef.current?.current_phase
            || null;
          if (transcript) {
            setLastSpokenText(transcript);
            partialSpeechRef.current = '';
            setConversationMessages((messages) => [
              ...messages,
              { sender: 'tutor', text: transcript, speech_text: transcript, phase: completedPhase || '' },
            ]);
          }
          if (responseTag === 'lesson_complete') {
            updateVoiceStatus('paused');
            setMicActive(false);
            setIsVoicePaused(true);
            isVoicePausedRef.current = true;
            realtime.close();
            realtimeRef.current = null;
            setHasStartedVoice(false);
            return;
          }
          realtimeEventInFlightRef.current = true;
          try {
            const teacherDeliveryPhases = TEACHER_DELIVERY_PHASE_LIST;
            const academicPhases = ACADEMIC_PHASE_LIST;
            const isAuthoritativeTeacherDelivery = responseTag === 'teacher_delivery'
              && teacherDeliveryPhases.includes(completedPhase)
              && Boolean(responseMetadata?.deliveryToken)
              && Boolean(requestKey);
            if (isAuthoritativeTeacherDelivery && !isCurrentAuthoritativeResponse(
              responseMetadata,
              realtimeStateRef.current,
              realtimeDeliveryTokenRef.current,
            )) {
              realtimeRequestedTurnRef.current.release(requestKey);
              requestCurrentTeacherTurn(
                realtimePhaseInstructionRef.current,
                realtimeStateRef.current?.current_phase,
                realtime,
              );
              return;
            }
            const transcriptComplete = teacherDeliveryLooksComplete(completedPhase, transcript);
            const authorityWaitingForTeacher = teacherDeliveryPhases.includes(realtimeStateRef.current?.current_phase)
              && Boolean(realtimeDeliveryTokenRef.current);
            if (!isAuthoritativeTeacherDelivery && authorityWaitingForTeacher) {
              // Automatic Realtime replies to an interruption, acknowledgement,
              // or help request are conversational. They must never consume the
              // server-issued delivery token. Resume the same teacher phase in
              // a separately tagged response after addressing the learner.
              lastRealtimeStudentTranscriptRef.current = '';
              requestCurrentTeacherTurn(
                responseTag === 'academic_feedback'
                  ? realtimePhaseInstructionRef.current
                  : continuationInstruction(`${realtimePhaseInstructionRef.current}\nThe learner has just spoken during this teacher-led phase. Respond directly to what they said, help or clarify if requested, then resume and fully deliver the current phase from the interrupted point. Do not count their acknowledgement as completion.`, interruptedSpeechRef.current),
                realtimeStateRef.current?.current_phase,
                realtime,
              );
              return;
            }
            if (isAuthoritativeTeacherDelivery && !shouldAcknowledgeTeacherDelivery(
              responseTag,
              completed,
              hadAudio,
              transcriptComplete,
            )) {
              realtimeRequestedTurnRef.current.release(requestKey);
              requestCurrentTeacherTurn(
                `${realtimePhaseInstructionRef.current}\nYour previous turn was only an acknowledgement or ended before the required phase content and direct question. Continue the same phase now. Do not repeat the acknowledgement and do not ask whether the learner is ready.`,
                completedPhase,
                realtime,
              );
              return;
            }
            if (academicPhases.includes(completedPhase)
              && responseTag === 'academic_feedback'
              && reaskCountRef.current < 1
              && !teacherDeliveryLooksComplete(completedPhase, transcript)) {
              reaskCountRef.current += 1;
              realtime.createResponse(
                `${realtimePhaseInstructionRef.current}\nYour previous response ended with a transition but did not deliver the current academic question or task. Ask the required concrete question now. Never stop after saying that you will move to the next step.`,
                'academic_feedback',
              );
              return;
            }
            reaskCountRef.current = 0;
            const unsubmittedStudentResponse = String(lastRealtimeStudentTranscriptRef.current || '').trim();
            if (academicPhases.includes(completedPhase)
              && responseTag !== 'academic_feedback'
              && unsubmittedStudentResponse) {
              // Realtime occasionally speaks a generic acknowledgement instead
              // of invoking the required academic tool. Fail closed through the
              // backend and immediately continue from its authoritative result.
              const data = await postRealtimeEvent({
                event_type: 'academic_response',
                student_response: unsubmittedStudentResponse,
              });
              applyRealtimeAuthority(data, realtime);
              lastRealtimeStudentTranscriptRef.current = '';
              realtime.createResponse(
                academicFollowUp(data),
                realtimeResponseTag(data.pedagogical_state, 'academic_feedback'),
              );
              return;
            }
            const deliveryToken = isAuthoritativeTeacherDelivery
              ? responseMetadata.deliveryToken
              : null;
            traceRealtimeAuthority('backend.submit', {
              eventType: deliveryToken ? 'teacher_delivery_completed' : 'assistant_response_completed',
              requestKey,
              phase: completedPhase,
              hasDeliveryToken: Boolean(deliveryToken),
            });
            const data = await postRealtimeEvent({
              event_type: deliveryToken ? 'teacher_delivery_completed' : 'assistant_response_completed',
              delivery_token: deliveryToken,
              assistant_response: transcript || null,
              student_response: deliveryToken ? null : (lastRealtimeStudentTranscriptRef.current || null),
            });
            applyRealtimeAuthority(data, realtime);
            if (deliveryToken) interruptedSpeechRef.current = '';
            realtimeRequestedTurnRef.current.release(requestKey);
            traceRealtimeAuthority('request_key.released', { requestKey, reason: 'backend_acknowledged' });
            lastRealtimeStudentTranscriptRef.current = '';
            if (data.practice_ready === true && data.pedagogical_state?.current_phase === 'PRACTICE_READY') {
              realtime.createResponse(data.phase_instruction, 'lesson_complete');
              return;
            }
            const continued = continueFromAuthority(completedPhase, data, realtime);
            traceRealtimeAuthority('continuation.decision', {
              previousPhase: completedPhase,
              nextPhase: data.pedagogical_state?.current_phase || null,
              responseCreateIssued: continued,
            });
          } catch (error) {
            realtimeRequestedTurnRef.current.release(requestKey);
            console.warn('Realtime state persistence failed safely:', error);
            try {
              const recovered = await postRealtimeEvent({ event_type: 'start_class' });
              applyRealtimeAuthority(recovered, realtime);
              continueFromAuthority(null, recovered, realtime);
            } catch (recoveryError) {
              console.warn('Realtime authoritative reconciliation failed safely:', recoveryError);
            }
          } finally {
            realtimeEventInFlightRef.current = false;
            drainRealtimeCompletion(
              pendingRealtimeTutorDoneRef,
              isMountedRef.current && realtime.connected,
              (pendingCompletion) => realtime.handlers.onTutorDone?.(pendingCompletion),
            );
          }
        },
        onConnectionState: (health) => {
          if (health.connectionState === 'failed' || health.connectionState === 'disconnected') updateVoiceStatus('reconnecting');
        },
        onError: (message) => console.warn('Realtime classroom:', message),
      }, { micMode: micModeRef.current, turnDetection: tokenResponse.data.turn_detection });
      await realtime.connect(tokenResponse.data.client_secret);
      if (!stillWanted()) {
        realtime.close();
        return;
      }
      realtimeRef.current = realtime;
      const startData = await postRealtimeEvent({ event_type: 'start_class' });
      if (!stillWanted()) {
        realtime.close();
        if (realtimeRef.current === realtime) realtimeRef.current = null;
        return;
      }
      applyRealtimeAuthority(startData, realtime);
      if (startData.practice_ready) {
        realtime.createResponse(startData.phase_instruction, 'lesson_complete');
      } else if (startData.delivery_token) {
        requestCurrentTeacherTurn(
          continuationInstruction(startData.phase_instruction, interruptedSpeechRef.current), 'START', realtime);
      } else {
        // Returning in the middle of a question: there is no teaching to deliver, so
        // without this Ms Ade stayed silent.
        realtime.createResponse(startData.phase_instruction, 'academic_feedback');
      }
      realtimeStarted = true;
      updateVoiceStatus('speaking');
      setMicActive(true);
    } catch (error) {
      console.warn('Realtime unavailable; using classroom voice fallback.', error);
      if (MIC_BLOCKED.test(String(error?.name))) reportBlockedMic();
      realtimeRef.current?.close();
      realtimeRef.current = null;
    }

    if (realtimeStarted || !stillWanted()) return;

    const resume = pendingResumeRef.current || { mode: 'new' };
    if (resume.mode === 'complete') {
      updateVoiceStatus('paused');
      setHasStartedVoice(false);
      return;
    }
    if (resume.mode === 'active_question') {
      isProcessingRef.current = true;
      playTutorVoice(resume.question);
      return;
    }
    if (resume.mode === 'resume_phase') {
      triggerGuidance(null, lesson, 'resume');
      return;
    }

    // Match the natural reference flow: the student may greet first. If they
    // remain silent, Ms. Ade proactively opens the class after a short grace.
    startContinuousListening();
    openingGraceTimerRef.current = setTimeout(() => {
      openingGraceTimerRef.current = null;
      if (!accumulatedTranscriptRef.current.trim() && !isProcessingRef.current && isMountedRef.current) {
        triggerGuidance(null, lesson);
      }
    }, 4500);
  };

  const flushTime = useCallback(async () => {
    const seconds = unsentSecondsRef.current;
    const activeId = activeLessonRef.current?.id;
    if (!seconds || !activeId) return;
    unsentSecondsRef.current = 0;
    try {
      const { data } = await studyAPI.heartbeat(child?.id || 1, activeId, dayNumber, seconds);
      if (!isMountedRef.current) return;
      setTargetSeconds(data.target_seconds);
      // The server is the record; only correct the display when they truly differ.
      setElapsed((shown) => (Math.abs(shown - data.active_seconds) > 20 && data.active_seconds ? data.active_seconds : shown));
    } catch (_) {
      unsentSecondsRef.current += seconds;
    }
  }, [child, dayNumber]);

  const stopClassroom = () => {
    guidanceRequestRef.current += 1;
    clearResumeTimer();
    isVoicePausedRef.current = true;
    setIsVoicePaused(true);
    isProcessingRef.current = false;
    if (partialSpeechRef.current && realtimeRef.current?.connected
      && TEACHER_DELIVERY_PHASE_LIST.includes(realtimeStateRef.current?.current_phase)) {
      interruptedSpeechRef.current = partialSpeechRef.current;
    }
    realtimeRef.current?.close();
    realtimeRef.current = null;
    realtimeEventInFlightRef.current = false;
    pendingRealtimeTutorDoneRef.current = null;
    talkingRef.current = false;
    setTalking(false);
    stopAllAudioAndMic();
    setCaption('');
    updateVoiceStatus('paused');
    flushTime();
  };

  // Everything taught so far is saved on the server, so a pause can last a minute or a week.
  const handlePause = () => {
    stopClassroom();
    setUserPaused(true);
  };

  const refreshResumePoint = async () => {
    const { data } = await lessonAPI.getSession(child?.id || 1, activeLessonRef.current.id, dayNumber);
    pendingResumeRef.current = resolveLessonResume(data);
    return data;
  };

  const handleResume = async () => {
    if (textOnlyRef.current) {
      isVoicePausedRef.current = false;
      setIsVoicePaused(false);
      setUserPaused(false);
      updateVoiceStatus('ready');
      const last = historyRef.current.at(-1);
      if (last?.sender !== 'tutor') triggerGuidance(null, activeLessonRef.current, 'resume');
      return;
    }
    try { await refreshResumePoint(); } catch (_) { /* the class start re-reads it */ }
    if (startingRef.current) return;
    startingRef.current = true;
    try { await startVoiceClass(); } finally { startingRef.current = false; }
  };

  const handleEndClass = async () => {
    stopClassroom();
    setUserPaused(false);
    setHasStartedVoice(false);
    textOnlyRef.current = false;
    setTextOnly(false);
    updateVoiceStatus('ready');
    try { await refreshResumePoint(); } catch (_) { /* the next start re-reads it */ }
  };

  const changeMicMode = (mode) => {
    micModeRef.current = mode;
    setMicMode(mode);
    talkingRef.current = false;
    setTalking(false);
    try { localStorage.setItem('hwe.micMode', mode); } catch (_) { /* private browsing */ }
    if (realtimeRef.current?.connected) realtimeRef.current.setMicMode(mode);
    else if (hasStartedVoice && !textOnlyRef.current && voiceStatusRef.current !== 'speaking' && !isProcessingRef.current) {
      speechService.stopListening();
      startContinuousListening();
    }
  };

  const toggleTalking = () => {
    const next = !talkingRef.current;
    talkingRef.current = next;
    setTalking(next);
    const realtime = realtimeRef.current;
    if (realtime?.connected) {
      if (next) {
        clearResumeTimer();
        realtime.silence();
      }
      realtime.setTalking(next);
      updateVoiceStatus(next ? 'listening' : 'thinking');
      if (!next) scheduleResumeAfterSilence(realtime);
      return;
    }
    if (next) handleManualInterrupt();
  };

  const sendTypedToRealtime = async (text) => {
    const realtime = realtimeRef.current;
    if (realtimeEventInFlightRef.current) {
      setChatError('Ms Ade is checking your last answer. Please send that again in a moment.');
      return false;
    }
    clearResumeTimer();
    realtime.silence();
    setCaption('');
    setConversationMessages((messages) => [...messages, { sender: 'me', text }]);
    realtime.addUserText(text);
    if (!ACADEMIC_PHASE_LIST.includes(realtimeStateRef.current?.current_phase)) {
      lastRealtimeStudentTranscriptRef.current = '';
      realtime.createResponse(
        'The learner typed the message above. Reply to it directly in one or two short sentences. Do not continue the lesson yet.',
        'teacher_conversation',
      );
      return true;
    }
    realtimeEventInFlightRef.current = true;
    updateVoiceStatus('thinking');
    try {
      const data = await postRealtimeEvent({ event_type: 'academic_response', student_response: text });
      applyRealtimeAuthority(data, realtime);
      lastRealtimeStudentTranscriptRef.current = '';
      realtime.createResponse(academicFollowUp(data), 'academic_feedback');
      return true;
    } catch (error) {
      console.warn('Typed answer could not be checked:', error);
      setConversationMessages((messages) => messages.slice(0, -1));
      setChatError('Your answer could not be checked just now. Please send it again.');
      return false;
    } finally {
      realtimeEventInFlightRef.current = false;
    }
  };

  const handleSendText = async (text) => {
    const message = text.trim();
    if (!message || userPaused || !lesson) return false;
    setChatError('');
    if (realtimeRef.current?.connected) return sendTypedToRealtime(message);
    if (voiceStatusRef.current === 'connecting' && !textOnlyRef.current) {
      setChatError('Ms Ade is still joining. Please send that again in a moment.');
      return false;
    }
    if (!hasStartedVoice) {
      textOnlyRef.current = true;
      setTextOnly(true);
      beginClass();
    } else if (isProcessingRef.current && voiceStatusRef.current === 'thinking') {
      setChatError('Ms Ade is still replying. Please send that again in a moment.');
      return false;
    }
    guidanceRequestRef.current += 1;
    speechService.cancelAllSpeech();
    isProcessingRef.current = false;
    return handleStudentVoiceInput(message);
  };

  const handleContinue = () => {
    const token = pendingDeliveryRef.current;
    pendingDeliveryRef.current = null;
    guidanceRequestRef.current += 1;
    speechService.cancelAllSpeech();
    isProcessingRef.current = false;
    triggerGuidance('Continue', activeLessonRef.current, token ? 'teacher_delivery_completed' : null, token);
  };

  // Lesson clock: counts only while the class is running, never while paused.
  const clockRunning = hasStartedVoice && !userPaused && !practiceReady && voiceStatus !== 'connecting';
  useEffect(() => {
    if (!clockRunning) return undefined;
    const timer = setInterval(() => {
      if (textOnlyRef.current && document.hidden) return;
      setElapsed((value) => value + 1);
      unsentSecondsRef.current += 1;
      if (unsentSecondsRef.current >= HEARTBEAT_SECONDS) flushTime();
    }, 1000);
    return () => {
      clearInterval(timer);
      flushTime();
    };
  }, [clockRunning, flushTime]);

  // Initial Mount: Load lesson & start hands-free voice loop
  useEffect(() => {
    const mountCycle = ++mountCycleRef.current;
    isMountedRef.current = true;
    isVoicePausedRef.current = false;
    setHasStartedVoice(false);
    setIsVoicePaused(false);
    setUserPaused(false);
    setElapsed(0);
    setLoadError('');
    textOnlyRef.current = false;
    setTextOnly(false);
    interruptedSpeechRef.current = '';
    unsentSecondsRef.current = 0;
    pendingDeliveryRef.current = null;
    updateVoiceStatus('connecting');

    const initLesson = async () => {
      try {
        const res = await curriculumAPI.getLessonDetail(lessonId);
        if (!isMountedRef.current || mountCycle !== mountCycleRef.current) return;
        setLesson(res.data);
        activeLessonRef.current = res.data;
        studyAPI.getTimer(child?.id || 1, res.data.id, dayNumber).then(({ data }) => {
          if (!isMountedRef.current || mountCycle !== mountCycleRef.current) return;
          setElapsed(data.active_seconds);
          setTargetSeconds(data.target_seconds);
        }).catch(() => {});

        try {
          const sessionRes = await lessonAPI.getSession(child?.id || 1, res.data.id, dayNumber);
          if (!isMountedRef.current || mountCycle !== mountCycleRef.current) return;
          const sessionData = sessionRes.data || {};
          const resume = resolveLessonResume(sessionData);
          setPracticeReady(sessionData.practice_ready === true);
          historyRef.current = sessionData.messages || [];
          setConversationMessages(sessionData.messages || []);
          pendingResumeRef.current = resume;
          updateVoiceStatus(resume.mode === 'complete' ? 'paused' : 'ready');
          return;
        } catch (sessionError) {
          console.warn('Lesson session resume unavailable:', sessionError);
        }

        pendingResumeRef.current = { mode: 'new', state: {} };
        updateVoiceStatus('ready');
      } catch (e) {
        console.error('Lesson loading error:', e);
        if (isMountedRef.current) setLoadError(e.response?.data?.detail || 'This lesson could not be opened.');
      }
    };

    initLesson();

    return () => {
      isMountedRef.current = false;
      mountCycleRef.current += 1;
      guidanceRequestRef.current += 1;
      pendingDeliveryRef.current = null;
      clearResumeTimer();
      realtimeRef.current?.close();
      realtimeRef.current = null;
      stopAllAudioAndMic();
    };
  }, [lessonId, dayNumber]); // Runs on lesson load

  const handleProceedToQuiz = () => {
    if (!practiceReady) return;
    stopAllAudioAndMic();
    if (onProceedToQuiz && lesson) {
      onProceedToQuiz(lesson);
    }
  };

  if (!lesson) {
    return (
      <div style={{ height: '100vh', background: '#FAF7FD', display: 'flex', alignItems: 'center', justifyContent: 'center', color: 'var(--plum)' }}>
        {loadError ? <div style={{ textAlign: 'center' }}><h2>{loadError}</h2><button className="btn btn-primary" onClick={onExit}>Back to dashboard</button></div>
          : <h2>Loading lesson material...</h2>}
      </div>
    );
  }

  return (
    <div className="lesson-screen voice-first-mode">
      {/* Top Bar Navigation */}
      <div className="lesson-bar">
        <div className="exit" onClick={onExit} style={{ cursor: 'pointer' }} title="Back to Dashboard">
          ←
        </div>
        <div className="lesson-brand"><BrandLogo variant="crest" onClick={onExit} /></div>
        <div>
          <div className="lb-title">{lesson.title}</div>
          <div className="lb-sub">
            {lesson.unit?.subject?.title || 'Academic Pathway'} · {levelLabel} · Day {dayNumber} ({activityType})
          </div>
        </div>

        <div className="lesson-timer" role="timer" aria-label="Lesson time">
          <div className="lesson-timer-text"><strong>{formatClock(elapsed)}</strong><span>of {targetSeconds ? formatClock(targetSeconds) : '…'}</span></div>
          <div className="lesson-timer-track"><span style={{ width: `${timerProgress(elapsed, targetSeconds)}%` }} /></div>
        </div>

        <div className="lesson-bar-actions">
          {hasStartedVoice && !practiceReady && (
            <button className="lesson-bar-btn" onClick={userPaused ? handleResume : handlePause}>{userPaused ? '▶ Resume' : '⏸ Pause'}</button>
          )}
          {hasStartedVoice && <button className="lesson-bar-btn quiet" onClick={handleEndClass}>End class</button>}
        </div>
      </div>

      <div className="lesson-tabs" role="tablist">
        <button role="tab" aria-selected={mobileTab === 'chat'} onClick={() => setMobileTab('chat')}>Ms Ade</button>
        <button role="tab" aria-selected={mobileTab === 'notes'} onClick={() => setMobileTab('notes')}>Lesson notes</button>
      </div>

      <div className={`lesson-split show-${mobileTab}`}>
        <div className="lesson-split-notes">
          <div className="doc-viewport">
            <LessonDocView
              lesson={lesson}
              levelLabel={levelLabel}
              dayNumber={dayNumber}
              activityType={activityType}
              onProceedToQuiz={handleProceedToQuiz}
              practiceReady={practiceReady}
              conversationMessages={conversationMessages}
              onDownload={(kind) => studyAPI.downloadPdf(child?.id || 1, lesson.id, dayNumber, kind)}
              studySection={<StudyMaterials childId={child?.id || 1} lessonId={lesson.id} dayNumber={dayNumber}
                onDownload={() => studyAPI.downloadPdf(child?.id || 1, lesson.id, dayNumber, 'activity')} />}
            />
          </div>
        </div>
        <ClassroomPanel
          status={voiceStatus}
          started={hasStartedVoice}
          paused={userPaused}
          textOnly={textOnly}
          complete={practiceReady}
          resuming={elapsed > 0}
          messages={conversationMessages}
          caption={caption}
          error={chatError}
          micMode={micMode}
          talking={talking}
          awaitingContinue={awaitingContinue && (textOnly || voiceStatus !== 'speaking')}
          onStartVoice={handleStartClass}
          onStartTyping={handleStartTyping}
          onResume={handleResume}
          onSend={handleSendText}
          onContinue={handleContinue}
          onInterrupt={handleManualInterrupt}
          onMicMode={changeMicMode}
          onToggleTalking={toggleTalking}
          onListen={textOnly ? (text) => speechService.playAuthoritativeAudio(text, () => {}, () => {}) : null}
          onQuiz={handleProceedToQuiz}
        />
      </div>
    </div>
  );
}
