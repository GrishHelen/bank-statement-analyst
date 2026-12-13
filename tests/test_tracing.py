import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from src.chat import BudgetExceeded, ChatSession, Message, Reply, ToolCall, Usage
from src.config import Settings, load_settings
from src.providers.openai_compatible import parse_reply
from src.tools.base import ToolRegistry
from src.tracing import Meter, TraceWriter

TOKENS = {"owner": "owner-test-token"}
FIXTURE = Path("data/sample_statement.csv")


def reply_with(prompt: int, completion: int, *calls: ToolCall) -> Reply:
    return Reply("" if calls else "Готово", tool_calls=calls, usage=Usage(prompt, completion))


def test_meter_counts_tokens_cost_and_logs_steps() -> None:
    replies = iter([reply_with(100, 20, ToolCall("1", "spending_summary", {"group_by": "month"})),
                    reply_with(300, 50)])
    meter = Meter(lambda messages, tools: next(replies), budget_tokens=10_000, price_per_1k=2.0)
    meter([Message("user", "Расходы по месяцам")], [{"name": "spending_summary"}])
    meter.record_tool("spending_summary", {"group_by": "month"}, True, "итого 100 RUB")
    meter([Message("user", "Расходы по месяцам")], [])
    totals = meter.totals()
    assert totals["model_calls"] == 2 and totals["total_tokens"] == 470 and not totals["estimated"]
    assert totals["cost_rub"] == pytest.approx(0.94)
    kinds = [event["event"] for event in meter.events]
    assert kinds == ["model_call", "tool_result", "model_call"]
    assert meter.events[0]["tool_calls"] == [{"name": "spending_summary", "arguments": {"group_by": "month"}}]
    assert meter.events[0]["tools_offered"] == ["spending_summary"]


def test_meter_estimates_tokens_when_provider_reports_none() -> None:
    meter = Meter(lambda messages, tools: Reply("Ответ из восьми слов примерно"), budget_tokens=10_000)
    meter([Message("user", "x" * 400)], [])
    assert meter.totals()["estimated"] and meter.prompt_tokens == 100


def test_budget_stops_agent_before_next_model_call() -> None:
    calls: list[int] = []

    def looping(messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
        calls.append(1)
        return reply_with(600, 100, ToolCall(str(len(calls)), "missing_tool", {}))

    meter = Meter(looping, budget_tokens=1000)
    session = ChatSession(meter, "Правила", tools=ToolRegistry([]), max_steps=10)
    with pytest.raises(BudgetExceeded, match="бюджет 1000"):
        session.ask("Посчитай всё")
    assert len(calls) == 2
    assert meter.events[-1]["event"] == "budget_exceeded"
    assert session.history == ()


def test_openai_usage_is_parsed() -> None:
    message = SimpleNamespace(content="Ответ", tool_calls=None)
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=message, finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
    )
    assert parse_reply(response).usage == Usage(12, 3)


def test_trace_settings(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("LLM_PROVIDER=openai\nOPENAI_BASE_URL=http://localhost:11434/v1\nOPENAI_MODEL=qwen3:8b\n"
                   "APP_MAX_REQUEST_TOKENS=5000\nAPP_PRICE_PER_1K_TOKENS=0.5\n", encoding="utf-8")
    settings = load_settings(env)
    assert settings.trace_file == tmp_path / "data/local/trace.jsonl"
    assert settings.max_request_tokens == 5000 and settings.price_per_1k_tokens == 0.5
    env.write_text(env.read_text(encoding="utf-8") + "APP_TRACE_FILE=off\n", encoding="utf-8")
    assert load_settings(env).trace_file is None


def test_trace_writer_appends_json_lines(tmp_path: Path) -> None:
    writer = TraceWriter(tmp_path / "logs" / "trace.jsonl")
    writer.write({"question": "Привет"})
    writer.write({"question": "Ещё"})
    lines = (tmp_path / "logs" / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["question"] for line in lines] == ["Привет", "Ещё"]


def search_then_answer(messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
    if not any(message.role == "tool" for message in messages):
        return Reply("Ищу операции Ozon", tool_calls=(ToolCall("c1", "search_transactions", {
            "text": "Ozon", "date_from": "2026-10-14", "date_to": "2026-10-14"}),), usage=Usage(900, 40))
    return Reply("Текст модели не используется", usage=Usage(1200, 30))


def make_client(tmp_path: Path, model: Any, settings: Settings) -> TestClient:
    from src.service.api import create_app

    return TestClient(create_app(tmp_path / "state.db", TOKENS, model, settings=settings),
                      headers={"Authorization": "Bearer owner-test-token"})


def start(http: TestClient) -> str:
    url = "/sessions/" + http.post("/sessions").json()["session_id"]
    assert http.put(url + "/statement", content=FIXTURE.read_bytes(),
                    headers={"Content-Type": "text/csv"}).status_code == 200
    return url


def test_service_returns_usage_and_writes_trace(tmp_path: Path) -> None:
    trace_file = tmp_path / "trace.jsonl"
    settings = replace(Settings(), trace_file=trace_file, price_per_1k_tokens=1.0)
    with make_client(tmp_path, search_then_answer, settings) as http:
        url = start(http)
        body = http.post(url + "/messages", json={"request_id": "r1", "text": "Что с Ozon 14 октября?"}).json()
    assert body["usage"]["total_tokens"] == 2170 and body["usage"]["model_calls"] == 2
    assert body["usage"]["cost_rub"] == pytest.approx(2.17)
    record = json.loads(trace_file.read_text(encoding="utf-8").splitlines()[-1])
    assert record["channel"] == "api" and record["request_id"] == "r1"
    assert "owner-test-token" not in trace_file.read_text(encoding="utf-8")
    steps = [event["event"] for event in record["events"]]
    assert steps == ["model_call", "tool_result", "model_call"]
    assert record["events"][0]["thought"] == "Ищу операции Ozon"
    tool_step = record["events"][1]
    assert tool_step["arguments"]["text"] == "Ozon" and tool_step["result"]["total_found"] == 2


def test_service_budget_stop_is_answer_without_card(tmp_path: Path) -> None:
    settings = replace(Settings(), max_request_tokens=500)
    with make_client(tmp_path, search_then_answer, settings) as http:
        url = start(http)
        body = http.post(url + "/messages", json={"request_id": "r1", "text": "Что с Ozon 14 октября?"}).json()
        assert body["type"] == "answer" and body["stopped"] == "budget"
        assert "бюджет 500" in body["text"]
        assert http.get(url).json()["pending"] is None


def test_service_keeps_compressed_memory_of_old_questions(tmp_path: Path) -> None:
    seen: list[str] = []

    def remember(messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
        seen.append(messages[0].content)
        return Reply("Уточните вопрос о выписке.")

    settings = replace(Settings(), max_history_turns=1)
    with make_client(tmp_path, remember, settings) as http:
        url = start(http)
        for index, text in enumerate(["Сколько на кафе в октябре?", "А на такси?"]):
            assert http.post(url + "/messages", json={"request_id": f"r{index}", "text": text}).status_code == 200
    with make_client(tmp_path, remember, settings) as http:
        assert http.post(url + "/messages", json={"request_id": "r2", "text": "Какие подписки?"}).status_code == 200
    assert "Сжатая память" not in seen[1]
    assert "1. Сколько на кафе в октябре?" in seen[2] and "А на такси?" not in seen[2]
