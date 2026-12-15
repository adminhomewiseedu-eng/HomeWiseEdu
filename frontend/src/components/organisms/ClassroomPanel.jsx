import React, { useEffect, useRef, useState } from 'react';

const STATUS = {
  connecting: 'Ms Ade is joining…', reconnecting: 'Reconnecting…', speaking: 'Ms Ade is speaking',
  listening: 'Listening to you', thinking: 'Ms Ade is thinking…', paused: 'Class paused', ready: 'Ready',
};
const MIC_OPTIONS = [
  ['auto', 'Quiet room'],
  ['noisy', 'Noisy room'],
  ['tap', 'Tap to talk'],
];

export default function ClassroomPanel({
  status, started, paused, textOnly, complete, resuming, messages = [], caption, error, micMode, talking, awaitingContinue,
  onStartVoice, onStartTyping, onResume, onSend, onContinue, onInterrupt, onMicMode, onToggleTalking, onListen, onQuiz,
}) {
  const [draft, setDraft] = useState('');
  const [sending, setSending] = useState(false);
  const logRef = useRef(null);

  useEffect(() => {
    const log = logRef.current;
    if (log) log.scrollTop = log.scrollHeight;
  }, [messages.length, caption, awaitingContinue]);

  const send = async (event) => {
    event?.preventDefault();
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    setDraft('');
    try {
      // Put the words back if they could not be delivered, so nothing is retyped.
      if (await onSend(text) === false) setDraft((current) => current || text);
    } finally { setSending(false); }
  };

  const voiceLive = started && !paused && !textOnly;
  const label = paused ? STATUS.paused : textOnly && status === 'ready' ? 'Your turn' : STATUS[status] || STATUS.ready;

  return (
    <aside className="classroom" aria-label="Class with Ms Ade">
      <div className={`classroom-head ${paused ? 'paused' : status}`}>
        <span className="classroom-avatar" aria-hidden="true">👩🏾‍🏫</span>
        <div><strong>Ms Ade</strong><span role="status">{started ? label : 'Ready when you are'}</span></div>
        {voiceLive && status === 'speaking' && <button className="classroom-small" onClick={onInterrupt}>Stop and listen to me</button>}
      </div>

      <div className="classroom-log" ref={logRef} role="log" aria-live="polite">
        {messages.map((message, index) => (
          <div key={index} className={`classroom-msg ${message.sender === 'me' ? 'me' : 'tutor'}`}>
            <span className="sr-only">{message.sender === 'me' ? 'You said' : 'Ms Ade said'}</span>
            <p>{message.text}</p>
            {onListen && message.sender !== 'me' && <button className="classroom-listen" onClick={() => onListen(message.text)}>Listen</button>}
          </div>
        ))}
        {caption && <div className="classroom-msg tutor live" aria-hidden="true"><p>{caption}</p></div>}
        {!messages.length && !caption && <p className="classroom-empty">Everything Ms Ade says is written here, so you can read along and look back.</p>}
      </div>

      {error && <p className="classroom-error" role="alert">{error}</p>}

      {!started && !complete && (
        <div className="classroom-start">
          <button className="btn btn-grape" onClick={onStartVoice}>{resuming ? 'Continue with voice' : 'Start with voice'}</button>
          <button className="btn btn-white" onClick={onStartTyping}>{resuming ? 'Continue by typing' : 'Start by typing'}</button>
        </div>
      )}
      {paused && <div className="classroom-start"><button className="btn btn-grape" onClick={onResume}>Resume class</button></div>}
      {complete && <div className="classroom-start"><button className="btn btn-primary" onClick={onQuiz}>Go to practice quiz</button></div>}
      {started && !paused && awaitingContinue && !complete && (
        <div className="classroom-start"><button className="btn btn-grape" onClick={onContinue}>Continue</button></div>
      )}

      {!paused && (
        <form className="classroom-form" onSubmit={send}>
          <textarea rows="2" maxLength="1500" aria-label="Type your answer or a question" placeholder="Type your answer or ask a question"
            value={draft} onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter' && !e.shiftKey && !e.nativeEvent.isComposing) send(e); }} />
          <button className="btn btn-grape btn-sm" type="submit" disabled={!draft.trim() || sending}>Send</button>
        </form>
      )}

      {voiceLive && micMode === 'tap' && (
        <button className={`classroom-talk ${talking ? 'on' : ''}`} aria-pressed={talking} onClick={onToggleTalking}>
          {talking ? 'Tap when you have finished' : 'Tap to talk'}
        </button>
      )}
      {!textOnly && (
        <fieldset className="classroom-mic">
          <legend>Microphone</legend>
          {MIC_OPTIONS.map(([value, text]) => (
            <button key={value} type="button" aria-pressed={micMode === value} onClick={() => onMicMode(value)}>{text}</button>
          ))}
        </fieldset>
      )}
    </aside>
  );
}
