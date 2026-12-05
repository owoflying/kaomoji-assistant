"""插件私有设置：被正确收集、正确还原、且不和插件本体混在一起。

## bug 记录

用户反馈：明明给插件配过东西，备份里「插件设置」永远显示"无数据"。

根因是 `EXPORT_DIRS` 写的是：

    ("plugins", "plugins", "插件私有设置")

路径取 `data_dir/plugins`，标注却是"私有设置"。而真实位置由
`runtime.plugin_settings_dir()` 决定：

    打包态  %APPDATA%/KaomojiAssistant/plugin_settings/
    源码态  <项目>/data/plugin_settings/

两种形态都不等于 `data_dir/plugins`，所以这一类**永远是 0 条**。
打包态下 `data_dir/plugins` 反而是插件**本体**目录，概念彻底混了。

现在设置与本体各走各的收集函数，包内也用不同前缀：
    plugin_settings/<id>.json     私有设置
    plugin_bodies/<id>/...        插件本体
"""
import json
import os
import zipfile

import pytest

from core import backup


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    """造三个目录：数据、插件本体、插件设置，并把 runtime 指过去。"""
    from core import runtime

    data = tmp_path / "data"
    data.mkdir()
    (data / "config.json").write_text('{"theme_mode":"dark"}', encoding="utf-8")

    settings = tmp_path / "plugin_settings"
    settings.mkdir()
    (settings / "demo.json").write_text(
        json.dumps({"enabled": True, "level": 3}), encoding="utf-8")
    (settings / "other.json").write_text(
        json.dumps({"x": 1}), encoding="utf-8")

    bodies = tmp_path / "plugins"
    (bodies / "demo").mkdir(parents=True)
    (bodies / "demo" / "plugin.json").write_text(
        json.dumps({"name": "Demo", "version": "1.0", "api_version": 2}),
        encoding="utf-8")
    (bodies / "demo" / "main.py").write_text("x = 1\n", encoding="utf-8")

    monkeypatch.setattr(runtime, "plugin_settings_dir",
                        lambda: str(settings))
    monkeypatch.setattr(runtime, "plugins_dir", lambda: str(bodies))
    return {"data": str(data), "settings": str(settings), "bodies": str(bodies)}


# ---------------------------------------------------------------- 收集
def test_plugin_settings_are_collected(dirs):
    """核心回归：插件设置要被扫到（修复前恒为 0）。"""
    got = [i for i in backup.collect(dirs["data"], None) if i[2] == "plugins"]
    rels = {rel for _f, rel, _c, _d in got}
    assert "plugin_settings/demo.json" in rels
    assert "plugin_settings/other.json" in rels


def test_plugin_settings_survey_reports_data(dirs):
    """survey 的 plugins 分类必须有 count/size（界面据此显示"有数据"）。"""
    info = backup.survey(dirs["data"])
    assert info["plugins"]["count"] == 2
    assert info["plugins"]["size"] > 0


def test_settings_and_bodies_are_separate_categories(dirs):
    """两个分类互不串味：只要设置时不带本体，反之亦然。"""
    only_settings = [i for i in backup.collect(dirs["data"], ["plugins"])]
    assert {c for _f, _r, c, _d in only_settings} == {"plugins"}
    assert all(r.startswith("plugin_settings/") for _f, r, _c, _d in only_settings)

    only_bodies = [i for i in backup.collect(dirs["data"], ["plugin_bodies"])]
    assert {c for _f, _r, c, _d in only_bodies} == {"plugin_bodies"}
    assert all(r.startswith("plugin_bodies/") for _f, r, _c, _d in only_bodies)


# ---------------------------------------------------------------- 往返
def test_export_then_import_restores_settings(dirs, tmp_path, monkeypatch):
    """往返：导出设置 → 清空 → 导入，内容必须原样回来。"""
    from core import runtime

    pkg = str(tmp_path / "b.zip")
    ok, msg, m = backup.export_all(dirs["data"], pkg, categories=["plugins"])
    assert ok, msg
    assert {f["path"] for f in m["files"]} == {
        "plugin_settings/demo.json", "plugin_settings/other.json"}

    # 新机器：空的设置目录
    new_settings = tmp_path / "new_settings"
    new_settings.mkdir()
    monkeypatch.setattr(runtime, "plugin_settings_dir", lambda: str(new_settings))
    new_data = tmp_path / "newdata"
    new_data.mkdir()

    ok, msg, detail = backup.import_all(pkg, str(new_data),
                                        categories=["plugins"])
    assert ok, msg
    p = new_settings / "demo.json"
    assert p.is_file(), "插件设置没落到 plugin_settings_dir()"
    assert json.loads(p.read_text(encoding="utf-8"))["level"] == 3
    # 绝不能落到数据目录下
    assert not os.path.exists(str(new_data / "plugin_settings"))


def test_zip_layout_uses_prefix(dirs, tmp_path):
    """包内路径必须带 plugin_settings/ 前缀，与插件本体分开。"""
    pkg = str(tmp_path / "b.zip")
    backup.export_all(dirs["data"], pkg, categories=["plugins"])
    with zipfile.ZipFile(pkg) as zf:
        names = {n for n in zf.namelist() if n != backup.MANIFEST}
    assert names == {"plugin_settings/demo.json",
                     "plugin_settings/other.json"}


def test_import_rejects_settings_path_escape(tmp_path, monkeypatch):
    """恶意包：`plugin_settings/../../x` 不能写出设置目录。"""
    from core import runtime

    settings = tmp_path / "settings"
    settings.mkdir()
    monkeypatch.setattr(runtime, "plugin_settings_dir", lambda: str(settings))

    pkg = str(tmp_path / "evil.zip")
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr(backup.MANIFEST, json.dumps({
            "format": "kaomoji-backup",
            "format_version": backup.FORMAT_VERSION,
            "files": [{"path": "plugin_settings/../../evil.json",
                       "category": "plugins", "size": 2}],
        }))
        zf.writestr("plugin_settings/../../evil.json", "{}")

    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    ok, _msg, detail = backup.import_all(pkg, data)
    assert not os.path.exists(str(tmp_path / "evil.json"))
    assert detail.get("written") == []


def test_import_skips_bytecode_in_settings(tmp_path, monkeypatch):
    """设置目录里的 .pyc 之类不该被写回。"""
    from core import runtime

    settings = tmp_path / "settings"
    settings.mkdir()
    monkeypatch.setattr(runtime, "plugin_settings_dir", lambda: str(settings))

    pkg = str(tmp_path / "b.zip")
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr(backup.MANIFEST, json.dumps({
            "format": "kaomoji-backup",
            "format_version": backup.FORMAT_VERSION,
            "files": [{"path": "plugin_settings/x.pyc",
                       "category": "plugins", "size": 2}],
        }))
        zf.writestr("plugin_settings/x.pyc", "bc")

    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    _ok, _msg, detail = backup.import_all(pkg, data)
    assert not (settings / "x.pyc").exists()
    assert detail.get("written") == []
