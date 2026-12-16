"""Start the bot:  python main.py"""
import logging

from bot.app import build_application
from bot.config import load_config


def main() -> None:
    logging.basicConfig(
        format="%(asctime)s %(name)s %(levelname)s %(message)s", level=logging.INFO
    )
    app = build_application(load_config())
    app.run_polling()


if __name__ == "__main__":
    main()
