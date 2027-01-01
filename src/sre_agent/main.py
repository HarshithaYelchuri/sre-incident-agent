import os

import uvicorn
from dotenv import load_dotenv

from .app import create_app
from .config import Settings

load_dotenv(".env")
app = create_app(Settings.from_env())


if __name__ == "__main__":
    uvicorn.run(
        app,
        host=os.environ.get("SRE_AGENT_HOST", "127.0.0.1"),
        port=int(os.environ.get("SRE_AGENT_PORT", "8000")),
        reload=False,
    )

