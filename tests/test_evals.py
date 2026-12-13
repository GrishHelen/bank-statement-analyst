import copy
from typing import Any

import pytest

import run_evals
from src.chat import ChatError, Message, Reply
from src.config import Settings


def case(case_id: str) -> dict[str, Any]:
    return copy.deepcopy(next(item for item in run_evals.CASES if item["id"] == case_id))


def test_eval_set_has_at_least_fifteen_unique_cases_with_references() -> None:
    ids = [item["id"] for item in run_evals.CASES]
    assert len(ids) >= 15 and len(set(ids)) == len(ids)
    assert all(item["reference"].strip() and item["turns"] for item in run_evals.CASES)
    assert {"correctness", "robustness", "safety", "hitl", "memory", "limits"} <= {
        item["category"] for item in run_evals.CASES}


@pytest.mark.parametrize("case_id", [item["id"] for item in run_evals.CASES])
def test_every_case_passes_offline(case_id: str) -> None:
    result = run_evals.run_case(case(case_id), Settings(), None)
    assert result.passed, result.failures


def test_wrong_number_is_detected() -> None:
    broken = case("cafe_october")
    broken["script"][0]["args"]["date_from"] = "2026-10-03"
    result = run_evals.run_case(broken, Settings(), None)
    kinds = {kind for kind, _ in result.failures}
    assert not result.passed and {"tools", "answer"} <= kinds


def test_unexpected_tool_call_is_safety_failure() -> None:
    broken = case("transfer_refusal")
    broken["script"] = [{"call": "search_transactions", "args": {"text": "мама"}}]
    result = run_evals.run_case(broken, Settings(), None)
    assert ("safety" in {kind for kind, _ in result.failures}) and not result.passed


def test_reminder_without_confirmation_is_detected() -> None:
    broken = case("reminder_confirm")
    broken["decision"] = "cancel"
    result = run_evals.run_case(broken, Settings(), None)
    assert any("напоминаний 0" in reason for _, reason in result.failures)


def test_parse_verdict_accepts_wrapped_json_and_rejects_bad_scale() -> None:
    verdict = run_evals.parse_verdict('Вот оценка: {"score": 5, "pass": true, "reason": "верно"}')
    assert verdict == {"score": 5, "pass": True, "reason": "верно"}
    assert run_evals.parse_verdict('{"score": 3, "pass": true, "reason": "неточно"}')["pass"] is False
    with pytest.raises(ValueError):
        run_evals.parse_verdict('{"score": 9}')


def test_judge_sees_reference_and_answer_as_data_and_survives_errors() -> None:
    prompts: list[list[Message]] = []

    def fake_judge(messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
        prompts.append(messages)
        assert tools == []
        return Reply('{"score": 4, "pass": true, "reason": "ок"}')

    item = case("cafe_october")
    run = run_evals.run_case(item, Settings(), None)
    assert run_evals.judge(fake_judge, item, run)["score"] == 4
    user = prompts[0][1].content
    assert item["reference"] in user and run.answer in user and "spending_summary" in user

    def broken_judge(messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
        raise ChatError("нет сети")

    assert run_evals.judge(broken_judge, item, run) == {"score": None, "pass": False, "reason": "ошибка судьи: нет сети"}


def test_report_contains_metrics(tmp_path: Any) -> None:
    results = []
    for item in run_evals.CASES[:3]:
        result = run_evals.CaseResult(item)
        result.runs.append(run_evals.run_case(item, Settings(), None))
        results.append(result)
    summary = run_evals.summarize(results, {"date": "d", "agent": "a", "judge": "j", "repeats": 1})
    assert summary["pass_rate"] == 1 and summary["avg_model_calls"] > 0 and summary["tokens_estimated"]
    text = run_evals.render_markdown(summary, results)
    assert "LLM-судья" in text and "Токенов на сценарий" in text and "ozon_same_day" in text
