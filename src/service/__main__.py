import argparse
import json
import os
from pathlib import Path

import uvicorn
from dotenv import dotenv_values

from src.chat import ChatError
from src.config import ConfigurationError, load_settings
from src.providers import create_model
from src.service.api import create_app


def load_tokens(env_file: Path) -> dict[str, str]:
    env = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
    raw = os.environ.get("APP_API_TOKENS", env.get("APP_API_TOKENS")) or ""
    try:
        tokens = json.loads(raw)
    except ValueError as exc:
        raise ConfigurationError("Укажите APP_API_TOKENS как JSON с именами клиентов и токенами.") from exc
    if not isinstance(tokens, dict) or not all(isinstance(value, str) for value in tokens.values()):
        raise ConfigurationError("В APP_API_TOKENS имена клиентов и токены должны быть строками.")
    return tokens


def main() -> int:
    parser = argparse.ArgumentParser(description="HTTP API аналитика банковских выписок")
    parser.add_argument("--env-file", type=Path, default=Path(".env"))
    parser.add_argument("--db", type=Path, default=Path("data/local/service.sqlite3"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    try:
        settings = load_settings(args.env_file)
        tokens = load_tokens(args.env_file)
        with create_model(settings) as model:
            app = create_app(args.db, tokens, model.complete, settings=settings)
            uvicorn.run(app, host=args.host, port=args.port)
    except (ConfigurationError, ChatError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
