"""主题市场的核心逻辑：库管理 + 主题包校验 + 身份规则。

## 为什么单独测核心层

UI 部分（列表、预览、按钮）改动频繁且靠人眼看；但**主题库的读写
规则**一旦错了，后果是用户收集的主题丢失或串色：

    * 导入别人的包 → 覆盖了自己的主题（id 冲突时必须是"新增"）
    * 老版本的单套 user_theme.json → 升级后消失
    * 半截写入 → 整个库损坏
    * 缺色的包被接受 → 界面出现黑块/透明

这些都不该靠点界面来发现。
"""
import json
import os

import pytest

from core import theme_library as TL

LIGHT = {
    "bg": "#f5f5f5", "card": "#ffffff", "card_border": "#dddddd",
    "text": "#1a1a1a", "text_secondary": "#666666", "accent": "#0067c0",
    "window_tint": "rgba(243,243,243,0.9)", "content_surface": "#ffffff",
}
DARK = {
    "bg": "#1a1a1a", "card": "#2a2a2a", "card_border": "#3a3a3a",
    "text": "#ffffff", "text_secondary": "#aaaaaa", "accent": "#60cdff",
    "window_tint": "rgba(30,30,30,0.85)", "content_surface": "#222222",
}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """每个用例独立的数据目录。"""
    root = str(tmp_path / "data")
    os.makedirs(root, exist_ok=True)

    from core import runtime

    monkeypatch.setattr(runtime, "app_data_dir", lambda: root)
    yield


def _pkg(name="测试主题", **kw):
    d = {"format": "kaomoji-theme", "format_version": 1,
         "name": name, "light": LIGHT, "dark": DARK}
    d.update(kw)
    return d


# ---------------------------------------------------------------- 库读写

def test_empty_library():
    lib = TL.load_library()
    assert lib["themes"] == []


def test_add_save_load_roundtrip():
    lib = TL.load_library()
    ok, msg, t = TL.add_theme(lib, _pkg("深海", author="小明",
                                        description="深蓝调"))
    assert ok, msg
    ok2, msg2 = TL.save_library(lib)
    assert ok2, msg2

    lib2 = TL.load_library()
    assert len(lib2["themes"]) == 1
    got = lib2["themes"][0]
    assert got["name"] == "深海"
    assert got["author"] == "小明"
    assert got["light"]["accent"] == "#0067c0"


def test_import_generates_new_id():
    """**关键**：导入别人的包必须生成新 id，不能覆盖已有的。

    否则"导入朋友的深海主题"会把自己那套同名的替换掉。
    """
    lib = TL.load_library()
    TL.add_theme(lib, _pkg("深海"))
    TL.save_library(lib)
    mine = TL.load_library()["themes"][0]

    ok, pkg = TL.export_package(mine["id"], lib)
    assert ok
    assert "id" not in pkg, "导出的包里不该带本机 id"

    ok2, msg, imported = TL.import_package(pkg, lib)
    assert ok2, msg
    assert imported["id"] != mine["id"], "导入后 id 必须不同"
    assert len(lib["themes"]) == 2, "导入应当是新增而不是覆盖"


def test_export_contains_meta():
    lib = TL.load_library()
    _ok, _m, t = TL.add_theme(lib, _pkg("暖阳", author="小红",
                                        description="暖色调"))
    ok, pkg = TL.export_package(t["id"], lib)
    assert ok
    assert pkg["format"] == "kaomoji-theme"
    assert pkg["name"] == "暖阳"
    assert pkg["author"] == "小红"
    assert pkg["description"] == "暖色调"
    assert pkg["light"]["bg"] == LIGHT["bg"]
    assert pkg["dark"]["bg"] == DARK["bg"]


# ---------------------------------------------------------------- 校验

def test_reject_incomplete_package():
    """缺色的包必须拒绝——否则界面上会出现黑块/透明。"""
    bad = {"format": "kaomoji-theme", "name": "坏", "light": {"bg": "#fff"}}
    ok, msg = TL.parse_package(bad)
    assert not ok
    assert "颜色" in msg


def test_reject_foreign_format():
    ok, _msg = TL.parse_package({"format": "other-app", "light": LIGHT})
    assert not ok


