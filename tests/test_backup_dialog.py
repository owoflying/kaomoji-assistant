"""选择对话框的交互逻辑：勾选、全选/反选、按钮禁用、汇总文字。

## 为什么单独测对话框

后端（`core.backup`）已经有用例保证"只导勾选的分类"。但界面上还有一层
容易出错的逻辑：

    * 默认勾什么（应该是"有数据的全勾上"）
    * 全不选时主按钮必须禁用（否则点下去会走一遍必然失败的路径）
    * 禁用时**要说原因**（灰着不说为什么是最让人烦躁的 UI）
    * 本机没数据的分类要显示出来但禁用（不能直接消失）
    * 汇总的"共 N 个文件 / X MB"必须跟着勾选实时变

这些都属于"点一下才知道对不对"的行为，所以真的把对话框构造出来测。
"""
import pytest


@pytest.fixture
def info():
    """模拟本机数据：plugins 这一类是空的。"""
    return {
        "settings": {"count": 1, "size": 2048, "files": ["config.json"]},
        "appearance": {"count": 2, "size": 1052672,
                       "files": ["user_theme.json", "background.png"]},
        "learning": {"count": 1, "size": 194000,
                     "files": ["emotion_model_user.json"]},
        "usage": {"count": 1, "size": 2255, "files": ["user_state.json"]},
        "content": {"count": 2, "size": 400,
                    "files": ["user_kaomoji.json", "user_triggers.json"]},
        "plugins": {"count": 0, "size": 0, "files": []},
    }


@pytest.fixture
def dlg(qapp, info):
    from ui.backup_dialog import BackupSelectDialog

    return BackupSelectDialog(info, mode="export")


def test_default_selects_all_with_data(dlg):
    """默认把**有数据的**分类全勾上（用户不改也能一键全导）。"""
    assert dlg.selected_categories() == [
        "settings", "appearance", "learning", "usage", "content"]


def test_empty_category_is_shown_but_disabled(dlg):
    """没有数据的分类**照样显示**，只是禁用。

    直接隐藏的后果：用户不知道自己"没导插件设置"是因为没有，
    还是因为工具漏了。显示 + 标注「（无数据）」能一次说清。
    """
    box = dlg._boxes["plugins"]
    assert box is not None, "空的分类不该被整行砍掉"
    assert not box.isEnabled()
    assert "无数据" in box.text()
    assert "plugins" not in dlg.selected_categories()


def test_select_none_disables_button_with_reason(dlg):
    """全不选 → 主按钮禁用，且汇总里写明原因。"""
    dlg._set_all(False)
    assert dlg.selected_categories() == []
    assert not dlg._ok_btn.isEnabled()
    assert "至少选择一项" in dlg._summary.text()


def test_summary_updates_with_selection(dlg):
    """汇总文字跟着勾选实时变（文件数、体积、分类名）。"""
    dlg._set_all(False)
    dlg._boxes["content"].setChecked(True)
    text = dlg._summary.text()
    assert "自定义内容" in text
    assert "2 个文件" in text
    assert dlg._ok_btn.isEnabled()

    dlg._boxes["appearance"].setChecked(True)
    text2 = dlg._summary.text()
    assert "2 类" in text2
    assert "4 个文件" in text2


def test_invert_skips_disabled(dlg):
    """反选不能把禁用项（无数据）翻成勾选。"""
    dlg._invert()
    assert "plugins" not in dlg.selected_categories()
    # 原本全部勾选 → 反选后应该一项不剩
    assert dlg.selected_categories() == []


def test_import_mode_wording(qapp, info):
    """导入模式的标题/按钮文案与导出一致地不同，避免用户搞混方向。"""
    from ui.backup_dialog import BackupSelectDialog

    d = BackupSelectDialog(info, mode="import")
    assert "导入" in d.windowTitle()
    assert d._ok_btn.text() == "导入"


def test_ask_categories_returns_none_on_cancel(qapp, info, monkeypatch):
    """取消要返回 None，而不是空列表。

    调用方据此区分"用户放弃了"和"用户一个都没选"（后者根本到不了）。
    """
    import ui.backup_dialog as bd

    monkeypatch.setattr(bd.BackupSelectDialog, "exec", lambda self: 0)
    assert bd.ask_categories(info, mode="export") is None


def test_ask_categories_returns_selection(qapp, info, monkeypatch):
    """确认时返回 `Selection`，用 `.categories` 取分类列表。

    ## 为什么不再是裸列表/tuple

    "取消返回 None、确认返回 tuple" 这种形状不统一的接口，会让调用方
    写出 `a, b = ask_categories(...)` 然后一取消就炸（实际发生过两次）。
    现在只有一种非空形状：`Selection`。
    """
    import ui.backup_dialog as bd

    def _fake_exec(self):
        self._set_all(False)
        self._boxes["content"].setChecked(True)
        return 1

    monkeypatch.setattr(bd.BackupSelectDialog, "exec", _fake_exec)
    got = bd.ask_categories(info, mode="export")
    assert got is not None
    assert got.categories == ["content"]
    assert got.plugins is None          # 没开 with_plugins，不筛插件


def test_item_change_callback_fires(qapp, info):
    """勾选变化时回调会带上当前选中列表（供宿主做实时预览）。"""
    from ui.backup_dialog import BackupSelectDialog

    seen = []
    d = BackupSelectDialog(info, mode="export",
                           on_items_changed=lambda cats: seen.append(list(cats)))
    d._set_all(False)
    d._boxes["settings"].setChecked(True)
    assert seen, "回调一次都没触发"
    assert seen[-1] == ["settings"]
