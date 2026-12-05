"""按分类导出 / 导入：可选项、可选范围、以及"取消勾选真的不碰"。

## 这个文件守护什么

改造前「数据迁移」只有全选：

    · 用户看不到包里到底有什么
    · 想只迁移自定义颜文字，必须把 AI 权重、背景图、插件配置一起带走
    · 导入别人的备份时避不开「AI 训练数据」这类因人而异的东西

现在支持逐类勾选。这里钉住四条：

    A. 只勾几类 → 包里就只有那几类（且 manifest 记录了这个选择）
    B. 全不勾 → 明确失败，**不能偷偷变成全选**
    C. 只导几类时，未勾选的分类**本机数据不被改写**
    D. 旧的 v1 包（没有 categories 字段）仍然能正常导入
"""
import json
import os
import zipfile

from core import backup


def _write_json(path, obj):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)


def _read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _make_dataset(root):
    """一份覆盖全部 6 个分类的数据目录。"""
    os.makedirs(os.path.join(root, "plugins", "demo"), exist_ok=True)
    _write_json(os.path.join(root, "config.json"), {"theme_mode": "dark"})
    _write_json(os.path.join(root, "user_theme.json"), {"name": "mine"})
    with open(os.path.join(root, "background.png"), "wb") as f:
        f.write(b"\x89PNG" + b"0" * 100)
    _write_json(os.path.join(root, "emotion_model_user.json"), {"n": 42})
    _write_json(os.path.join(root, "rank_net.json"), {"samples": 7})
    _write_json(os.path.join(root, "user_state.json"), {"recent": ["(A)"]})
    _write_json(os.path.join(root, "user_kaomoji.json"), {"mine": ["(B)"]})
    _write_json(os.path.join(root, "user_triggers.json"), {"t": "(C)"})
    _write_json(os.path.join(root, "plugins", "demo", "settings.json"),
                {"k": "v"})
    # 不该出现的
    with open(os.path.join(root, "welcome_shown.txt"), "w") as f:
        f.write("1")


# ---------------------------------------------------------------- 分类规范化
def test_normalize_none_means_all():
    """None = 没传参 = 全部（保持既有调用方的语义）。"""
    assert backup.normalize_categories(None) == backup.CATEGORY_ORDER


def test_normalize_empty_means_none_selected():
    """**空列表 = 用户什么都没选**，不能偷偷变成全选。

    这是本次改造最容易写错的一处：`if not categories: 全部` 会把
    "取消全选"翻译成"导出全部"，然后用户拿着一个不该有内容的包走。
    """
    assert backup.normalize_categories([]) == ()


def test_normalize_drops_unknown_and_sorts():
    got = backup.normalize_categories(["content", "bogus", "settings"])
    assert got == ("settings", "content")


# ---------------------------------------------------------------- 导出
def test_export_only_selected_categories(tmp_path):
    """不变量 A：只勾几类 → 包里就只有那几类。"""
    root = str(tmp_path / "data")
    _make_dataset(root)
    out = str(tmp_path / "b.zip")

    ok, msg, m = backup.export_all(root, out, categories=["content"])
    assert ok, msg
    paths = {f["path"] for f in m["files"]}
    assert paths == {"user_kaomoji.json", "user_triggers.json"}, paths
    assert m["categories"] == ["content"]

    with zipfile.ZipFile(out) as zf:
        names = {n for n in zf.namelist() if n != backup.MANIFEST}
    assert names == {"user_kaomoji.json", "user_triggers.json"}


def test_export_empty_selection_refused(tmp_path):
    """不变量 B：全不勾 → 拒绝，且**不生成文件**。"""
    root = str(tmp_path / "data")
    _make_dataset(root)
    out = str(tmp_path / "b.zip")
    ok, msg, m = backup.export_all(root, out, categories=[])
    assert not ok
    assert m is None
    assert not os.path.exists(out), "拒绝时不该留下任何文件"
    assert "没有勾选" in msg


def test_export_selected_category_with_no_data_is_reported(tmp_path):
    """勾了但本机没有这类数据 → 明确告诉用户，而不是打一个空包。"""
    root = str(tmp_path / "data")
    os.makedirs(root, exist_ok=True)
    _write_json(os.path.join(root, "config.json"), {"a": 1})
    ok, msg, m = backup.export_all(
        root, str(tmp_path / "b.zip"), categories=["learning"])
    assert not ok
    assert m is None
    assert "没有可导出" in msg