def test_reject_newer_version():
    pkg = _pkg()
    pkg["format_version"] = TL.PACKAGE_VERSION + 3
    ok, msg = TL.parse_package(pkg)
    assert not ok
    assert "更新" in msg


def test_accept_package_without_format_field():
    """手写/从别处复制的裸结构也要能导入（只要颜色齐）。"""
    ok, res = TL.parse_package({"name": "手写的", "light": LIGHT, "dark": DARK})
    assert ok
    assert res["name"] == "手写的"


def test_one_mode_fills_the_other():
    """只给浅色时，深色自动复用——避免"只有浅色"没法切。"""
    ok, res = TL.parse_package({"name": "单色", "light": LIGHT})
    assert ok
    assert res["dark"]["bg"] == LIGHT["bg"]


# ---------------------------------------------------------------- 兼容老格式

def test_legacy_single_theme_migrates():
    """**关键**：老版本的 user_theme.json（单套）不能丢。

    老格式：{"name": ..., "light": {...}, "dark": {...}}
    新格式：{"version": 2, "themes": [...]}
    """
    p = TL.library_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump({"name": "我的老主题", "light": LIGHT, "dark": DARK}, f)

    lib = TL.load_library()
    assert len(lib["themes"]) == 1, "老格式没有被识别"
    assert lib["themes"][0]["name"] == "我的老主题"

    # 写回后应当变成新格式
    TL.save_library(lib)
    with open(p, encoding="utf-8") as f:
        raw = json.load(f)
    assert "themes" in raw, "保存后应当是新格式"


def test_corrupt_file_returns_empty():
    """损坏的文件不能抛异常，也不能让程序打不开。"""
    p = TL.library_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write("{ 这不是合法 json")
    lib = TL.load_library()
    assert lib["themes"] == []


# ---------------------------------------------------------------- 操作

def test_remove_and_rename():
    lib = TL.load_library()
    _ok, _m, t = TL.add_theme(lib, _pkg("原名"))
    assert TL.rename_theme(lib, t["id"], "新名")
    assert TL.get_theme(lib, t["id"])["name"] == "新名"
    assert TL.remove_theme(lib, t["id"])
    assert TL.get_theme(lib, t["id"]) is None


def test_add_same_id_updates():
    """同 id 再写一次 = 更新那一条（用于编辑已有主题）。"""
    lib = TL.load_library()
    _ok, _m, t = TL.add_theme(lib, _pkg("原名"))
    again = dict(t)
    again["name"] = "改过名"
    TL.add_theme(lib, again)
    assert len(lib["themes"]) == 1
    assert lib["themes"][0]["name"] == "改过名"


def test_name_length_clamped():
    lib = TL.load_library()
    _ok, _m, t = TL.add_theme(lib, _pkg("超长" * 50))
    assert len(t["name"]) <= 40


def test_file_roundtrip(tmp_path):
    pkg = _pkg("文件测试")
    path = str(tmp_path / "x.json")
    ok, msg = TL.write_package_file(path, pkg)
    assert ok, msg
    ok2, data = TL.read_package_file(path)
    assert ok2
    assert data["name"] == "文件测试"


# ---------------------------------------------------------------- 独立配置

#: 一套一眼就能认出来的深蓝配色（与经典差异极大，便于断言）
BLUE = {
    "bg": "#0b1220", "card": "#16233a", "card_border": "#24344f",
    "text": "#e6f0ff", "text_secondary": "#8fa8c8", "accent": "#4da3ff",
    "window_tint": "rgba(11,18,32,0.92)", "content_surface": "#101a2c",
}


def _add_blue():
    lib = TL.load_library()
    ok, msg, t = TL.add_theme(lib, {"name": "深海", "light": BLUE,
                                    "dark": BLUE})
    assert ok, msg
    TL.save_library(lib)
    return t


