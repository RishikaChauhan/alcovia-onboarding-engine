"""Adaptive onboarding decision model (rule-based, admin-editable).

Tree = ordered `questions` + `content` cards, each with an optional `show_if`
condition over earlier answers. Next question = first unanswered question
whose condition is TRUE.

Why this guarantees "never contradict an answer":
* Conditions are three-valued: anything that references an unanswered
  question evaluates to FALSE (we only show what we *know* applies).
* The validator forces conditions to reference only EARLIER questions and
  only real option values -> no cycles, no typos silently hiding/showing things.
* The server only accepts an answer for the question it currently offers.
* If an earlier answer changes, answers to questions that are no longer
  visible are pruned, so stale branches can't leak back.

Condition grammar:
  {"q": "id", "eq": v} | {"q": "id", "ne": v} | {"q": "id", "in": [..]}
  {"q": "id", "not_in": [..]} | {"q": "id", "includes": v}  (multi-select)
  {"q": "id", "exists": true} | {"all": [..]} | {"any": [..]} | {"not": cond}
"""
from typing import Any

QTYPES = {"single", "multi", "text"}

DEFAULT_TREE: dict = {
    "questions": [
        {"id": "grade", "text": "Which grade are you in?", "type": "single",
         "options": [{"value": "8", "label": "Grade 8"}, {"value": "9", "label": "Grade 9"},
                     {"value": "10", "label": "Grade 10"}, {"value": "11", "label": "Grade 11"},
                     {"value": "12", "label": "Grade 12"}]},
        {"id": "exam_prep", "text": "Are you preparing for a competitive exam?", "type": "single",
         "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]},
        {"id": "exam_name", "text": "Which exam are you preparing for?", "type": "single",
         "show_if": {"q": "exam_prep", "eq": "yes"},
         "options": [{"value": "jee", "label": "JEE"}, {"value": "neet", "label": "NEET"},
                     {"value": "cuet", "label": "CUET"}, {"value": "olympiad", "label": "Olympiad"},
                     {"value": "other", "label": "Other"}]},
        {"id": "exam_coaching", "text": "Do you attend coaching for it?", "type": "single",
         "show_if": {"q": "exam_prep", "eq": "yes"},
         "options": [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No, self-study"}]},
        {"id": "school_focus", "text": "Which school subjects do you want help with?", "type": "multi",
         "show_if": {"q": "exam_prep", "eq": "no"},
         "options": [{"value": "maths", "label": "Maths"}, {"value": "science", "label": "Science"},
                     {"value": "english", "label": "English"}, {"value": "social", "label": "Social Studies"}]},
        {"id": "study_hours", "text": "How many hours do you study outside school each day?", "type": "single",
         "options": [{"value": "lt1", "label": "Less than 1"}, {"value": "1to3", "label": "1-3"},
                     {"value": "gt3", "label": "More than 3"}]},
        {"id": "blocker", "text": "What gets in the way the most?", "type": "multi",
         "options": [{"value": "phone", "label": "Phone / social media"}, {"value": "motivation", "label": "Motivation"},
                     {"value": "time", "label": "Not enough time"}, {"value": "understanding", "label": "Understanding concepts"}]},
        {"id": "sleep", "text": "How many hours do you usually sleep?", "type": "single",
         "options": [{"value": "lt6", "label": "Less than 6"}, {"value": "6to8", "label": "6-8"},
                     {"value": "gt8", "label": "More than 8"}]},
        {"id": "has_idea", "text": "Do you already have a business idea?", "type": "single",
         "options": [{"value": "yes", "label": "Yes!"}, {"value": "no", "label": "Not yet"}]},
        {"id": "idea", "text": "Describe your idea in one or two lines.", "type": "text",
         "show_if": {"q": "has_idea", "eq": "yes"}},
        {"id": "interests", "text": "Which areas excite you?", "type": "multi",
         "show_if": {"q": "has_idea", "eq": "no"},
         "options": [{"value": "tech", "label": "Tech & apps"}, {"value": "food", "label": "Food"},
                     {"value": "fashion", "label": "Fashion"}, {"value": "social", "label": "Social impact"},
                     {"value": "content", "label": "Content creation"}]},
    ],
    "content": [
        {"id": "exam_plan", "title": "Your exam plan",
         "body": "Your mentor will build a weekly exam-prep plan around your coaching schedule.",
         "show_if": {"q": "exam_prep", "eq": "yes"}},
        {"id": "school_plan", "title": "School-first plan",
         "body": "We'll focus on strong school fundamentals in the subjects you picked.",
         "show_if": {"q": "exam_prep", "eq": "no"}},
        {"id": "sleep_tip", "title": "Sleep matters",
         "body": "Teens need 8+ hours. We'll track sleep alongside study to find your best rhythm.",
         "show_if": {"q": "sleep", "eq": "lt6"}},
        {"id": "phone_tip", "title": "Taming the phone",
         "body": "Try our focus-timer: 25 min study, 5 min break, phone in another room.",
         "show_if": {"q": "blocker", "includes": "phone"}},
        {"id": "founder", "title": "Founder track",
         "body": "Great - you'll pitch your idea to your mentor in week 2.",
         "show_if": {"q": "has_idea", "eq": "yes"}},
    ],
}

_MISSING = object()


def evaluate(cond: dict | None, answers: dict[str, Any]) -> bool:
    if not cond:
        return True
    if "all" in cond:
        return all(evaluate(c, answers) for c in cond["all"])
    if "any" in cond:
        return any(evaluate(c, answers) for c in cond["any"])
    if "not" in cond:
        inner = cond["not"]
        # not(...) over an unknown answer is still unknown -> False
        if not _refs_known(inner, answers):
            return False
        return not evaluate(inner, answers)
    val = answers.get(cond["q"], _MISSING)
    if val is _MISSING:
        return False
    if "exists" in cond:
        return bool(cond["exists"])
    if "eq" in cond:
        return val == cond["eq"]
    if "ne" in cond:
        return val != cond["ne"]
    if "in" in cond:
        return val in cond["in"]
    if "not_in" in cond:
        return val not in cond["not_in"]
    if "includes" in cond:
        return isinstance(val, list) and cond["includes"] in val
    raise ValueError(f"unknown operator in {cond}")


def _refs(cond: dict | None) -> list[str]:
    if not cond:
        return []
    for k in ("all", "any"):
        if k in cond:
            return [r for c in cond[k] for r in _refs(c)]
    if "not" in cond:
        return _refs(cond["not"])
    return [cond["q"]]


def _refs_known(cond, answers) -> bool:
    return all(r in answers for r in _refs(cond))


def _leaf_values(cond: dict | None):
    if not cond:
        return
    for k in ("all", "any"):
        if k in cond:
            for c in cond[k]:
                yield from _leaf_values(c)
            return
    if "not" in cond:
        yield from _leaf_values(cond["not"])
        return
    for op in ("eq", "ne", "includes"):
        if op in cond:
            yield cond["q"], [cond[op]]
    for op in ("in", "not_in"):
        if op in cond:
            yield cond["q"], list(cond[op])


def validate(tree: dict) -> list[str]:
    errs = []
    qs = tree.get("questions")
    if not isinstance(qs, list) or not qs:
        return ["tree must have a non-empty 'questions' list"]
    seen: dict[str, dict] = {}
    for i, q in enumerate(qs):
        qid = q.get("id")
        where = f"questions[{i}] ({qid})"
        if not qid or not isinstance(qid, str):
            errs.append(f"{where}: missing id")
            continue
        if qid in seen:
            errs.append(f"{where}: duplicate id")
        if not q.get("text"):
            errs.append(f"{where}: missing text")
        if q.get("type") not in QTYPES:
            errs.append(f"{where}: type must be one of {sorted(QTYPES)}")
        if q.get("type") in ("single", "multi") and not q.get("options"):
            errs.append(f"{where}: needs options")
        errs += _check_cond(q.get("show_if"), seen, where)
        seen[qid] = q
    for i, c in enumerate(tree.get("content", [])):
        where = f"content[{i}] ({c.get('id')})"
        if not c.get("id") or not c.get("body"):
            errs.append(f"{where}: needs id and body")
        errs += _check_cond(c.get("show_if"), seen, where)
    return errs


def _check_cond(cond, earlier: dict[str, dict], where: str) -> list[str]:
    errs = []
    try:
        evaluate(cond, {})
    except Exception as e:  # noqa: BLE001
        return [f"{where}: bad condition: {e}"]
    for ref in _refs(cond):
        if ref not in earlier:
            errs.append(f"{where}: show_if references '{ref}', which must be an EARLIER question")
    for ref, values in _leaf_values(cond):
        q = earlier.get(ref)
        if q and q.get("options"):
            allowed = {o["value"] for o in q["options"]}
            for v in values:
                if v not in allowed:
                    errs.append(f"{where}: '{v}' is not an option of '{ref}'")
    return errs


def visible_questions(tree: dict, answers: dict) -> list[dict]:
    return [q for q in tree["questions"] if evaluate(q.get("show_if"), answers)]


def prune(tree: dict, answers: dict) -> dict:
    """Drop answers to questions that are no longer visible (iterate to a fixpoint)."""
    current = dict(answers)
    while True:
        vis = {q["id"] for q in visible_questions(tree, current)}
        kept = {k: v for k, v in current.items() if k in vis}
        if kept == current:
            return kept
        current = kept


def next_step(tree: dict, answers: dict) -> dict:
    answers = prune(tree, answers)
    visible = visible_questions(tree, answers)
    pending = [q for q in visible if q["id"] not in answers]
    cards = [c for c in tree.get("content", []) if evaluate(c.get("show_if"), answers)]
    total = len(visible)
    return {
        "done": not pending,
        "question": pending[0] if pending else None,
        "cards": cards,
        "progress": {"answered": total - len(pending), "total": total},
    }


def validate_answer(q: dict, value) -> str | None:
    if q["type"] == "text":
        if not isinstance(value, str) or not value.strip() or len(value) > 1000:
            return "please enter some text (max 1000 chars)"
        return None
    allowed = {o["value"] for o in q["options"]}
    if q["type"] == "single":
        return None if value in allowed else "invalid option"
    if not isinstance(value, list) or not value or any(v not in allowed for v in value):
        return "choose at least one valid option"
    return None
