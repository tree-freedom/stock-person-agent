from __future__ import annotations

import uvicorn

from stock_agent.config import get_settings


def run() -> None:
    settings = get_settings()
    uvicorn.run(
        "stock_agent.web:app",
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
    )
