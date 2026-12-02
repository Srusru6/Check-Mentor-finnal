"""生产入口：``uvicorn server:app``。

本地启动::

    uvicorn server:app --host 0.0.0.0 --port 8000

Docker / 反向代理部署请参考 README 的 “Deploy to a Server” 一节。
"""
from __future__ import annotations

import os

from core.webapp import create_app

app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "server:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
        log_level=os.getenv("LOG_LEVEL", "info"),
    )
