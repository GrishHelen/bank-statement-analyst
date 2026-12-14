import csv
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import Depends, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from openai import APITimeoutError
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.exceptions import HTTPException

from src.chat import AskModel, ChatError
from src.config import Settings
from src.importers.csv_statement import MAX_FILE_BYTES, StatementError, parse_statement
from src.service.agent import ToolFactory, TraceSink, run_turn
from src.service.store import Attempt, ServiceError, Store, utc_now
from src.tools.statement_tools import make_tools
from src.tracing import TraceWriter


class UserMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9._-]+$")]
    text: Annotated[str, StringConstraints(min_length=1, max_length=16_000)]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: Literal["confirm", "cancel"]


def error_response(
    status: int, code: str, message: str, request_id: str | None = None,
) -> JSONResponse:
    result: dict[str, Any] = {"error": {"code": code, "message": message}}
    if request_id is not None:
        result["request_id"] = request_id
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(result, status_code=status, headers=headers)


def timeout_failure(error: BaseException) -> bool:
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (TimeoutError, httpx.TimeoutException, APITimeoutError)):
            return True
        cause = cause.__cause__
    return False


async def csv_body(request: Request) -> str:
    content = bytearray()
    async for chunk in request.stream():
        if len(content) + len(chunk) > MAX_FILE_BYTES:
            raise ServiceError(413, "STATEMENT_TOO_LARGE", "CSV больше 5 МБ.")
        content.extend(chunk)
    try:
        return content.decode("utf-8-sig")
    except UnicodeError as exc:
        raise ServiceError(422, "INVALID_STATEMENT", "Выписка должна быть в кодировке UTF-8.") from exc


def create_app(
    db_path: Path,
    tokens: Mapping[str, str],
    ask_model: AskModel,
    *,
    settings: Settings | None = None,
    clock: Callable[[], datetime] = utc_now,
    tool_factory: ToolFactory = make_tools,
    inspect: TraceSink | None = None,
) -> FastAPI:
    settings = settings or Settings()
    token_owners = {sha256(token.encode()).digest(): owner for owner, token in tokens.items()}
    if not tokens or len(token_owners) != len(tokens) or any(
        not owner.strip() or not token or any(char.isspace() for char in token)
        for owner, token in tokens.items()
    ):
        raise ValueError("Укажите отдельный непустой токен для каждого клиента.")

    lease = timedelta(seconds=max(60, settings.timeout * settings.max_agent_steps * 3 + 15))
    store = Store(db_path, clock, lease)
    traces = TraceWriter(settings.trace_file)
    app = FastAPI(title="Аналитик банковских выписок")
    bearer = HTTPBearer(auto_error=False)

    def authenticate(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)) -> str:
        owner = None
        if credentials:
            owner = token_owners.get(sha256(credentials.credentials.encode()).digest())
        if owner is None:
            raise ServiceError(401, "INVALID_TOKEN", "Укажите действующий Bearer-токен.")
        return owner

    @app.exception_handler(ServiceError)
    async def service_error(request: Request, exc: ServiceError) -> JSONResponse:
        return error_response(exc.status, exc.code, str(exc))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        return error_response(422, "INVALID_REQUEST", "Проверьте поля и формат запроса.")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        if exc.status_code == 404:
            return error_response(404, "NOT_FOUND", "Маршрут не найден.")
        return error_response(exc.status_code, "HTTP_ERROR", "Запрос не выполнен.")

    @app.post("/sessions", status_code=201)
    def create_session(owner: str = Depends(authenticate)) -> dict[str, str]:
        return {"session_id": store.create_session(owner)}

    @app.get("/sessions/{session_id}")
    def session_state(session_id: str, owner: str = Depends(authenticate)) -> dict[str, Any]:
        return store.state(session_id, owner)

    def save_statement(session_id: str, owner: str, text: str, source: str) -> dict[str, Any]:
        try:
            statement = parse_statement(text, source=source)
        except (StatementError, csv.Error) as exc:
            raise ServiceError(422, "INVALID_STATEMENT", str(exc)) from exc
        return store.replace_statement(session_id, owner, statement)

    @app.put(
        "/sessions/{session_id}/statement",
        openapi_extra={"requestBody": {"required": True, "content": {"text/csv": {"schema": {"type": "string"}}}}},
    )
    async def put_statement(
        session_id: str, request: Request, owner: str = Depends(authenticate),
    ) -> dict[str, Any]:
        await run_in_threadpool(store.check_owner, session_id, owner)
        text = await csv_body(request)
        source = request.headers.get("X-Filename", "statement.csv")
        source = source.replace("\\", "/").rsplit("/", 1)[-1][:120] or "statement.csv"
        return await run_in_threadpool(save_statement, session_id, owner, text, source)

    @app.post("/sessions/{session_id}/messages", response_model=None)
    def post_message(
        session_id: str, payload: UserMessage, owner: str = Depends(authenticate),
    ) -> dict[str, Any] | JSONResponse:
        text = payload.text.strip()
        request_id = payload.request_id
        if not text or len(text) > settings.max_input_chars:
            return error_response(422, "INVALID_MESSAGE",
                                  f"Введите сообщение длиной от 1 до {settings.max_input_chars} символов.", request_id)
        try:
            claim = store.claim(session_id, owner, request_id, payload.text, settings.max_history_turns * 2)
        except ServiceError as exc:
            return error_response(exc.status, exc.code, str(exc), request_id)
        if not isinstance(claim, Attempt):
            return claim
        try:
            turn = run_turn(claim, text, ask_model, settings, clock, tool_factory, inspect)
            usage = turn.meter.totals()
            response: dict[str, Any] = {"request_id": request_id, "trace": turn.trace, "usage": usage}
            if turn.proposal is None:
                response.update(type="answer", text=turn.reply.text, truncated=turn.reply.truncated)
                if turn.labels:
                    response["untrusted_labels"] = turn.labels
                if turn.stopped:
                    response["stopped"] = turn.stopped
            else:
                response["type"] = "confirmation_required"
            traces.write({"channel": "api", "client": owner, "session_id": session_id, "request_id": request_id,
                          "question": text, "type": response["type"], "stopped": turn.stopped,
                          "usage": usage, "events": turn.meter.events})
            return store.finish(claim, text, turn.reply.text, response, turn.proposal)
        except ServiceError as exc:
            store.fail(claim, exc.code)
            return error_response(exc.status, exc.code, str(exc), request_id)
        except (ChatError, TimeoutError, httpx.TimeoutException, APITimeoutError) as exc:
            if timeout_failure(exc):
                status, code, message = 504, "MODEL_TIMEOUT", "Модель не ответила вовремя. Повторите запрос."
            else:
                status, code, message = 502, "MODEL_INVALID_RESPONSE", "Не удалось получить ответ модели. Повторите запрос."
            store.fail(claim, code)
            return error_response(status, code, message, request_id)
        except Exception:
            store.fail(claim, "INTERNAL_ERROR")
            return error_response(500, "INTERNAL_ERROR", "Не удалось обработать сообщение.", request_id)

    @app.post("/sessions/{session_id}/actions/{action_id}/decision")
    def decide(
        session_id: str, action_id: str, payload: Decision, owner: str = Depends(authenticate),
    ) -> dict[str, str]:
        return store.decide(session_id, owner, action_id, payload.decision)

    @app.get("/sessions/{session_id}/reminders")
    def list_reminders(session_id: str, owner: str = Depends(authenticate)) -> list[dict[str, str]]:
        return store.reminders(session_id, owner)

    return app
