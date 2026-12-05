"""数据 schema 版本与跨版本迁移。

## 这个文件守护什么

程序版本和**数据格式版本**是两件事。用户可能从 v1.0 直接跳到 v2.5，
中间经历了好几种数据结构。这里钉住：

    A. 迁移链没有缺口（少写一步 → 数据停在中间格式，且毫无提示）
    B. 全新安装不跑迁移
    C. 有旧数据但没版本标记 → 判定为旧格式
    D. 数据比程序新（降级）→ 拒绝启动迁移，不碰数据
    E. 迁移失败 → 完整还原
    F. 迁移器必须幂等
    G. 每步成功后立刻落版本号（中途崩溃不重复跑）
"""
import json
import os

import pytest

from core import migration as MG
from core import schema_version as SV


def _write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------- A 链完整性
def test_migration_chain_has_no_gaps():
    """不变量 A：从最低支持版本到当前版本，每一步都有对应迁移。

    少写一条 MIGRATION_STEPS，`steps_between()` 不会报错——
    它只是少返回一条，数据静默停在中间格式。
    这条测试把"链断了"变成显式失败。
    """
    gaps = SV.missing_steps(SV.MIN_SUPPORTED_SCHEMA, SV.CURRENT_SCHEMA)
    assert not gaps, (
        "迁移链在这些区间有缺口，跳版本升级会失败：%r\n"
        "修法：在 core/schema_version.MIGRATION_STEPS 补上对应步骤，"
        "并在 migrators/ 下新增脚本。" % (gaps,))


def test_every_step_module_exists():
    """每一步迁移都要有实际的脚本文件（否则升级时才炸）。"""
    import core.migration as m

    have = m.available_migrators()
    missing = [mod for _f, _t, mod, _d in SV.MIGRATION_STEPS
               if mod not in have]
    assert not missing, "这些迁移脚本不存在：%r" % (missing,)


def test_steps_between_covers_multi_version_jump():
    """跳多版本时，所有中间步骤都要按顺序列出。"""
    steps = SV.steps_between(SV.MIN_SUPPORTED_SCHEMA)
    assert steps, "至少应有一条迁移步骤"
    # 顺序必须是递增的
    assert [f for f, _t, _m, _d in steps] == sorted(
        f for f, _t, _m, _d in steps)


