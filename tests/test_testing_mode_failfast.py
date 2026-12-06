"""WP-02：测试身份必须显式成对配置，生产路径不能静默启用测试管理员。"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from api import runtime
from api.main import app
from src.utils.testing_guard import (
    assert_safe_test_configuration,
    test_identity_enabled as identity_enabled,
)

ROOT = Path(__file__).resolve().parents[1]


def test_test_identity_requires_both_flags(monkeypatch):
    monkeypatch.setenv("TESTING", "true")
    monkeypatch.delenv("GOVBUDGET_TEST_IDENTITY", raising=False)
    assert not identity_enabled()
    with pytest.raises(RuntimeError):
        assert_safe_test_configuration()

    monkeypatch.setenv("TESTING", "false")
    monkeypatch.setenv("GOVBUDGET_TEST_IDENTITY", "1")
    assert not identity_enabled()
    assert_safe_test_configuration()

    monkeypatch.setenv("TESTING", "true")
    assert identity_enabled()
    assert_safe_test_configuration()


def _subprocess_env(**overrides: str | None) -> dict[str, str]:
    env = dict(os.environ)
    for key in (
        "TESTING",
        "GOVBUDGET_TEST_IDENTITY",
        "DATABASE_URL",
        "JOB_QUEUE_ENABLED",
        "JOB_QUEUE_ROLE",
        "GOVBUDGET_AUTH_ENABLED",
        "GOVBUDGET_API_KEY",
        "USER_SESSION_SECRET",
        "DEFAULT_ADMIN_PASSWORD",
        "REQUIRE_FIRST_LOGIN_PASSWORD_CHANGE",
    ):
        env.pop(key, None)
    for key, value in overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def test_testing_without_identity_fails_fast():
    env = _subprocess_env(TESTING="true", GOVBUDGET_AUTH_ENABLED="false")
    proc = subprocess.run(
        [sys.executable, "-c", "import src.security"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode != 0
    assert "GOVBUDGET_TEST_IDENTITY" in proc.stderr


def test_identity_without_testing_has_no_effect():
    env = _subprocess_env(GOVBUDGET_TEST_IDENTITY="1", GOVBUDGET_AUTH_ENABLED="false")
    proc = subprocess.run(
        [sys.executable, "-c", "import src.security; print('P0_SECURITY_IMPORT_OK')"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "P0_SECURITY_IMPORT_OK" in proc.stdout


PRODUCTION_CONTEXT_SCRIPT = r"""
import os

from fastapi.testclient import TestClient

from api.main import app
from src.services.user_store import UserStore

api_key = os.environ["GOVBUDGET_API_KEY"]
base_headers = {"X-API-Key": api_key}
store = UserStore()
store.add_user("normal_user", "NormalPass123!", is_admin=False)

with TestClient(app) as client:
    assert client.get("/api/jobs", headers=base_headers).status_code == 401
    assert client.get(
        "/api/jobs", headers={**base_headers, "X-Session-Token": "invalid"}
    ).status_code == 401

    login = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": os.environ["DEFAULT_ADMIN_PASSWORD"]},
        headers=base_headers,
    )
    assert login.status_code == 200, login.text
    admin_token = login.json()["token"]
    admin_headers = {**base_headers, "X-Session-Token": admin_token}

    first = client.get("/api/jobs", headers=admin_headers)
    assert first.status_code == 403, first.text
    assert first.headers.get("X-Password-Change-Required") == "1"

    changed = client.post(
        "/api/auth/change-password",
        json={
            "old_password": os.environ["DEFAULT_ADMIN_PASSWORD"],
            "new_password": "P0-Admin-Pass-2026-New!",
        },
        headers=admin_headers,
    )
    assert changed.status_code == 200, changed.text

    relogin = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "P0-Admin-Pass-2026-New!"},
        headers=base_headers,
    )
    assert relogin.status_code == 200, relogin.text
    admin_headers = {**base_headers, "X-Session-Token": relogin.json()["token"]}
    assert client.get("/api/jobs", headers=admin_headers).status_code == 200

    normal_login = client.post(
        "/api/auth/login",
        json={"username": "normal_user", "password": "NormalPass123!"},
        headers=base_headers,
    )
    assert normal_login.status_code == 200, normal_login.text
    normal_headers = {
        **base_headers,
        "X-Session-Token": normal_login.json()["token"],
    }
    assert client.get("/api/jobs", headers=normal_headers).status_code == 200
    assert client.get("/api/users", headers=normal_headers).status_code == 403
    assert client.get("/api/users", headers=admin_headers).status_code == 200

print("P0_PRODUCTION_CONTEXT_OK")
"""


def test_production_context_three_identities(tmp_path):
    user_dir = tmp_path / "user_data"
    upload_dir = tmp_path / "uploads"
    user_dir.mkdir()
    upload_dir.mkdir()
    env = _subprocess_env(
        GOVBUDGET_AUTH_ENABLED="true",
        GOVBUDGET_API_KEY="p0-test-api-key",
        USER_SESSION_SECRET="p0-test-session-secret",
        DEFAULT_ADMIN_PASSWORD="P0-Admin-Pass-2026!",
        REQUIRE_FIRST_LOGIN_PASSWORD_CHANGE="true",
        GOVBUDGET_RATE_LIMIT="10000",
        USER_DATA_DIR=str(user_dir),
        USER_FILE=str(user_dir / "users.json"),
        UPLOAD_DIR=str(upload_dir),
        JOB_QUEUE_ENABLED="false",
        JOB_QUEUE_ROLE="api",
        AI_ASSIST_ENABLED="false",
        OCR_ENABLED="false",
        READY_REQUIRE_DATABASE="false",
    )
    proc = subprocess.run(
        [sys.executable, "-c", PRODUCTION_CONTEXT_SCRIPT],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    assert "P0_PRODUCTION_CONTEXT_OK" in proc.stdout


def test_test_identity_fallback_still_works_in_tests(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    monkeypatch.setattr(runtime, "UPLOAD_ROOT", tmp_path)

    with TestClient(app) as client:
        response = client.get("/api/jobs")

    assert response.status_code == 200
