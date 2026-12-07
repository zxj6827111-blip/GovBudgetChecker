"""WP-03：宿主机与 Compose 的连接总预算。"""
from __future__ import annotations

import pytest

from api.queue_runtime import compute_connection_budget, validate_connection_budget


def test_compose_budget_within_postgres_limit():
    budget = compute_connection_budget(
        role="api",
        api_processes=4,
        worker_processes=1,
        pool_max_size=16,
        queue_workers=5,
        pg_max_connections=100,
        reserved_connections=10,
    )

    assert budget["api_pool_total"] == 64
    assert budget["worker_pool_total"] == 16
    assert budget["total_connections"] == 90
    assert budget["headroom"] == 10
    assert budget["within_limit"] is True
    assert budget["queue_comfortable"] is True


def test_legacy_compose_budget_exceeds_limit():
    budget = compute_connection_budget(
        role="api",
        api_processes=4,
        worker_processes=1,
        pool_max_size=20,
        queue_workers=6,
        pg_max_connections=100,
        reserved_connections=10,
    )

    assert budget["total_connections"] == 110
    assert budget["within_limit"] is False


def test_host_embedded_queue_budget():
    budget = compute_connection_budget(
        role="all",
        api_processes=1,
        worker_processes=0,
        pool_max_size=20,
        queue_workers=5,
        pg_max_connections=100,
        reserved_connections=10,
    )

    assert budget["total_connections"] == 30
    assert budget["within_limit"] is True


def test_worker_role_counts_explicit_api_processes():
    budget = compute_connection_budget(
        role="worker",
        api_processes=4,
        worker_processes=1,
        pool_max_size=16,
        queue_workers=5,
        pg_max_connections=100,
        reserved_connections=10,
    )

    assert budget["api_pool_total"] == 64
    assert budget["total_connections"] == 90
    assert budget["within_limit"] is True


def test_validate_worker_budget_reads_explicit_api_processes(monkeypatch):
    monkeypatch.setenv("GOVBUDGET_API_PROCESSES", "4")
    monkeypatch.setenv("GOVBUDGET_WORKER_PROCESSES", "1")
    monkeypatch.setenv("GOVBUDGET_POOL_MAX_SIZE", "16")
    monkeypatch.setenv("GOVBUDGET_PG_MAX_CONNECTIONS", "100")
    monkeypatch.setenv("GOVBUDGET_PG_RESERVED_CONNECTIONS", "10")

    budget = validate_connection_budget("worker")

    assert budget["api_pool_total"] == 64
    assert budget["total_connections"] == 90


def test_validate_connection_budget_raises_when_over_limit(monkeypatch):
    monkeypatch.setenv("JOB_QUEUE_ROLE", "api")
    monkeypatch.setenv("GOVBUDGET_API_PROCESSES", "4")
    monkeypatch.setenv("GOVBUDGET_WORKER_PROCESSES", "1")
    monkeypatch.setenv("GOVBUDGET_POOL_MAX_SIZE", "20")
    monkeypatch.setenv("GOVBUDGET_PG_MAX_CONNECTIONS", "100")
    monkeypatch.setenv("GOVBUDGET_PG_RESERVED_CONNECTIONS", "10")

    with pytest.raises(RuntimeError, match="connection budget exceeded"):
        validate_connection_budget("api")


def test_validate_connection_budget_worker_defaults(monkeypatch):
    monkeypatch.delenv("GOVBUDGET_API_PROCESSES", raising=False)
    monkeypatch.delenv("GOVBUDGET_WORKER_PROCESSES", raising=False)
    monkeypatch.setenv("GOVBUDGET_POOL_MAX_SIZE", "20")
    monkeypatch.setenv("GOVBUDGET_PG_MAX_CONNECTIONS", "100")
    monkeypatch.setenv("GOVBUDGET_PG_RESERVED_CONNECTIONS", "10")

    budget = validate_connection_budget("worker")

    assert budget["api_pool_total"] == 0
    assert budget["worker_processes"] == 1
    assert budget["worker_pool_total"] == 20
    assert budget["total_connections"] == 30


def test_invalid_process_env_falls_back(monkeypatch):
    monkeypatch.setenv("GOVBUDGET_API_PROCESSES", "not-a-number")
    monkeypatch.setenv("GOVBUDGET_WORKER_PROCESSES", "-3")
    monkeypatch.setenv("GOVBUDGET_POOL_MAX_SIZE", "not-a-number")
    monkeypatch.setenv("GOVBUDGET_PG_MAX_CONNECTIONS", "100")
    monkeypatch.setenv("GOVBUDGET_PG_RESERVED_CONNECTIONS", "10")

    budget = validate_connection_budget("api")

    assert budget["api_processes"] == 1
    assert budget["worker_processes"] == 0
    assert budget["pool_max_size"] == 20