def test_library_theme_resolves_to_its_own_colors():
    """**回归**：收藏主题的 id 必须能解析出**它自己**的颜色。

    ## 实测踩到的现象

    在候选条的独立配置里选了收藏的主题，候选条却还是经典配色。

    根因：`resolve_palette()` 只认 `load_presets()` 里的内置四套。
    收藏主题的 id 形如 `t-1796385290-6c0dd3`，它找不到就**静默回退**
    到 classic —— 用户看到"选了没反应"。
    """
    from core.theme_presets import resolve_palette

    t = _add_blue()
    pal = resolve_palette(t["id"], "light")
    assert pal.get("bg") == BLUE["bg"], (
        "收藏的主题解析出来不是它自己的颜色（bg=%r）——"
        "说明 resolve_palette 不认识主题库。" % (pal.get("bg"),))
    assert pal.get("preset") == t["id"], (
        "preset 应当如实反映用户选的是收藏主题，而不是回退成 classic。")


def test_unknown_preset_falls_back_to_classic():
    """不存在的 id 必须明确回退成 classic（不能假装成功）。"""
    from core.theme_presets import resolve_palette

    pal = resolve_palette("t-根本不存在", "light")
    assert pal.get("preset") == "classic", (
        "未知 preset 应当回退成 classic，否则上层会以为它被成功应用了。")


def test_override_uses_library_theme_independently():
    """**核心回归**：独立配置用收藏主题时，不能污染主配置。

    ## 这里曾经的设计错误

    最初为了让收藏主题生效，应用逻辑会把它的色板写成**全局**的
    `user_theme.json`。后果：

        给候选条选一套收藏主题
        → 全局色板被覆盖
        → 主窗口跟着变（它本来没要求变）
        → 用户看到"我只改了候选条，怎么全都变了"

    正确做法：让 `resolve_palette()` 认识主题库，各界面直接引用 id。
    """
    from core.theme_presets import resolve_palette
    from core.theme_profile import get_profile, resolve, set_override

    t = _add_blue()
    cfg = {}
    set_override(cfg, "picker", {"theme_preset": t["id"]})

    # 候选条用的是收藏主题
    picker_preset = resolve(cfg, "picker").get("theme_preset")
    assert picker_preset == t["id"]
    assert resolve_palette(picker_preset, "light").get("bg") == BLUE["bg"]

    # 主配置**没有**被污染
    main_preset = get_profile(cfg).get("theme_preset")
    assert main_preset != t["id"], (
        "给候选条设独立主题，主配置却被改成了同一个——"
        "所有界面都会跟着变。")
    assert resolve_palette(main_preset, "light").get("bg") == "#f3f3f3", (
        "主窗口应当仍是经典配色。")


def test_custom_theme_does_not_require_accent():
    """**回归**：编辑器产出的主题包只有 7 个键（没有 accent）。

    强调色在本程序里是独立设置的（外观页有专门的「强调色」选项），
    主题编辑器根本不让它编辑。若把它当成"必需"，用户在主题市场
    点「新建」、什么都不改直接确定，就会提示"缺少必需的颜色项"，
    而且对话框已经关了，想改都没地方改。
    """
    from ui.theme_editor import ThemeEditorDialog

    from PySide6.QtWidgets import QApplication

    if QApplication.instance() is None:
        QApplication([])
    dlg = ThemeEditorDialog({})
    data = dlg.result_data()
    for mode in ("light", "dark"):
        assert "accent" not in data[mode], (
            "编辑器不应产出 accent——它是独立设置的")
        assert len(data[mode]) >= len(TL.REQUIRED_KEYS) - 1

    lib = TL.load_library()
    ok, msg, _t = TL.add_theme(lib, data)
    assert ok, (
        "编辑器产出的主题包被库拒绝了（%s）——"
        "用户点「新建 → 确定」就会看到错误提示。" % msg)


def test_editor_highlights_missing_colors():
    """编辑器要能指出**哪一行**有问题，而不是只说"缺少颜色"。"""
    from ui.theme_editor import ThemeEditorDialog

    from PySide6.QtWidgets import QApplication

    if QApplication.instance() is None:
        QApplication([])
    dlg = ThemeEditorDialog({})
    # 制造两个问题：一个缺色、一个非法值
    dlg._data["light"].pop("bg", None)
    dlg._data["light"]["text"] = "红色"

    bad = dlg._validate()
    assert len(bad) == 2, bad
    dlg._highlight_problems(bad)
    hl = [k for k, row in dlg._rows.items()
          if getattr(row, "_highlight", False)]
    assert set(hl) == {"bg", "text"}, (
        "有问题的行没有被高亮出来：%r" % (hl,))
