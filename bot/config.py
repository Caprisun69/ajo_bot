from __future__ import annotations

import os
from dataclasses import dataclass

try:  # python-dotenv is optional; real environment variables work too
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


@dataclass(frozen=True)
class Config:
    token: str
    db_path: str


def load_config() -> Config:
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or token.startswith("put-your"):
        raise RuntimeError(
            "BOT_TOKEN is not set. Copy .env.example to .env and paste the token "
            "you got from @BotFather."
        )
    return Config(token=token, db_path=os.getenv("DB_PATH", "data/ajo.db"))
