"""选择对话框的返回值形状：取消时不许让调用方炸。

## 这两条 bug 的实际表现

用户点「导出数据…」，在弹出的选择框里点**取消**，控制台立刻报：

    TypeError: cannot unpack non-iterable NoneType object
    File "ui/pages/settings_page.py", line 436, in _on_export_data
        cats, plugins = ask_categories(...)

根因是接口返回形状不固定：

    取消 → None
    确认 → (分类列表, 插件列表)

于是 `cats, plugins = ...` 这种写法在取消时必然炸——而**取消是最常见的操作**。
同一个坑在导出和导入各踩了一次。

现在 `ask_categories()` 只返回一种非空形状（`Selection`），
调用方 `sel = ask_categories(...)` → `if sel is None: return`。
"""
import pytest


@pytest.fixture
def info():
    return {
        "settings": {"count": 1, "size": 100, "files": ["config.json"]},
        "plugin_bodies": {
            "count": 2, "size": 200,
            "files": ["plugin_bodies/p1/main.py", "plugin_bodies/p1/plugin.json"],
            "plugins": [{"id": "p1", "name": "P1", "version": "1.0",
                         "files": ["plugin_bodies/p1/main.py"],
                         "files_count": 2, "size": 200}],
        },
    }


def _install(monkeypatch, accepted):
    """替换 exec，模拟用户确认/取消。accepted=None 表示取消。"""
    import ui.backup_dialog as bd

    def _fake_exec(self):
        if accepted is None:
            return 0
        accepted(self)
        return 1

    monkeypatch.setattr(bd.BackupSelectDialog, "exec", _fake_exec)


def test_cancel_returns_none_not_tuple(qapp, info, monkeypatch):
    """取消返回 None —— 这是调用方唯一需要判的空值形状。"""
    import ui.backup_dialog as bd

    _install(monkeypatch, None)
    assert bd.ask_categories(info, mode="export", with_plugins=True) is None


def test_accept_returns_selection_object(qapp, info, monkeypatch):
    """确认返回 Selection；两个字段都能直接取。"""
    import ui.backup_dialog as bd

    _install(monkeypatch, lambda dl: None)
    sel = bd.ask_categories(info, mode="export", with_plugins=True)
    assert sel is not None
    assert sel.categories  # 默认全选有数据的
    assert "plugin_bodies" in sel.categories
    assert sel.plugins == ["p1"]


def test_cancel_yields_single_empty_shape(qapp, info, monkeypatch):
    """**核心回归**：取消时只有一种空值形状 —— 裸 None。

    修复前"确认"返回元组、"取消"返回 None，形状不统一，
    导致 `cats, plugins = ask_categories(...)` 在取消时抛
    TypeError: cannot unpack non-iterable NoneType object。

    现在：取消 → None；确认 → Selection。调用方先判 None 即可。
    """
    import ui.backup_dialog as bd

    # 取消：_install 传 None 表示 exec 返回 0
    _install(monkeypatch, None)
    sel = bd.ask_categories(info, mode="export", with_plugins=True)
    assert sel is None

    # 正确写法：先判空，再取字段
    cats = sel.categories if sel is not None else None
    plugins = sel.plugins if sel is not None else None
    assert cats is None and plugins is None

    # 确认：拿到 Selection，字段齐备
    _install(monkeypatch, lambda dl: None)
    sel2 = bd.ask_categories(info, mode="export", with_plugins=True)
    assert sel2 is not None
    assert isinstance(sel2.categories, list)


def test_selection_supports_unpacking(qapp, info, monkeypatch):
    """Selection 支持 `a, b = sel`，兼容既有解包写法。"""
    from ui.backup_dialog import Selection

    s = Selection(["settings"], ["p1"])
    cats, plugins = s
    assert cats == ["settings"]
    assert plugins == ["p1"]
    assert s[0] == ["settings"]
    assert len(s) == 2


def test_selection_defaults(qapp):
    """不筛插件时 plugins 是 None（表示"全部"），不是空列表。"""
    from ui.backup_dialog import Selection

    s = Selection(["settings"])
    assert s.categories == ["settings"]
    assert s.plugins is None, (
        "None 表示不筛插件；空列表表示用户把插件全取消了，两者语义不同")


def test_settings_page_checks_none_before_unpacking():
    """结构守卫：设置页必须先判 None 再取字段。

    只查源码里的调用形式——把 `a, b = ask_categories(...)` 这种
    会在取消时炸的写法钉死不许回来。
    """
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "ui", "pages", "settings_page.py")
    with io.open(path, encoding="utf-8") as f:
        src = f.read()

    assert "sel = ask_categories(" in src, (
        "ask_categories 的返回值应先赋给变量再判空，不能直接解包")
    assert "cats, plugins = ask_categories(" not in src, (
        "出现了 `cats, plugins = ask_categories(...)`——取消时会抛 "
        "TypeError: cannot unpack non-iterable NoneType object")