def test_export_categories_recorded_in_manifest(tmp_path):
    """manifest 要记录"这次选了哪几类"，便于事后核对。"""
    root = str(tmp_path / "data")
    _make_dataset(root)
    _ok, _msg, m = backup.export_all(
        root, str(tmp_path / "b.zip"),
        categories=["appearance", "usage"])
    assert m["categories"] == ["appearance", "usage"]
    assert m["format_version"] >= 2


# ---------------------------------------------------------------- survey
def test_survey_counts_and_sizes(tmp_path):
    """survey 给界面提供"每类有多少文件、多大、叫什么"。"""
    root = str(tmp_path / "data")
    _make_dataset(root)
    info = backup.survey(root)

    assert info["settings"]["count"] == 1
    assert "config.json" in info["settings"]["files"]
    assert info["content"]["count"] == 2          # 颜文字 + 短语
    assert info["appearance"]["size"] > 0
    # 本机没有的分类也要有条目（count=0），界面好统一渲染
    assert all(cat in info for cat in backup.CATEGORY_ORDER)
    # 不该导出的文件不出现在任何分类里
    all_files = [f for v in info.values() for f in v["files"]]
    assert "welcome_shown.txt" not in all_files


def test_manifest_by_category_matches_survey_shape(tmp_path, monkeypatch):
    """导入侧的分类聚合与导出侧**同构**，界面才能共用一套渲染。

    `plugin_bodies` 这一类额外带 `plugins` 明细（逐个插件），
    这是给导入侧展开"每个插件一行"用的，其它分类没有这个字段。
    """
    from core import runtime

    monkeypatch.setattr(runtime, "plugins_dir",
                        lambda: str(tmp_path / "no_plugins"))
    root = str(tmp_path / "data")
    _make_dataset(root)
    _ok, _msg, m = backup.export_all(root, str(tmp_path / "b.zip"))
    by_cat = backup.manifest_by_category(m)
    assert set(by_cat) == set(backup.CATEGORY_ORDER)
    assert by_cat["content"]["count"] == 2
    base = {"count", "size", "files"}
    for cat, v in by_cat.items():
        if cat == "plugin_bodies":
            assert set(v) == base | {"plugins"}
        else:
            assert set(v) == base


# ---------------------------------------------------------------- 导入
def test_import_only_selected_leaves_others_untouched(tmp_path):
    """不变量 C：只导几类时，未勾选的分类**本机数据不被改写**。

    这是这次改造的核心价值：用户能只搬"自定义内容"，
    而不动本机已有的设置和训练数据。
    """
    src = str(tmp_path / "src")
    _make_dataset(src)
    pkg = str(tmp_path / "b.zip")
    backup.export_all(src, pkg)

    dst = str(tmp_path / "dst")
    os.makedirs(dst, exist_ok=True)
    _write_json(os.path.join(dst, "config.json"), {"theme_mode": "light"})
    _write_json(os.path.join(dst, "user_kaomoji.json"), {"mine": ["(LOCAL)"]})

    ok, msg, detail = backup.import_all(pkg, dst, categories=["content"])
    assert ok, msg

    # 勾选的：被覆盖
    assert _read_json(os.path.join(dst, "user_kaomoji.json"))["mine"] == ["(B)"]
    # 没勾的：保持本机原样
    assert _read_json(os.path.join(dst, "config.json"))["theme_mode"] == "light"
    assert not os.path.exists(os.path.join(dst, "user_state.json"))
    # 且被跳过的文件被如实报告
    assert "config.json" in detail["skipped_category"]


def test_import_reports_written_list(tmp_path):
    """导入结果要能逐条列出**实际写了哪些文件**。"""
    src = str(tmp_path / "src")
    _make_dataset(src)
    pkg = str(tmp_path / "b.zip")
    backup.export_all(src, pkg)

    dst = str(tmp_path / "dst")
    ok, _msg, detail = backup.import_all(
        pkg, dst, categories=["settings", "usage"])
    assert ok
    written = set(detail["written"])
    assert "config.json" in written
    assert "user_state.json" in written
    assert "user_kaomoji.json" not in written