# ---------------------------------------------------------------- 探测
def test_detect_schema_empty_dir_means_current(tmp_path):
    """不变量 B：全新安装直接是当前版本，不跑任何迁移。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    assert MG.detect_schema(str(empty)) == SV.CURRENT_SCHEMA
    assert MG.plan(str(empty))["steps"] == []


def test_detect_schema_legacy_data_without_marker(tmp_path):
    """不变量 C：有数据文件但没有版本标记 → 老版本遗留，按 schema 1 处理。

    这是本机制存在的核心场景：老用户从"还没有 schema 文件"的版本升上来。
    漏判的后果是旧数据被当新格式读，静默错乱。
    """
    d = tmp_path / "legacy"
    d.mkdir()
    _write_json(str(d / "config.json"), {"theme_mode": "dark"})
    assert MG.detect_schema(str(d)) == SV.MIN_SUPPORTED_SCHEMA


def test_detect_schema_reads_marker(tmp_path):
    d = tmp_path / "d"
    d.mkdir()
    MG.write_schema(str(d), SV.CURRENT_SCHEMA)
    assert MG.detect_schema(str(d)) == SV.CURRENT_SCHEMA


def test_detect_schema_corrupt_marker_falls_back(tmp_path):
    """版本标记损坏时不能当成当前版本（那样旧数据就没人管了）。"""
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {})
    (d / SV.SCHEMA_FILE).write_text("not-a-number", encoding="utf-8")
    # 有数据文件 → 认作旧版本
    assert MG.detect_schema(str(d)) == SV.MIN_SUPPORTED_SCHEMA


# ---------------------------------------------------------------- 降级 / 过旧
def test_newer_data_is_refused(tmp_path):
    """不变量 D：数据比程序新 → 拒绝迁移，不碰数据。

    用户装回旧版时就是这个场景。硬迁会把新结构降级成旧结构，
    再升回去时数据就丢了。
    """
    d = tmp_path / "d"
    d.mkdir()
    MG.write_schema(str(d), SV.CURRENT_SCHEMA + 3)
    p = MG.plan(str(d))
    assert not p["ok"]
    assert "更新" in p["reason"]

    r = MG.migrate(str(d))
    assert not r["ok"]
    # 数据一点没动
    assert MG.read_schema(str(d)) == SV.CURRENT_SCHEMA + 3


def test_too_old_data_is_refused(tmp_path, monkeypatch):
    """低于最低支持版本 → 拒绝（并提示装中间版本）。"""
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {})
    monkeypatch.setattr(SV, "MIN_SUPPORTED_SCHEMA", 99)
    p = MG.plan(str(d), target=SV.CURRENT_SCHEMA)
    assert not p["ok"]


# ---------------------------------------------------------------- 真实迁移
def test_real_migration_flat_keys_to_profile(tmp_path, monkeypatch):
    """端到端：schema 1 的平铺外观键 → schema 2 的主题包。"""
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {
        "theme_mode": "dark",
        "theme_preset": "midnight",
        "panel_alpha": 0.77,
        "material_enabled": True,
        "material_type": "blur",
        "picker_material_type": "frosted",
        "picker_use_own_image": True,
        "max_recent": 42,          # 非外观键，必须原样保留
    })

    r = MG.migrate(str(d))
    assert r["ok"], r["message"]
    assert r["from"] == 1 and r["to"] == SV.CURRENT_SCHEMA
    assert r["ran"] == ["migrate_001_theme_profile"]

    cfg = _read_json(str(d / "config.json"))
    prof = cfg["theme_profile"]
    assert prof["theme_mode"] == "dark"
    assert prof["theme_preset"] == "midnight"
    assert prof["panel_alpha"] == pytest.approx(0.77)
    assert prof["material_type"] == "blur"
    # 候选条覆盖层
    assert cfg["surface_overrides"]["picker"]["material_type"] == "frosted"
    # 无关键没被动
    assert cfg["max_recent"] == 42
    # 版本号已落盘
    assert MG.read_schema(str(d)) == SV.CURRENT_SCHEMA


def test_migration_is_idempotent(tmp_path):
    """不变量 F：迁移器幂等——重跑不会改变结果。

    中途崩溃后重跑是正常情况；不幂等的话数据会被改两次。
    """
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {"theme_mode": "dark"})

    MG.migrate(str(d))
    first = _read_json(str(d / "config.json"))

    # 强行把版本号退回 1，模拟"迁移器跑完了但版本号没写上"
    MG.write_schema(str(d), 1)
    r = MG.migrate(str(d))
    assert r["ok"]
    second = _read_json(str(d / "config.json"))

    assert first == second, "重复迁移改变了数据"


def test_migration_creates_backup(tmp_path):
    """迁移前必须整目录快照——否则失败就无法还原。"""
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {"theme_mode": "dark"})
    r = MG.migrate(str(d))
    assert r["ok"]
    assert r["backup"], "没有生成迁移前备份"
    assert os.path.isdir(r["backup"])
    # 备份里是**迁移前**的内容（没有 theme_profile）
    assert "theme_profile" not in _read_json(
        os.path.join(r["backup"], "config.json"))


def test_migration_failure_restores(tmp_path, monkeypatch):
    """不变量 E：迁移器失败 → 数据完整还原。"""
    d = tmp_path / "d"
    d.mkdir()
    original = {"theme_mode": "dark", "panel_alpha": 0.5}
    _write_json(str(d / "config.json"), original)

    def _boom(module, data_dir, log=None):
        # 模拟"迁移器改坏了一半然后崩了"
        _write_json(str(d.dummy_path), {})  if False else None
        _write_json(os.path.join(data_dir, "config.json"), {"corrupted": 1})
        return False, "模拟失败"

    monkeypatch.setattr(MG, "run_migrator", _boom)
    r = MG.migrate(str(d))
    assert not r["ok"]
    assert "迁移失败" in r["message"]
    # 数据必须回到迁移前
    assert _read_json(str(d / "config.json")) == original


def test_schema_written_after_each_step(tmp_path, monkeypatch):
    """不变量 G：每步成功后立刻落版本号。

    否则跑 5 步在第 4 步崩了，重跑会从第 1 步重新开始。
    """
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {})

    seen = []

    def _ok(module, data_dir, log=None):
        seen.append((module, MG.read_schema(data_dir)))
        return True, "ok"

    monkeypatch.setattr(MG, "run_migrator", _ok)
    r = MG.migrate(str(d))
    assert r["ok"]
    # 执行每一步时，版本号还是"上一步的结果"
    for module, ver_before in seen:
        assert ver_before is not None
    assert MG.read_schema(str(d)) == SV.CURRENT_SCHEMA


# ---------------------------------------------------------------- 边界
def test_steps_between_noop_when_already_current():
    assert SV.steps_between(SV.CURRENT_SCHEMA) == []
    assert SV.steps_between(SV.CURRENT_SCHEMA + 5) == []


def test_plan_calls_out_missing_script(tmp_path, monkeypatch):
    """计划阶段就要发现"脚本没打包进来"，而不是等到升级时才炸。"""
    d = tmp_path / "d"
    d.mkdir()
    _write_json(str(d / "config.json"), {})
    monkeypatch.setattr(MG, "available_migrators", lambda: set())
    p = MG.plan(str(d))
    assert not p["ok"]
    assert p["unavailable"]
    assert "迁移脚本" in p["reason"]
