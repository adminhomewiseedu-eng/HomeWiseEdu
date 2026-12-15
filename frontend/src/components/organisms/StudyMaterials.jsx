import React, { useEffect, useState } from 'react';
import { studyAPI } from '../../services/api';

function StudyChat({ childId, lessonId, dayNumber, kind, initial, prompt }) {
  const [messages, setMessages] = useState(initial || []);
  const [draft, setDraft] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const send = async (event) => {
    event.preventDefault();
    const text = draft.trim();
    if (!text || busy) return;
    setBusy(true); setError('');
    const before = messages;
    setMessages([...before, { sender: 'me', text }]);
    setDraft('');
    try { setMessages((await studyAPI.sendChat(childId, lessonId, dayNumber, kind, text)).data.messages); }
    catch (e) {
      setMessages(before); setDraft(text);
      setError(typeof e.response?.data?.detail === 'string' ? e.response.data.detail : 'That could not be sent. Please try again.');
    } finally { setBusy(false); }
  };
  return (
    <div className="study-chat">
      <div role="log" aria-live="polite" className="study-chat-log">
        {messages.map((m, i) => <div key={i} className={`classroom-msg ${m.sender === 'me' ? 'me' : 'tutor'}`}><p>{m.text}</p></div>)}
        {busy && <p className="classroom-empty">Ms Ade is replying…</p>}
      </div>
      {error && <p role="alert" className="classroom-error">{error}</p>}
      <form className="classroom-form" onSubmit={send}>
        <textarea rows="2" maxLength="1500" aria-label={prompt} placeholder={prompt} value={draft} onChange={(e) => setDraft(e.target.value)} />
        <button className="btn btn-grape btn-sm" disabled={!draft.trim() || busy}>Send</button>
      </form>
    </div>
  );
}

export default function StudyMaterials({ childId, lessonId, dayNumber, onDownload }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [pdfState, setPdfState] = useState('');

  useEffect(() => {
    let active = true;
    setData(null); setError(false);
    studyAPI.getMaterials(childId, lessonId, dayNumber)
      .then((r) => { if (active) setData(r.data); })
      .catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [childId, lessonId, dayNumber, attempt]);

  if (error) return <section className="doc-chapter study-block"><p role="alert">The activity could not be loaded.</p><button className="btn btn-grape btn-sm" onClick={() => setAttempt((n) => n + 1)}>Try again</button></section>;
  if (!data) return <section className="doc-chapter study-block"><p role="status">Preparing your activity and reading…</p></section>;

  const download = async () => {
    setPdfState('busy');
    try { await onDownload(); setPdfState(''); } catch (_) { setPdfState('error'); }
  };
  const { activity, reading, chats = {} } = data;
  const key = `${lessonId}:${dayNumber}`;
  return (
    <>
      <section className="doc-chapter study-block">
        <div className="study-head"><h2>{activity.title}</h2><button className="doc-pdf-btn inline" onClick={download} disabled={pdfState === 'busy'}>{pdfState === 'busy' ? 'Preparing…' : 'Download activity (PDF)'}</button></div>
        {pdfState === 'error' && <p role="alert" className="doc-pdf-error">The PDF could not be prepared. Please try again.</p>}
        <p className="study-meta">About {activity.minutes} minutes{activity.materials.length ? `. You will need: ${activity.materials.join(', ')}` : ''}</p>
        <ol>{activity.steps.map((s, i) => <li key={i}>{s}</li>)}</ol>
        <h3>Questions</h3>
        <ol>{activity.questions.map((q, i) => <li key={i}>{q}</li>)}</ol>
        <h3>Share your answers with Ms Ade</h3>
        <StudyChat key={`a${key}`} {...{ childId, lessonId, dayNumber }} kind="activity" initial={chats.activity} prompt="Type an answer from the activity" />
      </section>
      {reading && (
        <section className="doc-chapter study-block">
          <h2>Recommended reading</h2>
          <p><strong>{reading.title}</strong>{reading.author ? ` by ${reading.author}` : ''}</p>
          <p>{reading.why}</p>
          {reading.questions.length > 0 && <><h3>Think about</h3><ul>{reading.questions.map((q, i) => <li key={i}>{q}</li>)}</ul></>}
          <h3>Talk about the book with Ms Ade</h3>
          <StudyChat key={`r${key}`} {...{ childId, lessonId, dayNumber }} kind="reading" initial={chats.reading} prompt="Tell Ms Ade what you read" />
        </section>
      )}
    </>
  );
}
