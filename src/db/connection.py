"""PostgreSQL connection management with schema support."""

import asyncio
import math
import os
import asyncpg
from typing import Optional
import logging
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_POOL_MAX_SIZE = 20


class DatabasePoolExhaustedError(TimeoutError):
    """连接池在约定时限内拿不到连接（WP-03）。

    继承 TimeoutError 以兼容既有捕获；前台据此返回 503 + Retry-After，
    后台据此把任务放回可重试状态，而不是直接落永久错误。
    """


def resolve_pool_max_size() -> int:
    """每进程连接池上限；环境变量坏值回退默认。"""
    try:
        pool_max_size = int(os.getenv("GOVBUDGET_POOL_MAX_SIZE") or DEFAULT_POOL_MAX_SIZE)
    except (TypeError, ValueError):
        pool_max_size = DEFAULT_POOL_MAX_SIZE
    return max(4, pool_max_size)


class DatabaseConnection:
    """Manages PostgreSQL connection pool with schema configuration."""
    
    _pool: Optional[asyncpg.Pool] = None
    _init_lock: Optional[asyncio.Lock] = None
    _schema: str = "public"
    
    @classmethod
    async def initialize(cls, database_url: Optional[str] = None) -> asyncpg.Pool:
        """Initialize the connection pool and configure schema.
        
        Args:
            database_url: Database connection URL. If not provided, reads from DATABASE_URL env var.
            
        Returns:
            The initialized connection pool.
            
        Raises:
            ValueError: If DATABASE_URL is not set.
        """
        if cls._pool is not None:
            return cls._pool
        # 并发请求首次取连接时会同时走到这里：没有锁会创建多个池，
        # 后创建的池覆盖 _pool，旧池连接释放时触发
        # "is not a member of this pool" 并变成 500（WP-03 压测实测）。
        if cls._init_lock is None:
            cls._init_lock = asyncio.Lock()
        async with cls._init_lock:
            if cls._pool is not None:
                return cls._pool
            return await cls._initialize_locked(database_url)

    @classmethod
    async def _initialize_locked(cls, database_url: Optional[str]) -> asyncpg.Pool:
        url = database_url or os.getenv("DATABASE_URL")
        if not url:
            raise ValueError("DATABASE_URL environment variable is required")

        cls._validate_database_url(url)

        cls._schema = os.getenv("PG_SCHEMA", "public")

        # 池上限必须显著高于队列 worker 数：worker 之外，HTTP 轮询与队列发现
        # 也在抢连接。写死 10 时 32 个 worker 批量重跑会集体 30 秒超时
        # （2026-11-18 事故）。默认 20，可被 GOVBUDGET_POOL_MAX_SIZE 覆盖；
        # 进程数与总预算由 api/queue_runtime.py 统一校验。
        pool_max_size = resolve_pool_max_size()

        logger.info(f"Connecting to PostgreSQL with schema: {cls._schema}")

        cls._pool = await asyncpg.create_pool(
            url,
            min_size=2,
            max_size=pool_max_size,
            command_timeout=180
        )
        
        # Initialize schema on first connection
        async with cls._pool.acquire() as conn:
            await cls._setup_schema(conn)
        
        logger.info("Database connection pool initialized successfully")
        return cls._pool

    @classmethod
    def _validate_database_url(cls, database_url: str) -> None:
        parsed = urlparse(database_url)
        password = parsed.password or ""
        if password == "your_password":
            raise ValueError(
                "DATABASE_URL still uses placeholder password 'your_password'. "
                "Please update .env with the real PostgreSQL password."
            )
    
    @classmethod
    async def _setup_schema(cls, conn: asyncpg.Connection):
        """Create schema if not exists and set search_path."""
        await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{cls._schema}"')
        await conn.execute(f'SET search_path TO "{cls._schema}", public')
        logger.info(f"Schema '{cls._schema}' ready, search_path configured")
    
    @classmethod
    async def get_pool(cls) -> asyncpg.Pool:
        """Get the connection pool, initializing if needed.
        
        Returns:
            The connection pool.
        """
        if cls._pool is None:
            await cls.initialize()
        return cls._pool
    
    @classmethod
    async def acquire(cls) -> asyncpg.Connection:
        """Acquire a connection from the pool with schema set.

        池耗尽时必须可见地失败（D5）：池上限（GOVBUDGET_POOL_MAX_SIZE，
        默认 20）必须显著高于任务 worker 数，否则 worker 会饿死 HTTP 与队列。
        超时由 GOVBUDGET_POOL_ACQUIRE_TIMEOUT 控制（秒，默认 30）。
        """
        pool = await cls.get_pool()
        timeout = float(os.getenv("GOVBUDGET_POOL_ACQUIRE_TIMEOUT") or 30)
        try:
            conn = await asyncio.wait_for(pool.acquire(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            size = getattr(pool, "_size", None)
            idle = None
            try:
                idle = pool.get_idle_size()
            except Exception:  # noqa: BLE001 - 取证尽力而为，不掩盖原错误
                pass
            raise DatabasePoolExhaustedError(
                f"database connection pool acquire timed out after {timeout:.0f}s "
                f"(pool_size={size}, idle={idle}); workers may exceed pool capacity"
            ) from exc
        await conn.execute(f'SET search_path TO "{cls._schema}", public')
        return conn
    
    @classmethod
    async def release(cls, conn: asyncpg.Connection):
        """Release a connection back to the pool.
        
        Args:
            conn: The connection to release.
        """
        pool = await cls.get_pool()
        try:
            await pool.release(conn)
        except asyncpg.InterfaceError:
            # 旧池已被替换/关闭时释放在途连接：不能让一次成功请求因此变成 500。
            logger.warning("Released a connection that is not a member of the active pool")
    
    @classmethod
    async def close(cls):
        """Close the connection pool."""
        pool = cls._pool
        cls._pool = None
        cls._init_lock = None
        if pool is None:
            return

        def terminate_pool(reason: str) -> None:
            try:
                pool.terminate()
            except (RuntimeError, AttributeError, OSError):
                logger.exception("Database connection pool terminate failed during %s", reason)
            else:
                logger.info("Database connection pool terminated during %s", reason)

        loop = getattr(pool, "_loop", None)
        if loop is not None and loop.is_closed():
            terminate_pool("event loop shutdown")
            return

        try:
            close_timeout_seconds = float(os.getenv("GOVBUDGET_POOL_CLOSE_TIMEOUT") or 5.0)
            if not math.isfinite(close_timeout_seconds) or close_timeout_seconds < 0:
                raise ValueError("pool close timeout must be finite and non-negative")
        except ValueError:
            # 停机时池引用已清除。配置错误也要继续释放连接，且不把配置原值写入日志。
            logger.warning("Invalid GOVBUDGET_POOL_CLOSE_TIMEOUT; using 5 seconds")
            close_timeout_seconds = 5.0
        try:
            await asyncio.wait_for(pool.close(), timeout=close_timeout_seconds)
        except asyncio.TimeoutError:
            logger.warning(
                "Database connection pool close timed out after %.1fs; terminating pool",
                close_timeout_seconds,
            )
            terminate_pool("close timeout")
            return
        except (RuntimeError, AttributeError, OSError):
            logger.exception("Database connection pool close failed; terminating pool")
            terminate_pool("close failure")
            return
        logger.info("Database connection pool closed")
    
    @classmethod
    def get_schema(cls) -> str:
        return cls._schema
    
    @classmethod
    def is_initialized(cls) -> bool:
        return cls._pool is not None
    
    @classmethod
    async def set_connection_schema(cls, conn: asyncpg.Connection) -> None:
        import re
        if not re.match(r'^[a-zA-Z_][a-zA-Z0-9_]*$', cls._schema):
            raise ValueError(f"Invalid schema name: {cls._schema}")
        await conn.execute(f'SET search_path TO "{cls._schema}", public')
