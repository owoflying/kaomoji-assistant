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
