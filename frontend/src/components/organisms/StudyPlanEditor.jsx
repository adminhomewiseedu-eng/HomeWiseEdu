import React, { useEffect, useState } from 'react';
import { studyAPI } from '../../services/api';
import { getLevelLabel } from '../../utils/levels';
import { toggleSlot, planPayload, WEEKDAYS } from '../../utils/studyPlan';

export default function StudyPlanEditor({ childId, onSaved }) {
  const [plan, setPlan] = useState(null);
  const [form, setForm] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    let active = true;
    studyAPI.getPlan(childId).then(({ data }) => {
      if (!active) return;
      setPlan(data);
      setForm({ level: data.level, subjects: data.subject_ids, schedule: data.schedule, minutes: data.lesson_minutes, startWeek: data.start_week || '' });
    }).catch(() => { if (active) setError('The study plan could not be loaded. Please refresh the page.'); });
    return () => { active = false; };
  }, [childId]);

  if (!form) return <section className="card pad study-plan">{error ? <p role="alert">{error}</p> : <p role="status">Loading study plan…</p>}</section>;

  const change = (next) => { setNotice(''); setError(''); setForm((f) => ({ ...f, ...next })); };
  const changeLevel = async (level) => {
    setBusy(true); setError(''); setNotice('');
    try {
      const { data } = await studyAPI.getPlan(childId, level);
      const available = new Set(data.subjects.map((s) => s.id));
      setPlan(data);
      setForm((f) => ({
        ...f, level, subjects: f.subjects.filter((id) => available.has(id)),
        schedule: Object.fromEntries(Object.entries(f.schedule).map(([day, ids]) => [day, ids.filter((id) => available.has(id))])),
      }));
    } catch (_) { setError('The subjects for that level could not be loaded.'); }
    finally { setBusy(false); }
  };
  const toggleSubject = (id) => change(form.subjects.includes(id)
    ? { subjects: form.subjects.filter((s) => s !== id), schedule: Object.fromEntries(Object.entries(form.schedule).map(([d, ids]) => [d, ids.filter((s) => s !== id)])) }
    : { subjects: [...form.subjects, id] });
  const save = async () => {
    setBusy(true); setError(''); setNotice('');
    try {
      const { data } = await studyAPI.savePlan(childId, planPayload(form));
      setPlan(data); setNotice('Study plan saved.'); onSaved?.();
    } catch (e) { setError(typeof e.response?.data?.detail === 'string' ? e.response.data.detail : 'Please check the plan and try again.'); }
    finally { setBusy(false); }
  };
  const chosen = plan.subjects.filter((s) => form.subjects.includes(s.id));
  const minutesOk = Number(form.minutes) >= 10 && Number(form.minutes) <= 120;

  return (
    <section className="card pad study-plan" aria-label="Study plan">
      <h3>{plan.name}'s study plan</h3>
      <div className="study-plan-row">
        <label>Level<select value={form.level} disabled={busy} onChange={(e) => changeLevel(Number(e.target.value))}>
          {Array.from({ length: 14 }, (_, n) => <option key={n} value={n}>{getLevelLabel(n, plan.education_system)}</option>)}
        </select></label>
        <label>Lesson length (minutes)<input type="number" min="10" max="120" step="5" value={form.minutes} onChange={(e) => change({ minutes: e.target.value })} /></label>
        <label>Start from week<input type="number" min="1" max="60" placeholder="1" value={form.startWeek} onChange={(e) => change({ startWeek: e.target.value })} /></label>
      </div>

      <h4>Subjects</h4>
      {!plan.subjects.length && <p>No lessons are published at this level yet.</p>}
      <div className="study-subjects">
        {plan.subjects.map((s) => (
          <label key={s.id} className={form.subjects.includes(s.id) ? 'on' : ''}>
            <input type="checkbox" checked={form.subjects.includes(s.id)} onChange={() => toggleSubject(s.id)} />
            <span>{s.title}<small>{s.lesson_count} lesson{s.lesson_count === 1 ? '' : 's'}</small></span>
          </label>
        ))}
      </div>

      {chosen.length > 0 && <>
        <h4>Study days</h4>
        <p className="lesson-plan-hint">Tick the days for each subject. If nothing is ticked, every subject shows every day.</p>
        <div className="study-grid-wrap"><table className="study-grid">
          <thead><tr><th scope="col">Subject</th>{WEEKDAYS.map((d) => <th key={d} scope="col"><abbr title={d}>{d.slice(0, 3)}</abbr></th>)}</tr></thead>
          <tbody>{chosen.map((s) => <tr key={s.id}><th scope="row">{s.title}</th>
            {WEEKDAYS.map((d, i) => <td key={d}><label><input type="checkbox" aria-label={`${s.title} on ${d}`} checked={(form.schedule[i] || []).includes(s.id)}
              onChange={() => change({ schedule: toggleSlot(form.schedule, i, s.id) })} /></label></td>)}</tr>)}</tbody>
        </table></div>
      </>}
      {error && <p role="alert" className="classroom-error">{error}</p>}
      {notice && <p role="status" className="study-saved">{notice}</p>}
      <button className="btn btn-grape" disabled={busy || !form.subjects.length || !minutesOk} onClick={save}>{busy ? 'Please wait…' : 'Save study plan'}</button>
    </section>
  );
}
