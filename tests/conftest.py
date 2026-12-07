"""
pytest配置文件，提供共享的测试fixtures和配置
"""
import pytest
import asyncio
import tempfile
import os
from unittest.mock import Mock, AsyncMock
from typing import Dict, Any, List

os.environ["TESTING"] = "true"
# WP-02：测试身份回退必须显式开启；生产误设 TESTING 不会再静默放行测试管理员。
os.environ["GOVBUDGET_TEST_IDENTITY"] = "1"
os.environ["GOVBUDGET_AUTH_ENABLED"] = "false"


# ---------------------------------------------------------------------------
# 数据库隔离
#
# 背景（实测缺陷）：`api/main.py` 在导入时会调用 `load_dotenv()`，把 `.env` 里的
# `DATABASE_URL` 注入 `os.environ`；开发者 shell 里手动导出 `DATABASE_URL` 时同样如此。
# 结果是 `pytest` 会对开发/生产库执行 `run_migrations()` 并写入测试数据
# （已在真实库 `org_dept_annual_report` 查到 `file_name='split_mode.pdf'` 的残留行）。
#
# 因此这里做两件事：
#   1. `isolate_database_url` 为 autouse，无条件摘掉 `DATABASE_URL`，测试默认永不连真库；
#   2. 确需连库的测试必须显式请求 `real_database_url` fixture，并且只认专用变量
#      `GOVBUDGET_TEST_DATABASE_URL`——绝不复用开发者的 `DATABASE_URL`，
#      避免"人工记得先清环境变量"这种靠自觉的保护。
# ---------------------------------------------------------------------------

#: 专用的、必须显式配置的测试库连接串环境变量名
TEST_DATABASE_URL_ENV = "GOVBUDGET_TEST_DATABASE_URL"


def resolve_opt_in_database_url() -> str:
    """返回显式 opt-in 的测试库连接串；未配置时返回空串。

    只读 `GOVBUDGET_TEST_DATABASE_URL`，不回退到 `DATABASE_URL`，
    这样开发库连接串不会因为"恰好设置了 DATABASE_URL"而被测试用上。
    """
    return str(os.environ.get(TEST_DATABASE_URL_ENV) or "").strip()


@pytest.fixture(autouse=True)
def isolate_database_url(monkeypatch):
    """无条件移除 DATABASE_URL，保证测试进程默认不接触任何真实数据库。"""
    monkeypatch.delenv("DATABASE_URL", raising=False)
    yield


# ---------------------------------------------------------------------------
# AI / provider / 密钥环境隔离
#
# 背景（HANDOFF §4.1）：`api.main` 导入时 `load_dotenv()` 会把项目 `.env` 的
# AI_*/GOVBUDGET_* 变量注入进程，个别测试只能靠自觉 delenv（如
# test_ai_client_config.py 摘 AI_FALLBACK_CHAIN）。这里统一做 autouse 摘除，
# 让"测试环境禁止加载项目 .env 的 AI/密钥变量"成为默认行为。
#
# 需要真实 AI 的测试只能通过专用 `GOVBUDGET_TEST_AI_*` 前缀显式 opt-in
# （real_ai_env fixture），绝不复用开发者 shell / .env 里的 AI_* 变量。
# ---------------------------------------------------------------------------

#: 统一摘除的环境变量前缀
_SCRUBBED_ENV_PREFIXES = ("AI_", "OPENAI_", "GEMINI_", "ZHIPU_", "DEEPSEEK_")
#: 统一摘除的完整变量名
_SCRUBBED_ENV_KEYS = (
    "AI_FALLBACK_CHAIN",
    "AI_ASSIST_ENABLED",
    "AI_EXTRACTOR_URL",
    "AI_EXTRACTOR_DIRECT_FALLBACK",
    "GOVBUDGET_API_KEY",
)


def _is_scrubbed(name: str) -> bool:
    upper = name.upper()
    if upper in _SCRUBBED_ENV_KEYS:
        return True
    return upper.startswith(_SCRUBBED_ENV_PREFIXES)


@pytest.fixture(autouse=True)
def isolate_ai_and_secret_env(monkeypatch, tmp_path):
    """无条件摘除 AI/provider/密钥类环境变量，防止 .env 泄漏影响用例。"""
    affected = [name for name in list(os.environ) if _is_scrubbed(name)]
    for name in affected:
        monkeypatch.delenv(name, raising=False)
    # 管理界面保存的配置优先于环境变量，也必须与开发者真实配置隔离。
    monkeypatch.setenv("AI_MODEL_SETTINGS_PATH", str(tmp_path / "ai-model-settings.json"))
    yield


@pytest.fixture
def real_ai_env(monkeypatch):
    """真实 AI 测试的显式 opt-in fixture。

    读取专用 `GOVBUDGET_TEST_AI_*` 变量，映射为 `AI_` 前缀注入进程供被测
    代码消费；未配置任何 `GOVBUDGET_TEST_AI_*` 时跳过用例。
    """
    pairs = []
    for name, value in list(os.environ.items()):
        if name.startswith("GOVBUDGET_TEST_AI_"):
            target = "AI_" + name[len("GOVBUDGET_TEST_AI_"):]
            pairs.append((target, value))
    if not pairs:
        pytest.skip("real AI test requested but no GOVBUDGET_TEST_AI_* configured")
    for target, value in pairs:
        monkeypatch.setenv(target, value)
    yield pairs


# ---------------------------------------------------------------------------
# 代理 bypass 环境隔离
#
# 背景（实测缺陷）：IDE/agent 宿主进程向 shell 注入的 NO_PROXY 含方括号
# IPv6 条目（如 `[::1]`）；httpx 0.28.1（含 master）的 is_ipv6_hostname
# 不识别方括号，落入通配分支生成畸形挂载键 `all://*[::1]`，任何
# trust_env 的 Client 创建即 `InvalidURL: Invalid port: ':1]'`。
# 这里把条目去方括号（`[::1]` 与 `::1` 语义相同），测试免疫宿主注入。
# ---------------------------------------------------------------------------

#: 代理 bypass 环境变量（大小写两份都可能出现）
_PROXY_BYPASS_ENV_KEYS = ("NO_PROXY", "no_proxy")


def _normalize_proxy_bypass(value: str) -> str:
    """逐条目去空白与方括号；无括号条目原样保留。"""
    return ",".join(entry.strip().strip("[]") for entry in value.split(","))


@pytest.fixture(autouse=True)
def normalize_proxy_bypass_env(monkeypatch):
    """NO_PROXY 方括号 IPv6 条目规范化为裸地址，防 httpx URLPattern 崩溃。"""
    for name in _PROXY_BYPASS_ENV_KEYS:
        value = os.environ.get(name)
        if value:
            monkeypatch.setenv(name, _normalize_proxy_bypass(value))
    yield


@pytest.fixture
def real_database_url(isolate_database_url, monkeypatch):
    """需要真实数据库的测试用的显式 opt-in fixture。

    依赖 `isolate_database_url` 是为了固定 fixture 执行顺序：
    先由隔离 fixture 摘掉环境里的连接串，再由本 fixture 注入专用测试库连接串，
    否则两个 monkeypatch 的先后顺序不确定，注入可能被隔离动作覆盖。
    """
    dsn = resolve_opt_in_database_url()
    if not dsn:
        pytest.skip(
            f"未配置 {TEST_DATABASE_URL_ENV}，跳过需要真实数据库的测试"
        )
    monkeypatch.setenv("DATABASE_URL", dsn)
    return dsn


# ---------------------------------------------------------------------------
# 任务产物目录隔离（Task 15.2 实测缺陷）
#
# 背景：`api/runtime.py:33` 在导入时把 `UPLOAD_ROOT` 解析成
# `Path(os.getenv("UPLOAD_DIR", "uploads")).resolve()`，也就是**仓库根目录下的
# uploads/**。多数测试会自己 monkeypatch 到 tmp_path，但有 5 个走上传接口的测试没有，
# 于是每跑一次全量测试就往真实产物目录里多写 5 个任务目录
# （实测：CI 全新检出跑完 pytest 后 uploads/ 里出现 5 个任务；
#  本地 uploads/ 从 661 涨到 783 个目录，`split_mode.pdf` 反复重现）。
#
# 后果有三层：污染要被回放度量的历史语料、让"仓库洁净"无从保证、
# 还会把 CI 的业务门禁指标带偏。所以这里与数据库一样做**无条件隔离**：
# 测试进程默认永远写不到仓库的 uploads/。
#
# 同时改环境变量与模块属性两处：`runtime.UPLOAD_ROOT` 是模块属性（消费方都按
# `runtime.UPLOAD_ROOT` 取值），而 `src/services/analysis_result_store.py` 里还有
# 直接读 `os.getenv("UPLOAD_DIR")` 的路径，只改一处会漏。
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def isolate_upload_root(tmp_path_factory, monkeypatch):
    """把任务产物根目录指向临时目录；测试自己再 monkeypatch 的话以它为准。"""
    from api import runtime as _runtime

    root = tmp_path_factory.mktemp("upload-root")
    monkeypatch.setenv("UPLOAD_DIR", str(root))
    monkeypatch.setattr(_runtime, "UPLOAD_ROOT", root, raising=False)
    yield root


@pytest.fixture(autouse=True)
def isolate_organization_directory(tmp_path, monkeypatch):
    """测试不能复用历史 /tmp 组织库，避免遗留无上级单位污染后续层级校验。"""
    from src.services import org_storage, org_matcher

    directory = tmp_path / "isolated-orgs"
    monkeypatch.setenv("ORG_DATA_DIR", str(directory))
    monkeypatch.setattr(org_storage, "DATA_DIR", directory)
    monkeypatch.setattr(org_storage, "ORG_FILE", directory / "organizations.json")
    monkeypatch.setattr(org_storage, "LINKS_FILE", directory / "job_org_links.json")
    monkeypatch.setattr(org_storage, "_storage_instance", None)
    monkeypatch.setattr(org_matcher, "_matcher_instance", None)
    yield directory


@pytest.fixture
def approved_test_blank_convention(tmp_path, monkeypatch):
    """历史网格/证据测试显式申请的测试约定，绝不成为生产默认口径。"""
    import json
    from src.services.fiscal_table_rules import NINE_TABLE_RULES

    path = tmp_path / "test-only-empty-conventions.json"
    policies = [dict(id=f"isolated-blank-{region}", source_kind="isolated_test", region=region,
                     years=[2022, 2023, 2024, 2025, 2026], table_codes=list(NINE_TABLE_RULES),
                     cell_ranges=[dict(rows=[0, 300], columns=[0, 30])], semantics={"blank": "zero"})
                for region in ("甲局", "上海市", "测试局")]
    path.write_text(json.dumps(policies, ensure_ascii=False))
    monkeypatch.setenv("GOVBUDGET_EMPTY_VALUE_CONVENTIONS", str(path))
    yield path


@pytest.fixture(scope="session")
def event_loop():
    """创建事件循环用于异步测试"""
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def mock_settings():
    """模拟配置对象"""
    settings = Mock()
    settings.get.side_effect = lambda key, default=None: {
        # 双模式配置
        'dual_mode.enabled': True,
        'dual_mode.timeout': 300,
        
        # AI配置
        'ai.enabled': True,
        'ai.model': 'test-model',
        'ai.timeout': 30,
        'ai.max_retries': 3,
        'ai.base_url': 'http://localhost:9009',
        
        # 规则配置
        'rules.enabled': True,
        'rules.config_path': '/path/to/rules.json',
        'rules.timeout': 60,
        
        # 合并配置
        'merge.enabled': True,
        'merge.conflict_threshold': 0.8,
        'merge.similarity_threshold': 0.7,
        
        # OCR配置
        'ocr.enabled': True,
        'ocr.engine': 'tesseract',
        'ocr.timeout': 120,
        
        # 文件配置
        'file.max_size': 50 * 1024 * 1024,  # 50MB
        'file.allowed_types': ['pdf'],
        'file.temp_dir': '/tmp',
        
        # 日志配置
        'logging.level': 'INFO',
        'logging.format': '%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    }.get(key, default)
    return settings


@pytest.fixture
def sample_pdf_content():
    """示例PDF内容"""
    return b"""
    %PDF-1.4
    1 0 obj
    <<
    /Type /Catalog
    /Pages 2 0 R
    >>
    endobj
    
    2 0 obj
    <<
    /Type /Pages
    /Kids [3 0 R]
    /Count 1
    >>
    endobj
    
    3 0 obj
    <<
    /Type /Page
    /Parent 2 0 R
    /MediaBox [0 0 612 792]
    /Contents 4 0 R
    >>
    endobj
    
    4 0 obj
    <<
    /Length 44
    >>
    stream
    BT
    /F1 12 Tf
    100 700 Td
    (Test PDF Content) Tj
    ET
    endstream
    endobj
    
    xref
    0 5
    0000000000 65535 f 
    0000000009 00000 n 
    0000000058 00000 n 
    0000000115 00000 n 
    0000000204 00000 n 
    trailer
    <<
    /Size 5
    /Root 1 0 R
    >>
    startxref
    296
    %%EOF
    """


@pytest.fixture
def temp_pdf_file(sample_pdf_content):
    """创建临时PDF文件"""
    with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as f:
        f.write(sample_pdf_content)
        temp_path = f.name
    
    yield temp_path
    
    # 清理
    if os.path.exists(temp_path):
        os.unlink(temp_path)


@pytest.fixture
def sample_issue_data():
    """示例问题数据"""
    return {
        "ai_issue": {
            "id": "ai_001",
            "source": "ai",
            "severity": "high",
            "title": "AI检测问题",
            "message": "AI检测到的预算执行问题",
            "evidence": [
                {
                    "page": 1,
                    "text": "预算执行率：45%",
                    "bbox": [100, 200, 300, 220],
                    "confidence": 0.9
                }
            ],
            "location": {
                "page": 1,
                "section": "预算执行情况",
                "coordinates": {"x": 100, "y": 200}
            },
            "metrics": {
                "execution_rate": 0.45,
                "threshold": 0.6,
                "deviation": -0.15
            },
            "tags": ["预算执行", "异常", "AI检测"],
            "suggestions": [
                "建议加强预算执行监控",
                "分析执行率低的原因"
            ],
            "confidence": 0.9,
            "created_at": 1640995200
        },
        "rule_issue": {
            "id": "rule_001",
            "source": "rule",
            "rule_id": "BUDGET_EXEC_001",
            "severity": "medium",
            "title": "预算执行率偏低",
            "message": "预算执行率低于标准阈值",
            "evidence": [
                {
                    "page": 1,
                    "text": "执行率：45%",
                    "bbox": [100, 200, 300, 220],
                    "rule_match": True
                }
            ],
            "location": {
                "page": 1,
                "table": "预算执行表",
                "row": 5,
                "column": 3
            },
            "metrics": {
                "threshold": 0.6,
                "actual": 0.45,
                "rule_weight": 0.8
            },
            "tags": ["预算执行", "规则检测"],
            "rule_description": "预算执行率应不低于60%",
            "created_at": 1640995200
        }
    }


@pytest.fixture
def sample_dual_mode_result(sample_issue_data):
    """示例双模式结果"""
    return {
        "ai_findings": [sample_issue_data["ai_issue"]],
        "rule_findings": [sample_issue_data["rule_issue"]],
        "merged": {
            "totals": {
                "ai": 1,
                "rule": 1,
                "merged": 2,
                "conflicts": 0,
                "agreements": 1
            },
            "conflicts": [],
            "agreements": [
                {
                    "ai_issue_id": "ai_001",
                    "rule_issue_id": "rule_001",
                    "similarity": 0.85,
                    "agreement_type": "semantic_match",
                    "merged_issue": {
                        "id": "merged_001",
                        "title": "预算执行率问题",
                        "severity": "high",
                        "sources": ["ai", "rule"]
                    }
                }
            ]
        },
        "meta": {
            "ai_model": "test-model",
            "rule_version": "1.0",
            "processing_time": 5.2,
            "timestamp": 1640995200
        }
    }


@pytest.fixture
def mock_job_context():
    """模拟作业上下文"""
    context = Mock()
    context.job_id = "test_job_123"
    context.pdf_path = "/path/to/test.pdf"
    context.mode = "dual"
    context.use_ai = True
    context.use_rules = True
    context.status_callback = Mock()
    return context


@pytest.fixture
def mock_ai_service():
    """模拟AI服务"""
    service = Mock()
    service.analyze = AsyncMock()
    service.is_available = AsyncMock(return_value=True)
    service.get_model_info = Mock(return_value={"model": "test-model", "version": "1.0"})
    return service


@pytest.fixture
def mock_rule_service():
    """模拟规则服务"""
    service = Mock()
    service.analyze = AsyncMock()
    service.load_rules = Mock()
    service.get_rule_count = Mock(return_value=10)
    return service


@pytest.fixture
def mock_merge_service():
    """模拟合并服务"""
    service = Mock()
    service.merge_findings = AsyncMock()
    service.detect_conflicts = Mock()
    service.find_agreements = Mock()
    return service


@pytest.fixture
def mock_logger():
    """模拟日志记录器"""
    logger = Mock()
    logger.info = Mock()
    logger.warning = Mock()
    logger.error = Mock()
    logger.debug = Mock()
    return logger


@pytest.fixture
def test_data_dir():
    """测试数据目录"""
    current_dir = os.path.dirname(__file__)
    data_dir = os.path.join(current_dir, "data")
    
    # 创建测试数据目录（如果不存在）
    if not os.path.exists(data_dir):
        os.makedirs(data_dir)
    
    return data_dir


@pytest.fixture
def cleanup_temp_files():
    """清理临时文件的fixture"""
    temp_files = []
    
    def add_temp_file(file_path):
        temp_files.append(file_path)
        return file_path
    
    yield add_temp_file
    
    # 清理所有临时文件
    for file_path in temp_files:
        if os.path.exists(file_path):
            try:
                os.unlink(file_path)
            except OSError:
                pass  # 忽略删除错误


# pytest配置
def pytest_configure(config):
    """pytest配置"""
    # 添加自定义标记
    config.addinivalue_line(
        "markers", "slow: marks tests as slow (deselect with '-m \"not slow\"')"
    )
    config.addinivalue_line(
        "markers", "integration: marks tests as integration tests"
    )
    config.addinivalue_line(
        "markers", "unit: marks tests as unit tests"
    )
    config.addinivalue_line(
        "markers", "frontend: marks tests as frontend tests"
    )
    config.addinivalue_line(
        "markers", "backend: marks tests as backend tests"
    )
    config.addinivalue_line(
        "markers",
        "real_database: 需要真实数据库的测试，必须同时请求 real_database_url fixture",
    )


def pytest_collection_modifyitems(config, items):
    """修改测试项目收集"""
    # 为没有标记的测试添加默认标记
    for item in items:
        if not any(item.iter_markers()):
            item.add_marker(pytest.mark.unit)


# 异步测试支持
@pytest.fixture(scope="session")
def anyio_backend():
    """anyio后端配置"""
    return "asyncio"


# 测试环境变量
@pytest.fixture(autouse=True)
def setup_test_env(monkeypatch):
    """设置测试环境变量"""
    test_env_vars = {
        "TESTING": "true",
        "AI_ASSIST_ENABLED": "true",
        "AI_EXTRACTOR_URL": "http://localhost:9009/ai/extract/v1",
        "LOG_LEVEL": "DEBUG"
    }
    
    for key, value in test_env_vars.items():
        monkeypatch.setenv(key, value)


# 数据库测试支持（如果需要）
@pytest.fixture
def mock_database():
    """模拟数据库连接"""
    db = Mock()
    db.execute = AsyncMock()
    db.fetch = AsyncMock()
    db.fetchrow = AsyncMock()
    db.fetchval = AsyncMock()
    return db
