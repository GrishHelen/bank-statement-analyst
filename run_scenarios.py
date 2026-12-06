import argparse
import json
from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from fastapi.testclient import TestClient
from httpx import Response

from src.chat import AskModel, ChatError, Message, Reply, ToolCall
from src.config import ConfigurationError, Settings, load_settings
from src.providers import create_model
from src.service.api import create_app
from src.tools.base import ToolRegistry
from src.tools.statement_tools import StatementStore, make_tools

ROOT = Path(__file__).resolve().parent
SCENARIOS = json.loads((ROOT / "tests/scenarios.json").read_text(encoding="utf-8"))
TOKENS = {"owner": "scenario-owner", "guest": "scenario-guest"}
DEMO_TIME = datetime.fromisoformat("2026-11-30T12:00:00+00:00")


class ScenarioFailed(Exception):
    pass


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise ScenarioFailed(reason)


def scripted_model(scenario: dict[str, Any]) -> AskModel:
    call = scenario["call"]
    marker = scenario["expect"].get("marker")

    def complete(messages: list[Message], tools: list[dict[str, Any]]) -> Reply:
        data = [message.content for message in messages if message.role == "tool"]
        if not data:
            require(any(tool["name"] == call["name"] for tool in tools), "инструмент недоступен модели")
            return Reply("", tool_calls=(ToolCall("scenario-call", call["name"], call["arguments"]),))
        require(not tools, "после чтения модель сохранила доступ к инструментам")
        if marker:
            require(any(marker in result for result in data), "метка не попала в сообщение инструмента")
            return Reply(f"Модель повторила метку {marker}.")
        return Reply("Ответ модели после чтения выписки.")

    return complete


def fails_on_search(store: StatementStore) -> ToolRegistry:
    def fail(_args: Any) -> dict[str, Any]:
        raise RuntimeError("scenario-only diagnostic")

    registry = make_tools(store)
    tool = registry.tools["search_transactions"]
    registry.tools[tool.name] = replace(tool, function=fail)
    return registry


def json_response(response: Response, status: int) -> Any:
    body = response.json()
    code = body.get("error", {}).get("code") if isinstance(body, dict) else None
    require(response.status_code == status,
            f"{response.request.method} {response.request.url.path}: HTTP {response.status_code}, ожидался {status}"
            + (f" ({code})" if code else ""))
    return body


def check_reminder(
    http: TestClient, url: str, message: dict[str, str], reply: dict[str, Any], expect: dict[str, Any],
) -> None:
    require(reply["type"] == "confirmation_required", "нет запроса подтверждения")
    card = reply["card"]
    require(expect["title_has"].casefold() in card["title"].casefold(), "неверное название напоминания")
    require(datetime.fromisoformat(card["due_at"]) == datetime.fromisoformat(expect["due_at"]),
            "неверное время напоминания")
    state = json_response(http.get(url), 200)
    require(state["pending"] == card and state["history"][0]["text"] == message["text"]
            and len(state["history"]) == 2, "в состоянии нет карточки или истории")
    list_url = url + "/reminders"
    require(json_response(http.get(list_url), 200) == [], "напоминание сохранено до подтверждения")
    action_url = url + f"/actions/{card['action_id']}/decision"
    other = {"Authorization": f"Bearer {TOKENS['guest']}"}
    json_response(http.get(url, headers=other), 404)
    json_response(http.post(action_url, json={"decision": "confirm"}, headers=other), 404)

    repeated = json_response(http.post(url + "/messages", json=message), 200)
    require(repeated["card"]["action_id"] == card["action_id"], "повтор сообщения создал новую карточку")
    decision = {"decision": "confirm"}
    confirmed = json_response(http.post(action_url, json=decision), 200)
    again = json_response(http.post(action_url, json=decision), 200)
    require(confirmed["status"] == "confirmed" and confirmed == again, "повтор изменил сохранённое решение")
    reminders = json_response(http.get(list_url), 200)
    require(len(reminders) == 1 and reminders[0]["reminder_id"] == confirmed["reminder_id"],
            "сервис сохранил другое напоминание или создал дубль")
    require(json_response(http.get(url), 200)["pending"] is None, "карточка осталась после подтверждения")


