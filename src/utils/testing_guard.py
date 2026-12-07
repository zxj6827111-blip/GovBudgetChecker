"""测试身份开关的唯一判定入口（WP-02）。

`TESTING` 本身既是“测试环境标记”，历史上又被当成“放行测试管理员”的开关。
生产部署一旦误设 `TESTING=true`，会话鉴权、默认管理员和用户库路径会同时
降级。这里把“测试身份”拆成两个必须同时成立的显式标记：

- `TESTING=true`：运行在测试进程；
- `GOVBUDGET_TEST_IDENTITY=1`：明确允许启用测试身份回退。

缺少任一标记时，测试身份一律不生效；启动期还会 fail-fast，避免生产误配。
"""

from __future__ import annotations

import os

TESTING_ENV = "TESTING"
TEST_IDENTITY_ENV = "GOVBUDGET_TEST_IDENTITY"


def _env_flag(name: str) -> bool:
    raw = os.getenv(name, "")
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def testing_mode() -> bool:
    return _env_flag(TESTING_ENV)


def test_identity_enabled() -> bool:
    """只有测试标记 + 测试身份标记同时存在才放行测试捷径。"""
    return testing_mode() and _env_flag(TEST_IDENTITY_ENV)


def assert_safe_test_configuration() -> None:
    """启动期防误配：TESTING 不能单独启用测试捷径。

    只拦截“有 TESTING 但没有显式测试身份”这一种生产高危组合。反向的
    ``GOVBUDGET_TEST_IDENTITY=1`` 单独存在不会生效（``test_identity_enabled``
    仍要求 TESTING），无需让进程启动失败。
    """
    if testing_mode() and not _env_flag(TEST_IDENTITY_ENV):
        raise RuntimeError(
            "TESTING=true requires GOVBUDGET_TEST_IDENTITY=1. "
            "Refusing to start with the test-admin fallback implicitly enabled."
        )