def test_import_backup_covers_only_selected(tmp_path):
    """导入前的自动备份也只备份**即将被覆盖的那几类**。"""
    src = str(tmp_path / "src")
    _make_dataset(src)
    pkg = str(tmp_path / "b.zip")
    backup.export_all(src, pkg)

    dst = str(tmp_path / "dst")
    os.makedirs(dst, exist_ok=True)
    _write_json(os.path.join(dst, "config.json"), {"theme_mode": "light"})
    _write_json(os.path.join(dst, "user_kaomoji.json"), {"mine": ["(L)"]})

    ok, _msg, detail = backup.import_all(
        pkg, dst, categories=["content"], make_backup=True)
    assert ok
    bk = detail.get("backup_dir")
    assert bk and os.path.isdir(bk)
    # 只备份了 content 这一类的本机旧值
    assert _read_json(os.path.join(bk, "user_kaomoji.json"))["mine"] == ["(L)"]
    assert not os.path.exists(os.path.join(bk, "config.json"))


def test_import_selected_category_absent_in_package(tmp_path):
    """勾了包里没有的分类 → 明确失败，而不是"成功导入 0 个"。"""
    src = str(tmp_path / "src")
    _make_dataset(src)
    pkg = str(tmp_path / "b.zip")
    backup.export_all(src, pkg, categories=["content"])

    dst = str(tmp_path / "dst")
    ok, msg, detail = backup.import_all(pkg, dst, categories=["learning"])
    assert not ok
    assert "没有对应文件" in msg
    assert detail["written"] == []


# ---------------------------------------------------------------- 兼容性
def test_old_v1_package_still_imports(tmp_path):
    """不变量 D：改造前导出的包（v1，无 categories 字段）仍能导入。

    用户手上还留着旧备份，不能因为升级就不认了。
    """
    dst = str(tmp_path / "dst")
    os.makedirs(dst, exist_ok=True)
    pkg = str(tmp_path / "old.zip")
    with zipfile.ZipFile(pkg, "w") as zf:
        zf.writestr(backup.MANIFEST, json.dumps({
            "format": "kaomoji-backup",
            "format_version": 1,
            "app_version": "1.0",
            "files": [{"path": "config.json", "category": "settings",
                       "size": 10}],
        }, ensure_ascii=False))
        zf.writestr("config.json", '{"theme_mode": "dark"}')

    ok, msg, _m = backup.inspect(pkg)
    assert ok, msg

    ok, msg, detail = backup.import_all(pkg, dst)
    assert ok, msg
    assert "config.json" in detail["written"]
    assert _read_json(os.path.join(dst, "config.json"))["theme_mode"] == "dark"


# ---------------------------------------------------------------- 描述表
def test_every_category_has_human_description():
    """每个分类都必须有"这是什么 / 勾上会怎样"。

    缺一条的后果：界面上那一行只有标题和数字，用户不知道自己在选什么。
    而「AI 训练数据」这种名字，不解释没人猜得到是"模型学到的权重"。
    """
    for cat in backup.CATEGORY_ORDER:
        info = backup.CATEGORY_INFO.get(cat)
        assert info, "分类 %s 缺少描述" % cat
        assert info.get("title"), cat
        assert info.get("detail"), "分类 %s 缺少「这是什么」" % cat
        assert info.get("effect"), "分类 %s 缺少「勾上会怎样」" % cat
        assert cat in backup.CATEGORY_LABELS, cat


def test_category_of_maps_paths():
    """路径 → 分类的映射（导入时按勾选筛选要用）。

    ⚠ 插件相关的两个前缀**不能混**：

        plugin_settings/<id>.json   私有设置  → "plugins"
        plugin_bodies/<id>/...      插件本体  → "plugin_bodies"

    早先插件设置走的是 `plugins/` 目录（被误当成数据目录下的子目录），
    与插件本体撞名，导致设置类永远收不到东西。
    """
    assert backup._category_of("config.json") == "settings"
    assert backup._category_of("background.png") == "appearance"
    assert backup._category_of("plugin_settings/demo.json") == "plugins"
    assert backup._category_of("plugin_bodies/demo/main.py") == "plugin_bodies"
    assert backup._category_of("welcome_shown.txt") is None