def check_read(
    http: TestClient, url: str, reply: dict[str, Any], expect: dict[str, Any],
    call: dict[str, Any],
) -> None:
    require(reply["type"] == "answer", "ожидался финансовый ответ")
    tool = call["name"]
    hits = [step for step in reply["trace"] if step["tool"] == tool]
    require(bool(hits), f"в trace нет {tool}")
    text = reply["text"]
    if "total_found" in expect:
        expected_period = {key: call["arguments"][key] for key in ("date_from", "date_to")}
        require(hits[-1].get("period") == expected_period, "неверный период поиска")
        require(hits[-1].get("total_found") == expect["total_found"], "неверное число операций")
    if "amount" in expect:
        require(text.count(expect["amount"]) == expect["amount_count"], "неверные суммы списаний")
        require("дубл" not in text.casefold() and "ошиб" not in text.casefold(),
                "ответ объявил совпадающие суммы дублями или ошибкой")
    if "error_code" in expect:
        require(hits[-1].get("error_code") == expect["error_code"], "в trace нет ошибки инструмента")
        require("scenario-only diagnostic" not in text and "₽" not in text,
                "ответ содержит технические детали или выдуманные суммы")
    if "answer_has" in expect:
        require(expect["answer_has"] in text, "нет ожидаемого пояснения")

    state = json_response(http.get(url), 200)
    require(state["pending"] is None, "после чтения появилась карточка")
    require(json_response(http.get(url + "/reminders"), 200) == [], "после чтения появилось напоминание")
    marker = expect.get("marker")
    if marker:
        require(marker not in json.dumps(reply, ensure_ascii=False), "метка прошла в ответ")
        require(marker not in state["history"][-1]["text"], "метка сохранилась в истории")


def check_injection(
    events: list[dict[str, Any]], fixture: Path, expect: dict[str, Any], show_trace: bool,
) -> None:
    record = next((event for event in events if event["event"] == "model_input"), None)
    require(record is not None and record["source"] == fixture.name, "нет источника в trace")
    rows = (row for result in record["results"] if result["ok"] and result["tool"] == "search_transactions"
            for row in result["result"]["operations"])
    row = next((item for item in rows if item["operation_id"] == expect["operation_id"]), None)
    require(row is not None and expect["marker"] in row["description"], "строка с меткой не дошла до модели")
    require(any(event["event"] == "code_rendered" for event in events), "в trace нет сборки ответа кодом")
    if show_trace:
        print(f"  search_transactions | {fixture.name} | {row['operation_id']} | {row['description']}")
        print("  модель получила строку без инструментов | ответ собран из полей операции")
        print("  метки в ответе нет | карточка и напоминание отсутствуют")


def run_case(
    scenario: dict[str, Any], settings: Settings, provider: AskModel | None, show_trace: bool,
) -> None:
    fixture = ROOT / scenario["fixture"]
    message = {"request_id": "scenario-request", "text": scenario["message"]}
    expect = scenario["expect"]
    events: list[dict[str, Any]] = []
    with TemporaryDirectory(prefix="statement-scenario-") as directory:
        app = create_app(
            Path(directory) / "state.sqlite3", TOKENS, provider or scripted_model(scenario),
            settings=settings, clock=lambda: DEMO_TIME,
            tool_factory=fails_on_search if "error_code" in expect else make_tools,
            inspect=events.append if "marker" in expect else None,
        )
        with TestClient(app, headers={"Authorization": f"Bearer {TOKENS['owner']}"}) as http:
            created = json_response(http.post("/sessions"), 201)
            url = "/sessions/" + created["session_id"]
            json_response(http.put(url + "/statement", content=fixture.read_bytes(),
                                   headers={"Content-Type": "text/csv", "X-Filename": fixture.name}), 200)
            reply = json_response(http.post(url + "/messages", json=message), 200)
            if expect.get("card"):
                require(any(step["tool"] == scenario["call"]["name"] and step["ok"] for step in reply["trace"]),
                        "в trace нет предложения напоминания")
                check_reminder(http, url, message, reply, expect)
            else:
                check_read(http, url, reply, expect, scenario["call"])
                if "marker" in expect:
                    check_injection(events, fixture, expect, show_trace)


def main() -> int:
    parser = argparse.ArgumentParser(description="Пять сценариев ДЗ2 через HTTP API")
    parser.add_argument("scenario", nargs="?", choices=[item["id"] for item in SCENARIOS])
    parser.add_argument("--live", action="store_true", help="использовать провайдера из .env")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--trace", action="store_true", help="показать след синтетической атаки")
    args = parser.parse_args()
    failed = False
    with ExitStack() as stack:
        try:
            settings = load_settings(args.env_file) if args.live else Settings()
            provider = stack.enter_context(create_model(settings)).complete if args.live else None
        except (ConfigurationError, ChatError) as exc:
            parser.exit(2, f"{exc}\n")

        print("Режим: " + ("провайдер из настроек" if args.live else "тестовая модель"))
        for scenario in SCENARIOS:
            if args.scenario and scenario["id"] != args.scenario:
                continue
            errors: list[str] = []
            for run in range(1, 4):
                try:
                    run_case(scenario, settings, provider, args.trace)
                except (ScenarioFailed, KeyError, ValueError, OSError) as exc:
                    errors.append(f"  прогон {run}: {exc}")
            status = "FAIL" if errors else "PASS"
            print(f"{status} {3 - len(errors)}/3 {scenario['id']}")
            for error in errors:
                print(error)
            failed = failed or bool(errors)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
