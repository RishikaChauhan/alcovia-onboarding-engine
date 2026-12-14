import copy
import itertools

from app import decision
from app.decision import DEFAULT_TREE, next_step, prune, validate


def test_default_tree_is_valid():
    assert validate(DEFAULT_TREE) == []


def test_no_exam_never_shows_exam_questions_or_content():
    answers = {"grade": "10", "exam_prep": "no"}
    seen = []
    while True:
        st = next_step(DEFAULT_TREE, answers)
        assert all(not c["id"].startswith("exam") for c in st["cards"])
        if st["done"]:
            break
        q = st["question"]
        seen.append(q["id"])
        answers[q["id"]] = q["options"][0]["value"] if q["type"] == "single" else (
            [q["options"][0]["value"]] if q["type"] == "multi" else "x")
    assert not {"exam_name", "exam_coaching"} & set(seen)
    assert "school_focus" in seen


def test_exhaustive_paths_never_contradict():
    """Walk every combination of single-choice answers: no visible question's
    condition is ever false given the answers so far."""
    singles = {q["id"]: [o["value"] for o in q["options"]] for q in DEFAULT_TREE["questions"] if q["type"] == "single"}
    for combo in itertools.product(*singles.values()):
        pick = dict(zip(singles, combo))
        answers = {}
        for _ in range(50):
            st = next_step(DEFAULT_TREE, answers)
            if st["done"]:
                break
            q = st["question"]
            assert decision.evaluate(q.get("show_if"), answers)
            answers[q["id"]] = pick.get(q["id"]) or ([q["options"][0]["value"]] if q["type"] == "multi" else "txt")


def test_changing_answer_prunes_stale_branch():
    answers = {"grade": "10", "exam_prep": "yes", "exam_name": "jee", "exam_coaching": "yes"}
    answers["exam_prep"] = "no"
    kept = prune(DEFAULT_TREE, answers)
    assert "exam_name" not in kept and "exam_coaching" not in kept


def test_validator_rejects_forward_refs_and_bad_values():
    t = copy.deepcopy(DEFAULT_TREE)
    t["questions"][0]["show_if"] = {"q": "exam_prep", "eq": "yes"}  # refers forward
    t["questions"][2]["show_if"] = {"q": "exam_prep", "eq": "maybe"}  # not an option
    errs = validate(t)
    assert any("EARLIER" in e for e in errs)
    assert any("'maybe' is not an option" in e for e in errs)


def test_unknown_is_false_even_under_not():
    assert decision.evaluate({"not": {"q": "exam_prep", "eq": "yes"}}, {}) is False
    assert decision.evaluate({"q": "exam_prep", "ne": "yes"}, {}) is False
