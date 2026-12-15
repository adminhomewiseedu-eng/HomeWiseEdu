"""Printable lesson notes and activity sheets."""
import re
from pathlib import Path

from fpdf import FPDF
from fpdf.enums import XPos, YPos

from .lesson_materials import as_list, question_text, worked_examples

FONTS = Path(__file__).resolve().parent.parent / "assets" / "fonts"
PLUM, INK, SOFT = (76, 29, 107), (42, 27, 61), (107, 91, 123)


def _text(value) -> str:
    text = re.sub(r"[\U00010000-\U0010ffff☀-➿️‍]", "", str(value or ""))
    return re.sub(r"[ \t]+", " ", text.replace("**", "")).strip()


class _Sheet(FPDF):
    def __init__(self, subtitle: str):
        super().__init__(format="A4")
        self.subtitle = subtitle
        self.add_font("Sans", "", str(FONTS / "DejaVuSans.ttf"))
        self.add_font("Sans", "B", str(FONTS / "DejaVuSans-Bold.ttf"))
        self.set_auto_page_break(True, 18)
        self.set_margins(18, 16)
        self.add_page()

    def footer(self):
        self.set_y(-13)
        self.set_font("Sans", "", 8)
        self.set_text_color(*SOFT)
        self.cell(0, 6, f"HomeWiseEdu   |   {self.subtitle[:80]}   |   Page {self.page_no()}", align="C")

    def write_block(self, text, size=10.5, style="", color=INK, gap=2.0, indent=0):
        text = _text(text)
        if not text:
            return
        self.set_font("Sans", style, size)
        self.set_text_color(*color)
        self.set_x(self.l_margin + indent)
        self.multi_cell(self.epw - indent, size * 0.56, text, align="L", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        self.ln(gap)

    def section(self, title, body):
        """body: list of (text, kwargs); skipped when nothing readable is in it."""
        body = [(t, k) for t, k in body if _text(t)]
        if not body:
            return
        if self.will_page_break(26):
            self.add_page()
        self.ln(2)
        self.write_block(title, 13.5, "B", PLUM, 1.5)
        for text, options in body:
            self.write_block(text, **options)

    def lines(self, count=3):
        self.set_draw_color(200, 190, 212)
        for _ in range(count):
            if self.will_page_break(9):
                self.add_page()
            self.ln(8)
            self.line(self.l_margin, self.get_y(), self.w - self.r_margin, self.get_y())
        self.ln(4)


def _bullets(items):
    return [(f"•  {_text(i)}", {"indent": 2, "gap": 1.2}) for i in items if _text(i)]


def _head(pdf, lesson, day, level_label, week, kind):
    subject = lesson.unit.subject.title if lesson.unit and lesson.unit.subject else "Lesson"
    pdf.write_block(kind, 9, "B", SOFT, 1)
    pdf.write_block(lesson.title, 19, "B", PLUM, 1.5)
    pdf.write_block(f"{subject}  |  {level_label}  |  Week {week}  |  Lesson {lesson.order_num or 1}", 9.5, "", SOFT, 2)


def _activity(pdf, activity, write_lines):
    pdf.section(activity["title"], [(f"About {activity['minutes']} minutes", {"size": 9.5, "color": SOFT}),
                                    *([("You will need: " + ", ".join(activity["materials"]), {})] if activity["materials"] else []),
                                    *[(f"{i}.  {s}", {"indent": 2, "gap": 1.2}) for i, s in enumerate(activity["steps"], 1)]])
    pdf.section("Questions", [("Write your answers, then share them with Ms Ade.", {"color": SOFT, "size": 9.5})])
    for number, question in enumerate(activity["questions"], 1):
        if pdf.will_page_break(34 if write_lines else 12):
            pdf.add_page()
        pdf.write_block(f"{number}.  {question}", indent=2)
        if write_lines:
            pdf.lines()


def activity_pdf(lesson, day, level_label, week, materials) -> bytes:
    pdf = _Sheet(lesson.title)
    _head(pdf, lesson, day, level_label, week, "ACTIVITY SHEET")
    pdf.write_block("Name: ______________________________     Date: ____________________", 10, gap=2)
    _activity(pdf, materials["activity"], True)
    return bytes(pdf.output())


def lesson_pdf(lesson, day, level_label, week, materials) -> bytes:
    pdf = _Sheet(lesson.title)
    _head(pdf, lesson, day, level_label, week, "LESSON NOTES FOR REVISION")
    pick = lambda name, default=None: getattr(day, name, None) or default
    paragraphs = lambda value: [(p, {}) for p in re.split(r"\n\s*\n", str(value or "")) if p.strip()]

    pdf.section("What you will learn", _bullets(as_list(pick("learning_objectives")) or as_list(lesson.objectives)))
    pdf.section("Where this knowledge comes from", paragraphs(pick("origin_of_knowledge")))
    pdf.section("Introduction", paragraphs(pick("ai_script")))
    pdf.section("The lesson", paragraphs(pick("key_concept", lesson.learn_content)))
    examples = []
    for number, item in enumerate(worked_examples(lesson, day), 1):
        examples.append((f"Example {number}: {question_text(item)}", {"style": "B", "gap": 1}))
        if isinstance(item, dict):
            steps = next((item[k] for k in ("steps", "hints", "explanation") if item.get(k)), None)
            examples += [(f"{n}.  {s if not isinstance(s, dict) else question_text(s)}", {"indent": 4, "gap": 1})
                         for n, s in enumerate(as_list(steps), 1)]
            if item.get("answer") or item.get("solution"):
                examples.append((f"Answer: {item.get('answer') or item.get('solution')}", {"indent": 4}))
    pdf.section("Worked examples", examples)
    words = []
    for entry in as_list(pick("vocabulary")) or as_list(lesson.vocabulary):
        if isinstance(entry, dict):
            word, meaning = entry.get("word") or entry.get("term"), entry.get("definition") or entry.get("meaning")
            words.append(f"{word}: {meaning}" if meaning else word)
        else:
            words.append(entry)
    pdf.section("Key words", _bullets(words))
    pdf.section("In real life", paragraphs(pick("real_world_context")))
    pdf.section("Things to remember", _bullets(as_list(lesson.key_points)))
    pdf.section("Practice questions", [(f"{n}.  {question_text(q)}", {"indent": 2}) for n, q in
                                       enumerate(as_list(pick("practice_questions")), 1)])
    pdf.section("Character connection", paragraphs(pick("character_reference", lesson.character_connection)))
    pdf.section("Bible connection", [(v, {}) for v in (pick("bible_reference"), pick("biblical_theme"),
                                                       pick("biblical_application", lesson.bible_reflection)) if v])
    _activity(pdf, materials["activity"], False)
    reading = materials.get("reading")
    if reading:
        title = reading["title"] + (f" by {reading['author']}" if reading["author"] else "")
        pdf.section("Recommended reading", [(title, {"style": "B"}), (reading["why"], {}), *_bullets(reading["questions"])])
    return bytes(pdf.output())
