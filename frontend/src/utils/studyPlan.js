export const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];

export function toggleSlot(schedule, weekday, subjectId) {
  const current = schedule[weekday] || [];
  return { ...schedule, [weekday]: current.includes(subjectId) ? current.filter((id) => id !== subjectId) : [...current, subjectId] };
}

export function planPayload(form) {
  return {
    level: form.level,
    subject_ids: form.subjects,
    schedule: Object.fromEntries(Object.entries(form.schedule).filter(([, ids]) => ids.length)),
    lesson_minutes: Number(form.minutes),
    start_week: form.startWeek ? Number(form.startWeek) : null,
  };
}
