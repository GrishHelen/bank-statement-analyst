"""Ввод сообщений, загрузка выписки и вывод ответов в терминале."""

import argparse
import json
from pathlib import Path
from typing import Callable

try:
    import readline
except ImportError:
    pass

from src.chat import AskModel, ChatError, ChatSession, Message
from src.config import ConfigurationError, Settings, load_settings
from src.importers.csv_statement import StatementError, load_statement
from src.prompts import SYSTEM_PROMPT, with_statement_context
from src.tools.base import ToolTrace
from src.tools.statement_tools import StatementStore, make_tools
from src.tracing import Meter, TraceWriter

HELP: str = (
    "/load <путь к CSV> — загрузить выписку; /statement — что загружено; "
    "/help — справка; /reset — очистить историю; /exit — выйти."
)


def clean_input(text: str) -> str:
    return text.encode("utf-8", "surrogateescape").decode("utf-8", "replace").replace("\ufffd", "")


class CliTracer:
    def __init__(self, ask_model: AskModel, settings: Settings, show: Callable[[ToolTrace], None] | None) -> None:
        self.ask_model = ask_model
        self.settings = settings
        self.show = show
        self.writer = TraceWriter(settings.trace_file)
        self.meter: Meter | None = None

    def begin(self) -> Meter:
        self.meter = Meter(self.ask_model, self.settings.max_request_tokens, self.settings.price_per_1k_tokens)
        return self.meter

    def on_step(self, step: ToolTrace) -> None:
        if self.meter is not None:
            self.meter.record_tool(step.name, step.arguments, step.ok, step.summary)
        if self.show:
            self.show(step)

    def finish(self, question: str, answer: str | None, error: str | None) -> dict[str, object]:
        assert self.meter is not None
        totals = self.meter.totals()
        self.writer.write({"channel": "cli", "question": question, "answer": answer, "error": error,
                           "usage": totals, "events": self.meter.events})
        return totals


def usage_line(totals: dict[str, object]) -> str:
    approx = "≈" if totals["estimated"] else ""
    line = (f"  [токены: {approx}{totals['total_tokens']} (запрос {totals['prompt_tokens']}, "
            f"ответ {totals['completion_tokens']}), обращений к модели: {totals['model_calls']}")
    if "cost_rub" in totals:
        line += f", ≈{totals['cost_rub']} ₽"
    return line + "]"


def show_reply(
    session: ChatSession, text: str, write: Callable[[str], None], tracer: CliTracer | None = None,
) -> bool:
    if tracer is not None:
        session.ask_model = tracer.begin()
    try:
        reply = session.ask(text)
    except ChatError as exc:
        if tracer is not None:
            totals = tracer.finish(text, None, str(exc))
            if tracer.show:
                write(usage_line(totals))
        write(f"Ошибка: {exc}")
        return False
    if tracer is not None:
        totals = tracer.finish(text, reply.text, None)
        if tracer.show:
            write(usage_line(totals))
    write(f"\nАгент: {reply.text}\n")
    if reply.truncated:
        write("Ответ достиг лимита длины. Можно попросить продолжить.")
    return True


def trace_printer(write: Callable[[str], None]) -> Callable[[ToolTrace], None]:
    def show(step: ToolTrace) -> None:
        arguments = step.arguments
        if not isinstance(arguments, str):
            arguments = json.dumps(arguments, ensure_ascii=False)
        mark = "✓" if step.ok else "✗"
        write(f"  [{mark} {step.name}] {arguments} → {step.summary}")
    return show


def load_into(session: ChatSession, store: StatementStore, path: str, write: Callable[[str], None]) -> bool:
    try:
        statement = load_statement(Path(path.strip().strip("\"'")))
    except StatementError as exc:
        write(f"Ошибка: {exc}")
        return False
    store.statement = statement
    session.system = Message("system", with_statement_context(SYSTEM_PROMPT, statement.describe()))
    session.reset()
    write(f"Загружено: {statement.describe()}. История очищена.")
    return True


def run_chat(
    session: ChatSession,
    read: Callable[[str], str] = input,
    write: Callable[[str], None] = print,
    store: StatementStore | None = None,
    tracer: CliTracer | None = None,
) -> int:
    store = store if store is not None else StatementStore()
    write("Аналитик банковской выписки. " + HELP)
    write(f"В памяти — последние {session.max_history_turns} пар вопрос–ответ, более ранние вопросы — "
          f"в сжатом виде; не больше {session.max_steps} шагов агента на вопрос.")
    while True:
        try:
            text = clean_input(read("Вы: ")).strip()
            if not text:
                continue
            command = text.lower()
            if command == "/exit":
                break
            if command == "/reset":
                session.reset()
                write("История очищена.")
            elif command == "/help":
                write(HELP)
            elif command == "/load" or command.startswith("/load "):
                path = text[len("/load"):].strip()
                if path:
                    load_into(session, store, path, write)
                else:
                    write("Укажите путь: /load data/sample_statement.csv")
            elif command == "/statement":
                write(store.statement.describe() if store.statement else "Выписка не загружена.")
            elif command.startswith("/"):
                write("Неизвестная команда. " + HELP)
            else:
                show_reply(session, text, write, tracer)
        except (EOFError, KeyboardInterrupt):
            break
    write("До свидания!")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Агент для анализа банковской выписки")
    parser.add_argument(
        "--env-file", type=Path, default=Path(".env"),
        help="Файл настроек (по умолчанию .env в текущей папке)",
    )
    parser.add_argument("--statement", help="CSV-выписка, которую загрузить при запуске")
    parser.add_argument("--message", help="Отправить одно сообщение и завершить работу")
    parser.add_argument("--quiet", action="store_true", help="Не печатать шаги агента")
    args = parser.parse_args(argv)
    try:
        settings = load_settings(args.env_file)
        from src.providers import create_model, model_label

        store = StatementStore()
        with create_model(settings) as model:
            tracer = CliTracer(model.complete, settings, None if args.quiet else trace_printer(print))
            session = ChatSession(
                model.complete, with_statement_context(SYSTEM_PROMPT, None),
                max_history_turns=settings.max_history_turns,
                max_input_chars=settings.max_input_chars,
                tools=make_tools(store),
                max_steps=settings.max_agent_steps,
                on_step=tracer.on_step,
            )
            print(f"Модель: {model_label(settings)}")
            if args.statement and not load_into(session, store, args.statement, print):
                return 1
            if args.message is not None:
                return 0 if show_reply(session, args.message, print, tracer) else 1
            return run_chat(session, store=store, tracer=tracer)
    except (ConfigurationError, ChatError) as exc:
        print(f"Ошибка: {exc}")
        return 1
    except KeyboardInterrupt:
        print("\nРабота завершена.")
        return 130
