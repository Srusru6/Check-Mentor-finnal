"""生产入口：``uvicorn server:app`` 或 ``python server.py``。

本地启动::

    python server.py

Docker / 反向代理部署请参考 README 的 “Deploy to a Server” 一节。

``FORWARDED_ALLOW_IPS`` 控制信任哪些代理的 ``X-Forwarded-*`` 头。默认仅信任
回环地址；反向代理在其它容器/主机时，必须显式配置其 IP/CIDR（不要使用 ``*``，
否则客户端可以伪造来源 IP 与 HTTPS 状态）。
"""
from __future__ import annotations

import os

from core.webapp import create_app

app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "server:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        log_level=os.getenv("LOG_LEVEL", "info"),
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )
