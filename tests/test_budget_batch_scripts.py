"""预算批量脚本的隔离回归：配置覆盖、重复提交与失败恢复。

不连真实数据库、不发真实网络请求；只验证脚本自身的编排与落盘语义。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from scripts import enqueue_budget_analysis as enqueue
from scripts import import_budget_corpus as importer
from scripts import retry_budget_analysis as retry


class _FakeSession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}


class _FakeResponse:
    def __init__(self, status_code: int, text: str = "") -> None:
        self.status_code = status_code
        self.text = text


def _last_json_object(text: str) -> dict:
    """脚本会连续打印多段 JSON；取最后一段做断言。"""
    decoder = json.JSONDecoder()
    index = text.rfind("\n{")
    while index != -1:
        try:
            value, _ = decoder.raw_decode(text[index + 1 :])
        except ValueError:
            index = text.rfind("\n{", 0, index)
            continue
        if isinstance(value, dict):
            return value
        index = text.rfind("\n{", 0, index)
    return json.loads(text)


def _prepare_importer(monkeypatch, root: Path, out_dir: Path) -> None:
    monkeypatch.setattr(importer, "_read_env", lambda: None)
    monkeypatch.setattr(importer, "_api_key", lambda: "test-key")
    monkeypatch.setattr(importer, "_session_token", lambda: "test-token")
    monkeypatch.setattr(importer, "_db_existing_hashes", lambda: set())
    monkeypatch.setattr(importer, "_sha256", lambda _path: "sha-test")
    monkeypatch.setattr(importer.requests, "Session", _FakeSession)
    monkeypatch.setattr(
        sys,
        "argv",
        ["import_budget_corpus.py", "--root", str(root), "--output-dir", str(out_dir)],
    )


def test_config_values_are_read_after_env_load(monkeypatch):
    monkeypatch.setenv("GOVBUDGET_MATERIAL_ROOT", "/tmp/gbc-materials")
    monkeypatch.setenv("GOVBUDGET_API_BASE", "http://127.0.0.1:19999/")

    assert str(importer._default_material_root()) == "/tmp/gbc-materials"
    assert importer._api_base() == "http://127.0.0.1:19999"


def test_import_default_root_uses_env_loaded_by_read_env(tmp_path, monkeypatch, capsys):
    material_root = tmp_path / "materials"
    material_root.mkdir()
    out_dir = tmp_path / "out"
    _prepare_importer(monkeypatch, material_root, out_dir)
    monkeypatch.setattr(
        importer,
        "_read_env",
        lambda: monkeypatch.setenv("GOVBUDGET_MATERIAL_ROOT", str(material_root)),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["import_budget_corpus.py", "--output-dir", str(out_dir)],
    )

    assert importer.main() == 0

    payload = _last_json_object(capsys.readouterr().out)
    assert payload["材料根目录"] == str(material_root.resolve())
    assert payload["扫描文件"] == 0


def test_import_failure_then_retry_recovers(tmp_path, monkeypatch, capsys):
    material_root = tmp_path / "materials"
    source = material_root / "预算上海市" / "2025" / "a.pdf"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"%PDF-1.4 test")
    out_dir = tmp_path / "out"
    _prepare_importer(monkeypatch, material_root, out_dir)
    monkeypatch.setattr(
        importer,
        "_preflight",
        lambda _session, _task, _doc_type: {
            "ok": True,
            "report_year": "2025",
            "binding_decision": {"decision": "bound", "organization_id": "org-1"},
        },
    )
    attempts: list[str] = []

    def _upload(_session, task, org_id, doc_type, **_kwargs):
        attempts.append(task.sha)
        if len(attempts) == 1:
            raise RuntimeError("upload interrupted")
        return {
            "ok": True,
            "status_code": 200,
            "payload": {"job_id": "job-1", "organization_name": "Org One"},
        }

    monkeypatch.setattr(importer, "_upload", _upload)

    assert importer.main() == 0
    first = _last_json_object(capsys.readouterr().out)
    assert first["失败"] == 1
    assert first["上传成功"] == 0

    assert importer.main() == 0
    second = _last_json_object(capsys.readouterr().out)
    assert second["上传成功"] == 1

    assert importer.main() == 0
    third = _last_json_object(capsys.readouterr().out)
    assert third["续跑跳过"] == 1
    assert third["本轮待处理"] == 0
    assert len(attempts) == 2


def test_enqueue_duplicate_response_does_not_abort(monkeypatch, tmp_path, capsys):
    job_ids = tmp_path / "ids.txt"
    job_ids.write_text("job-1\njob-2\n", encoding="utf-8")
    monkeypatch.setenv("GOVBUDGET_API_BASE", "http://backend.test:9999/")
    monkeypatch.setattr(enqueue, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(enqueue, "_token", lambda: "test-token")
    monkeypatch.setattr(enqueue.time, "sleep", lambda _seconds: None)

    async def _counts():
        return {"queued": 0, "processing": 0, "uploaded": 0, "error": 0}

    monkeypatch.setattr(enqueue, "_counts", _counts)

    calls: list[str] = []

    def _post(url, **_kwargs):
        calls.append(url)
        return _FakeResponse(409, "duplicate") if url.endswith("job-2") else _FakeResponse(200, "ok")

    monkeypatch.setattr(enqueue.requests, "post", _post)
    monkeypatch.setattr(
        sys,
        "argv",
        ["enqueue_budget_analysis.py", "--job-ids-file", str(job_ids), "--submit-workers", "2"],
    )

    assert enqueue.main() == 0

    assert sorted(calls) == [
        "http://backend.test:9999/api/analyze/job-1",
        "http://backend.test:9999/api/analyze/job-2",
    ]
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary == {"提交成功": 1, "失败": 1}


def test_enqueue_network_error_is_counted_and_continues(monkeypatch, tmp_path, capsys):
    job_ids = tmp_path / "ids.txt"
    job_ids.write_text("job-1\njob-2\n", encoding="utf-8")
    monkeypatch.setattr(enqueue, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(enqueue, "_token", lambda: "test-token")
    monkeypatch.setattr(enqueue.time, "sleep", lambda _seconds: None)

    async def _counts():
        return {"queued": 0, "processing": 0, "uploaded": 0, "error": 0}

    monkeypatch.setattr(enqueue, "_counts", _counts)

    def _post(url, **_kwargs):
        if url.endswith("job-1"):
            raise TimeoutError("connection reset")
        return _FakeResponse(200, "ok")

    monkeypatch.setattr(enqueue.requests, "post", _post)
    monkeypatch.setattr(
        sys,
        "argv",
        ["enqueue_budget_analysis.py", "--job-ids-file", str(job_ids), "--submit-workers", "2"],
    )

    assert enqueue.main() == 0
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary == {"提交成功": 1, "失败": 1}


def test_retry_reports_failures_without_crashing(monkeypatch, capsys):
    monkeypatch.setenv("GOVBUDGET_API_BASE", "http://backend.test:9999")
    monkeypatch.setattr(retry, "load_dotenv", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(retry, "_token", lambda: "test-token")
    monkeypatch.setattr(
        retry,
        "_fetch_errors",
        lambda _kinds: [
            {"job_uuid": "job-1", "filename": "a.pdf", "error_message": "pipeline_cancelled"},
            {"job_uuid": "job-2", "filename": "b.pdf", "error_message": "pipeline_cancelled"},
        ],
    )
    urls: list[str] = []

    def _post(url, **_kwargs):
        urls.append(url)
        if url.endswith("job-1"):
            raise TimeoutError("connection reset")
        return _FakeResponse(200, "ok")

    monkeypatch.setattr(retry.requests, "post", _post)
    monkeypatch.setattr(sys, "argv", ["retry_budget_analysis.py", "--workers", "2"])

    assert retry.main() == 0

    assert sorted(urls) == [
        "http://backend.test:9999/api/analyze/job-1",
        "http://backend.test:9999/api/analyze/job-2",
    ]
    summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert summary == {"重跑提交成功": 1, "失败": 1}
