import json
import time
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from src.chat import AskModel, BudgetExceeded, Message, Reply, Usage

THOUGHT_CHARS = 500


def estimate_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def estimate_usage(messages: list[Message], tools: list[dict[str, Any]], reply: Reply) -> Usage:
    prompt = sum(estimate_tokens(message.content) for message in messages)
    prompt += estimate_tokens(json.dumps(tools, ensure_ascii=False)) if tools else 0
    calls = json.dumps([[call.name, call.arguments] for call in reply.tool_calls], ensure_ascii=False)
    return Usage(prompt, estimate_tokens(reply.text) + (estimate_tokens(calls) if reply.tool_calls else 0))


class Meter:
    def __init__(self, ask_model: AskModel, budget_tokens: int, price_per_1k: float = 0.0) -> None:
        self.ask_model = ask_model
        self.budget_tokens = budget_tokens
        self.price_per_1k = price_per_1k
        self.events: list[dict[str, Any]] = []
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.estimated = False
        self.latency_ms = 0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def __call__(self, messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
        if self.total_tokens >= self.budget_tokens:
            self.events.append({"event": "budget_exceeded", "spent": self.total_tokens, "budget": self.budget_tokens})
            raise BudgetExceeded(
                f"Запрос остановлен: израсходован бюджет {self.budget_tokens} токенов. "
                "Уточните вопрос или разбейте его на части."
            )
        started = time.perf_counter()
        reply = self.ask_model(messages, tools)
        elapsed = round((time.perf_counter() - started) * 1000)
        usage = reply.usage
        estimated = usage is None
        if usage is None:
            usage = estimate_usage(messages, tools, reply)
        self.calls += 1
        self.prompt_tokens += usage.prompt_tokens
        self.completion_tokens += usage.completion_tokens
        self.estimated = self.estimated or estimated
        self.latency_ms += elapsed
        self.events.append({
            "event": "model_call",
            "step": self.calls,
            "tools_offered": [tool["name"] for tool in tools],
            "thought": reply.text[:THOUGHT_CHARS],
            "tool_calls": [{"name": call.name, "arguments": call.arguments} for call in reply.tool_calls],
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "estimated": estimated,
            "latency_ms": elapsed,
        })
        return reply

    def record_tool(self, name: str, arguments: Any, ok: bool, details: dict[str, Any] | str) -> None:
        self.events.append({"event": "tool_result", "tool": name, "arguments": arguments, "ok": ok,
                            "result": details})

    def totals(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "model_calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "estimated": self.estimated,
            "latency_ms": self.latency_ms,
        }
        if self.price_per_1k:
            result["cost_rub"] = round(self.total_tokens / 1000 * self.price_per_1k, 4)
        return result


class TraceWriter:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.lock = Lock()

    def write(self, record: dict[str, Any]) -> None:
        if self.path is None:
            return
        line = json.dumps({"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **record},
                          ensure_ascii=False, default=str)
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as file:
                file.write(line + "\n")
