"""插件本体（代码 + 清单）的备份与还原。

## 这个文件回答的问题

改造前「插件」这一类其实只覆盖了插件私有设置，**插件本体从来没有被备份过**：

    EXPORT_DIRS = (("plugins", "plugins", "插件私有设置"),)

这个 `"plugins"` 是相对 `data_dir`（`%APPDATA%/KaomojiAssistant`）的路径。
而插件本体由 `runtime.plugins_dir()` 决定：

    打包态  %APPDATA%/KaomojiAssistant/plugins   ← 恰好重合，能扫到
    源码态  <项目根>/plugins                      ← 在数据目录之外，扫不到

源码态下 `data_dir` 里没有 `plugins` 子目录，于是 `collect()` 返回 0 条，
**一声不响地什么都没导**。分类名又写着"插件私有设置"，
没人会怀疑它其实想指插件本体。

现在拆成两个分类：

    plugins        插件私有设置（plugin_settings/<id>.json）
    plugin_bodies  插件本体（plugin.json + 入口脚本 + 其它资源）

而且插件本体支持**逐插件勾选**。这里钉住：

    A. 插件本体确实被收集，且包内路径带独立命名空间
    B. 可以只导某几个插件
    C. 导入时落回 plugins_dir()，而不是数据目录
    D. __pycache__ / .pyc 这类不进包
    E. 恶意包里的路径逃逸（plugin_bodies/../../x）被拒绝
"""
import json
import os
import zipfile

import pytest

from core import backup


@pytest.fixture
def plugins_root(tmp_path, monkeypatch):
    """造一个带两个插件的临时插件目录，并把 runtime 指过去。"""
    from core import runtime

    root = tmp_path / "plugins"
    root.mkdir()

    def _mk(pid, files):
        d = root / pid
        d.mkdir()
        for name, content in files.items():
            p = d / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")

    _mk("alpha", {
        "plugin.json": json.dumps({"name": "阿尔法", "version": "1.2",
                                   "api_version": 2}),
        "main.py": "def setup(api):\n    pass\n",
        "assets/icon.txt": "ico",
        # 不该进备份的：字节码缓存
        "__pycache__/main.cpython-313.pyc": "bytecode",
    })
    _mk("beta", {
        "plugin.json": json.dumps({"name": "贝塔", "version": "0.9",
                                   "api_version": 2}),
        "main.py": "print(1)\n",
    })

    monkeypatch.setattr(runtime, "plugins_dir", lambda: str(root))
    return root


