# Study plans, timed lessons and the written classroom

Local work on `work/kedia-changes`, based on live commit ea6a625. Not deployed.
Release needs migration `0015_learning_schedule` (additive) and `MIGRATION_HEAD` to match.

- **Plans** (`/api/study/plan`, `/today`): a parent sets level, subjects, study days, lesson length (10-120 min) and a
  start week. Students can read the plan, not change it. Saving never touches progress. The family's own date picks the weekday.
- **Week number**: the authored `curriculum_week` when present, otherwise the lesson's position in its subject and level.
- **Timer**: `lesson_sessions.active_seconds` counts unpaused time, capped by server time.
- **Teaching phases**: after `MASTERY_CHECK` a timed lesson runs `EXTENDED_PRACTICE` until five minutes remain, then
  `NOTES_REVIEW`, then `LESSON_SUMMARY`. Mastery rules are unchanged: evidence is still required.
- **Marking**: a missed question is hinted and re-asked word for word, because the stored question is the one marked. After
  three misses it is explained and replaced; mastery is not granted.
- **Microphone** (`voice.py` `MIC_PROFILES`): quiet room, noisy room, tap to talk. Volume-based detection replaces eager semantic detection.
- **Materials**: activity and reading are generated once per lesson day, stored in `lesson_materials`, and cleared when the lesson
  is edited or re-imported. Without the AI service a version built from the curriculum is shown and not stored.
- **PDFs**: `notes.pdf` and `activity.pdf`, with bundled DejaVu fonts for maths symbols.

Not yet verified: live Realtime voice (needs an OpenAI key and a real microphone) and the migration on PostgreSQL.
