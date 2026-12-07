"""CORS 白名单：生产默认无跨域来源，Codespaces/本地来源按环境启用。"""
from __future__ import annotations

from api.cors_policy import ALLOWED_HEADERS, ALLOWED_METHODS, build_cors_config


def test_production_defaults_have_no_origins():
    config = build_cors_config({})

    assert config["allow_origins"] == []
    assert config["allow_origin_regex"] is None
    assert config["allow_credentials"] is False


def test_local_origins_enabled_by_explicit_flag():
    config = build_cors_config({"GOVBUDGET_CORS_ALLOW_LOCALHOST": "1"})

    assert config["allow_origins"] == [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ]


def test_local_origins_enabled_in_testing_by_default():
    config = build_cors_config({"TESTING": "true"})

    assert "http://localhost:3000" in config["allow_origins"]


def test_codespaces_origin_requires_both_platform_values():
    assert build_cors_config({"CODESPACE_NAME": "demo"})["allow_origins"] == []

    config = build_cors_config(
        {
            "CODESPACE_NAME": "demo",
            "GITHUB_CODESPACES_PORT_FORWARDING_DOMAIN": "app.github.dev",
            "GOVBUDGET_BACKEND_PORT": "18743",
        }
    )

    assert "https://demo-3000.app.github.dev" in config["allow_origins"]
    assert "https://demo-18743.app.github.dev" in config["allow_origins"]
    assert config["allow_origin_regex"] is None


def test_extra_origins_are_appended_without_duplicates():
    config = build_cors_config(
        {
            "GOVBUDGET_CORS_ALLOW_LOCALHOST": "1",
            "ALLOW_ORIGINS": "https://budget.example.gov.cn, http://localhost:3000",
        }
    )

    assert config["allow_origins"] == [
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "https://budget.example.gov.cn",
    ]


def test_methods_and_headers_are_explicit():
    config = build_cors_config({})

    assert config["allow_methods"] == list(ALLOWED_METHODS)
    assert config["allow_headers"] == list(ALLOWED_HEADERS)
    assert "X-Metrics-Token" not in config["allow_headers"]
    assert "X-Login-Probe" not in config["allow_headers"]