def _write_json(path, obj):
    os.makedirs(os.path.dirname(str(path)) or ".", exist_ok=True)
    with open(str(path), "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


# ---------------------------------------------------------------- 发现
def test_list_plugins_reads_manifest(plugins_root):
    """插件列表要能读出名称/版本/API 版本，供界面展示。"""
    got = {p["id"]: p for p in backup.list_plugins("ignored")}
    assert set(got) == {"alpha", "beta"}
    assert got["alpha"]["name"] == "阿尔法"
    assert got["alpha"]["version"] == "1.2"
    assert got["alpha"]["api_version"] == 2
    assert "main.py" in got["alpha"]["files"]


def test_list_plugins_skips_bytecode(plugins_root):
    """不变量 D：`__pycache__` 和 .pyc 不进备份。"""
    got = {p["id"]: p for p in backup.list_plugins("ignored")}
    for p in got.values():
        for f in p["files"]:
            assert "__pycache__" not in f, f
            assert not f.endswith(".pyc"), f


def test_list_plugins_tolerates_broken_manifest(plugins_root):
    """清单坏掉的插件也要列出来（用 id 兜底），不能直接消失。

    "它坏了"恰恰是用户最想排查/排除的情况。
    """
    (plugins_root / "broken").mkdir()
    (plugins_root / "broken" / "main.py").write_text("x", encoding="utf-8")
    (plugins_root / "broken" / "plugin.json").write_text(
        "{ this is not json", encoding="utf-8")

    got = {p["id"]: p for p in backup.list_plugins("ignored")}
    assert "broken" in got
    assert got["broken"]["name"] == "broken"


# ---------------------------------------------------------------- 导出
def test_export_plugin_bodies(plugins_root, tmp_path):
    """不变量 A：插件本体被收集，且走独立包内命名空间。"""
    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    out = str(tmp_path / "b.zip")

    ok, msg, m = backup.export_all(data, out, categories=["plugin_bodies"])
    assert ok, msg
    paths = {f["path"] for f in m["files"]}
    assert "plugin_bodies/alpha/main.py" in paths
    assert "plugin_bodies/alpha/plugin.json" in paths
    assert "plugin_bodies/alpha/assets/icon.txt" in paths
    assert "plugin_bodies/beta/main.py" in paths
    assert all(p.startswith("plugin_bodies/") for p in paths)
    # 清单里记了"带了哪几个插件"
    assert m["plugins"] == ["alpha", "beta"]

    with zipfile.ZipFile(out) as zf:
        names = set(zf.namelist())
    assert "plugin_bodies/alpha/main.py" in names
    assert not any("__pycache__" in n for n in names)


def test_export_selected_plugins_only(plugins_root, tmp_path):
    """不变量 B：只导指定插件。"""
    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    ok, msg, m = backup.export_all(
        data, str(tmp_path / "b.zip"),
        categories=["plugin_bodies"], plugins=["beta"])
    assert ok, msg
    pids = {f["path"].split("/")[1] for f in m["files"]}
    assert pids == {"beta"}
    assert m["plugins"] == ["beta"]


def test_export_does_not_mix_plugin_settings_and_bodies(plugins_root, tmp_path):
    """两个分类互不串味：只要本体时，设置文件不该混进来。"""
    data = str(tmp_path / "data")
    os.makedirs(os.path.join(data, "plugin_settings"), exist_ok=True)
    _write_json(os.path.join(data, "plugin_settings", "alpha.json"), {"a": 1})

    ok, _msg, m = backup.export_all(
        data, str(tmp_path / "b.zip"), categories=["plugin_bodies"])
    assert ok
    cats = {f["category"] for f in m["files"]}
    assert cats == {"plugin_bodies"}


# ---------------------------------------------------------------- 导入
def test_import_plugin_bodies_land_in_plugins_dir(plugins_root, tmp_path,
                                                  monkeypatch):
    """不变量 C：插件本体要落回 `plugins_dir()`，而不是数据目录。"""
    from core import runtime

    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    pkg = str(tmp_path / "b.zip")
    backup.export_all(data, pkg, categories=["plugin_bodies"])

    # 换一台"新机器"：空的插件目录 + 空的数据目录
    new_root = tmp_path / "newplugins"
    new_root.mkdir()
    monkeypatch.setattr(runtime, "plugins_dir", lambda: str(new_root))
    new_data = str(tmp_path / "newdata")
    os.makedirs(new_data, exist_ok=True)

    ok, msg, detail = backup.import_all(pkg, new_data,
                                        categories=["plugin_bodies"])
    assert ok, msg
    assert (new_root / "alpha" / "main.py").is_file()
    assert (new_root / "beta" / "plugin.json").is_file()
    # 绝对不能落到数据目录下
    assert not os.path.exists(os.path.join(new_data, "plugin_bodies"))
    assert "alpha" in (detail.get("plugins") or [])


def test_import_selected_plugins_only(plugins_root, tmp_path, monkeypatch):
    """导入也支持只装某几个插件。"""
    from core import runtime

    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    pkg = str(tmp_path / "b.zip")
    backup.export_all(data, pkg, categories=["plugin_bodies"])

    new_root = tmp_path / "newplugins"
    new_root.mkdir()
    monkeypatch.setattr(runtime, "plugins_dir", lambda: str(new_root))
    new_data = str(tmp_path / "newdata")
    os.makedirs(new_data, exist_ok=True)

    ok, msg, detail = backup.import_all(
        pkg, new_data, categories=["plugin_bodies"], plugins=["alpha"])
    assert ok, msg
    assert (new_root / "alpha" / "main.py").is_file()
    assert not (new_root / "beta").exists(), "没勾的插件不该被装上"
    # 被跳过的要如实报告
    assert any("plugin_bodies/beta/" in s
               for s in detail.get("skipped_category") or [])


def test_import_rejects_plugin_path_escape(tmp_path, monkeypatch):
    """不变量 E：`plugin_bodies/../../x` 这类路径必须被拒绝。

    `_safe_relpath` 先挡一层（含 `..` 直接判非法），`_target_path`
    再用 commonpath 复核一次。备份包可能来自别人，这是必守的边界。
    """
    from core import runtime

    new_root = tmp_path / "plugins"
    new_root.mkdir()
    monkeypatch.setattr(runtime, "plugins_dir", lambda: str(new_root))

    pkg = str(tmp_path / "evil.zip")
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr(backup.MANIFEST, json.dumps({
            "format": "kaomoji-backup",
            "format_version": backup.FORMAT_VERSION,
            "files": [{"path": "plugin_bodies/../../evil.py",
                       "category": "plugin_bodies", "size": 4}],
        }))
        zf.writestr("plugin_bodies/../../evil.py", "pwn")

    data = str(tmp_path / "data")
    os.makedirs(data, exist_ok=True)
    ok, _msg, detail = backup.import_all(pkg, data)
    assert not os.path.exists(str(tmp_path / "evil.py")), (
        "路径逃逸写到了数据目录外面")
    assert not (new_root / ".." / "evil.py").exists()
    assert detail.get("written") == []


# ---------------------------------------------------------------- 描述
def test_plugin_bodies_category_is_documented():
    """两个插件分类都要有清楚的说明——尤其是"插件会执行代码"这件事。"""
    for cat in ("plugins", "plugin_bodies"):
        info = backup.CATEGORY_INFO.get(cat)
        assert info, "分类 %s 缺少描述" % cat
        assert info.get("detail") and info.get("effect")
        assert cat in backup.CATEGORY_LABELS

    # 插件本体的说明必须提醒安全性
    body = backup.CATEGORY_INFO["plugin_bodies"]
    assert "代码" in body["detail"] or "代码" in body["effect"]
