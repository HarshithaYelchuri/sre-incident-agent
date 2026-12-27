import asyncio
import logging
import os

from dotenv import load_dotenv
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from listeners import register_listeners

load_dotenv(dotenv_path=".env", override=False)

logging.basicConfig(level=logging.INFO)
logging.getLogger().setLevel(logging.INFO)
for logger_name in ("asyncio", "slack_bolt", "slack_sdk"):
    logging.getLogger(logger_name).setLevel(logging.INFO)

app = AsyncApp()

register_listeners(app)


async def main():
    handler = AsyncSocketModeHandler(app, os.environ.get("SLACK_APP_TOKEN"))
    await handler.start_async()


if __name__ == "__main__":
    asyncio.run(main())
