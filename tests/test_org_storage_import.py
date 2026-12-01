from __future__ import annotations

from pathlib import Path

from src.services import org_storage as org_storage_module


def _patch_storage_paths(tmp_path: Path, monkeypatch) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(org_storage_module, "DATA_DIR", data_dir)
    monkeypatch.setattr(org_storage_module, "ORG_FILE", data_dir / "organizations.json")
    monkeypatch.setattr(org_storage_module, "LINKS_FILE", data_dir / "job_org_links.json")


def test_import_supports_department_unit_template(tmp_path: Path, monkeypatch):
    _patch_storage_paths(tmp_path, monkeypatch)
    storage = org_storage_module.OrganizationStorage()

    rows = [
        {"department_name": "上海市普陀区民政局", "unit_name": "上海市普陀区民政局本级"},
        {"department_name": "上海市普陀区民政局", "unit_name": "上海市普陀区社会福利院"},
    ]
    result = storage.import_from_list(rows, clear_existing=True)

    assert result.success
    assert result.imported == 3  # 1 department + 2 units

    departments = storage.get_by_level("department")
    units = storage.get_by_level("unit")
    assert len(departments) == 1
    assert len(units) == 2
    assert all(unit.parent_id == departments[0].id for unit in units)

    validation = storage.validate_hierarchy()
    assert validation["valid"] is True


def test_import_fails_when_parent_not_found(tmp_path: Path, monkeypatch):
    _patch_storage_paths(tmp_path, monkeypatch)
    storage = org_storage_module.OrganizationStorage()

    rows = [{"name": "孤儿单位", "level": "unit", "parent": "不存在部门"}]
    result = storage.import_from_list(rows, clear_existing=True)

    assert result.success is False
    assert result.imported == 0
    assert any("父级未找到" in msg for msg in result.errors)


def test_import_rejects_same_entity_written_with_different_benji_forms(tmp_path: Path, monkeypatch):
    _patch_storage_paths(tmp_path, monkeypatch)
    storage = org_storage_module.OrganizationStorage()

    rows = [
        {"department_name": "上海市普陀区民政局", "unit_name": "上海市普陀区民政局本级"},
        {"department_name": "上海市普陀区民政局", "unit_name": "上海市普陀区民政局（本级）"},
    ]
    result = storage.import_from_list(rows, clear_existing=True)

    assert result.success is False
    assert result.imported == 0
    assert any("重复组织" in msg for msg in result.errors)


def test_add_rejects_existing_org_with_equivalent_identity(tmp_path: Path, monkeypatch):
    _patch_storage_paths(tmp_path, monkeypatch)
    storage = org_storage_module.OrganizationStorage()
    storage.add(
        org_storage_module.Organization(
            id="dept-1", name="上海市水务局", level="department", parent_id=None
        )
    )
    storage.add(
        org_storage_module.Organization(
            id="unit-1", name="上海市水务局（本级）", level="unit", parent_id="dept-1"
        )
    )

    try:
        storage.add(
            org_storage_module.Organization(
                id="unit-2", name="上海市水务局本级", level="unit", parent_id="dept-1"
            )
        )
    except ValueError as exc:
        assert "重复组织" in str(exc)
    else:
        raise AssertionError("同一主体的另一种写法不能被重复写入")


def test_storage_loads_utf8_sig_json(tmp_path: Path, monkeypatch):
    _patch_storage_paths(tmp_path, monkeypatch)
    org_storage_module.ORG_FILE.write_text(
        (
            '\ufeff{\n'
            '  "organizations": [\n'
            '    {\n'
            '      "id": "dept-1",\n'
            '      "name": "上海市普陀区人民政府办公室",\n'
            '      "level": "department",\n'
            '      "parent_id": null,\n'
            '      "code": "D001",\n'
            '      "keywords": ["办公室"]\n'
            '    }\n'
            '  ],\n'
            '  "meta": {}\n'
            '}'
        ),
        encoding="utf-8",
    )

    storage = org_storage_module.OrganizationStorage()

    departments = storage.get_by_level("department")
    assert len(departments) == 1
    assert departments[0].name == "上海市普陀区人民政府办公室"


def test_non_batch_lookups_do_not_copy_full_catalog_lists(tmp_path: Path, monkeypatch):
    """[P2-H] 非 batch_read 路径下 get_by_id / get_job_org 等查询不得触发全量列表拷贝。"""
    _patch_storage_paths(tmp_path, monkeypatch)
    storage = org_storage_module.OrganizationStorage()
    storage.add(
        org_storage_module.Organization(
            id="dept-fast", name="上海市普陀区测试局", level="department", parent_id=None
        )
    )
    storage.link_job("job-fast", "dept-fast")

    snapshot_calls = 0
    real_snapshot = storage._snapshot_current_locked

    def _counted_snapshot():
        nonlocal snapshot_calls
        snapshot_calls += 1
        return real_snapshot()

    monkeypatch.setattr(storage, "_snapshot_current_locked", _counted_snapshot)

    assert storage.get_by_id("dept-fast").name == "上海市普陀区测试局"
    assert storage.get_job_org("job-fast").org_id == "dept-fast"
    assert storage.get_children(None)[0].id == "dept-fast"
    assert storage.get_org_jobs("dept-fast") == ["job-fast"]
    assert snapshot_calls == 0

    with storage.batch_read():
        assert storage.get_by_id("dept-fast") is not None
        assert storage.get_job_org("job-fast").org_id == "dept-fast"
    assert snapshot_calls == 1
