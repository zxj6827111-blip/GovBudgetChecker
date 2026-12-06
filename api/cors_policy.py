"""CORS 来源与请求头白名单（WP-02）。

浏览器不直连后端：前端所有调用都走 Next 服务端 BFF，因此生产默认不需要
跨域来源。这里只保留三类显式来源：

- 本地开发来源：由 ``GOVBUDGET_CORS_ALLOW_LOCALHOST`` 控制（默认仅测试环境开）；
- Codespaces 精确来源：仅当平台注入 ``CODESPACE_NAME`` 与
  ``GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN`` 时加入，不再使用通配正则；
- 运维显式配置的 ``ALLOW_ORIGINS``。

请求头只放行业务实际使用的字段。``X-Metrics-Token`` 是服务端抓取令牌，
``X-Login-Probe`` 只发给同源 Next 路由，两者都不需要跨域放行。
"""

from __future__ import annotations

import os
from typing import Mapping

DEFAULT_LOCALHOST_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)

ALLOWED_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")

ALLOWED_HEADERS = (
    "Accept",
    "Content-Type",
    "Authorization",
    "X-API-Key",
    "X-Session-Token",
    "X-Request-Id",
)


def _env_text(name: str, env: Mapping[str, str] | None = None) -> str:
    raw = env.get(name) if env is not None else os.getenv(name)
    return str(raw or "")


def _flag(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in {"1", "true", "yes", "on"}


def build_cors_config(env: Mapping[str, str] | None = None) -> dict:
    values = env
    local_raw = _env_text("GOVBUDGET_CORS_ALLOW_LOCALHOST", values)
    allow_localhost = (
        _flag(local_raw) if local_raw else _flag(_env_text("TESTING", values))
    )

    origins: list[str] = []
    if allow_localhost:
        origins.extend(DEFAULT_LOCALHOST_ORIGINS)

    codespace = _env_text("CODESPACE_NAME", values).strip()
    forwarding_domain = _env_text(
        "GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN", values
    ).strip()
    if codespace and forwarding_domain:
        backend_port = _env_text("GOVBUDGET_BACKEND_PORT", values) or "18743"
        origins.extend(
            [
                f"https://{codespace}-3000.{forwarding_domain}",
                f"https://{codespace}-{backend_port}.{forwarding_domain}",
            ]
        )

    extra = _env_text("ALLOW_ORIGINS", values)
    origins.extend(origin.strip() for origin in extra.split(",") if origin.strip())

    return {
        "allow_origins": list(dict.fromkeys(origins)),
        "allow_origin_regex": None,
        "allow_credentials": False,
        "allow_methods": list(ALLOWED_METHODS),
        "allow_headers": list(ALLOWED_HEADERS),
    }
