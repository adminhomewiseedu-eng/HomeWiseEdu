import React, { useEffect, useState } from 'react';
import { studyAPI } from '../../services/api';
import { localDate } from '../../utils/lessonSelection';

const ACTION = { completed: 'Review', in_progress: 'Resume', not_started: 'Start' };

export default function TodayPlan({ childId, onStartLesson }) {
  const [data, setData] = useState(null);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    setError(false);
    studyAPI.getToday(childId, localDate()).then((r) => { if (active) setData(r.data); }).catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [childId, attempt]);

  return (
    <section className="card pad today-plan" aria-label="Today's subjects">
      <h3>{data ? `${data.weekday}'s subjects` : "Today's subjects"}</h3>
      {error && <><p role="alert">Today's subjects could not be loaded.</p><button className="btn btn-grape btn-sm" onClick={() => setAttempt((n) => n + 1)}>Try again</button></>}
      {!data && !error && <p role="status">Loading today's subjects…</p>}
      {data && !data.is_study_day && <p>{data.has_schedule ? `No study planned today.${data.next_study_day ? ` Your next study day is ${data.next_study_day}.` : ''} You can still choose any lesson below.` : 'No subjects are set up yet. Ask your parent to add them in your study plan.'}</p>}
      {data?.is_study_day && !data.items.length && <p>There are no lessons waiting for today's subjects.</p>}
      {data?.items.length > 0 && <ul className="today-list">{data.items.map((item) => (
        <li key={item.subject_id} className={item.status}>
          <div>
            <strong>{item.subject}</strong>
            <span>{item.title}</span>
            <small>Week {item.week} · Lesson {item.lesson_number} · {data.lesson_minutes} minutes{item.status === 'completed' ? ' · Done today' : ''}</small>
          </div>
          <button className={`btn btn-sm ${item.status === 'completed' ? 'btn-white' : 'btn-primary'}`} onClick={() => onStartLesson(item)}>{ACTION[item.status]}</button>
        </li>))}</ul>}
    </section>
  );
}
