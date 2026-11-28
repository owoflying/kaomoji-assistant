"""颜文字收藏：数据层一直在，但**从来没接过界面**。

## 背景

`UserState.favorites` / `toggle_favorite()` / `is_favorite()` 早就写好了，
`WEIGHT_FAVORITE` 也一直参与推荐排序——但全项目**没有任何界面**
能调用它们。用户能"被收藏"，却没有任何地方能看到收藏了什么、
也没法主动收藏。

这个文件守住接好的部分：

    * 库页要有「⭐ 收藏」分类，且排在「全部」之前
    * 选中条目 → 点收藏 → 列表/按钮状态都要对
    * 取消收藏（再点一次 / 收藏分类里双击）要生效
    * 刷新列表后**不能丢掉当前选中项**
      （丢了按钮就不知道显示"收藏"还是"取消收藏"）
    * 别处改了收藏（候选条右键、导入备份），库页要跟着刷新
"""
import os


def _make_page(tmp_path, qapp, favorites=None):
    """造一个带 UserState 的库页。"""
    from core.kaomoji_data import KaomojiData
    from core.user_state import UserState
    from ui.pages.library_page import LibraryPage

    d = str(tmp_path / "d")
    os.makedirs(d, exist_ok=True)
    st = UserState(path=os.path.join(d, "state.json"))
    st.favorites = list(favorites or [])
    page = LibraryPage(KaomojiData(), state=st)
    return page, st


def test_favorites_category_exists_and_first(tmp_path, qapp):
    """「⭐ 收藏」必须是第一个分类。

    放在最前面是因为它是用户自己建的集合，比内置分类更常用。
    """
    page, _st = _make_page(tmp_path, qapp)
    try:
        cats = [page.cat_combo.itemText(i)
                for i in range(page.cat_combo.count())]
        assert "⭐ 收藏" in cats, "库里没有收藏分类——收藏功能等于没有界面"
        assert cats[0] == "⭐ 收藏", cats[:3]
    finally:
        page.close()


def test_toggle_favorite_from_page(tmp_path, qapp):
    """选中条目点收藏，数据与界面都要更新。"""
    page, st = _make_page(tmp_path, qapp)
    try:
        page.cat_combo.setCurrentIndex(page.cat_combo.findText("全部"))
        qapp.processEvents()
        page.list_w.setCurrentRow(0)
        qapp.processEvents()
        text = page._current_text()
        assert text

        before = st.is_favorite(text)
        page._toggle_current_favorite()
        qapp.processEvents()

        assert st.is_favorite(text) != before, "点收藏没有改变收藏状态"
        # 按钮文字要跟着反映当前状态
        expected = "取消收藏" if st.is_favorite(text) else "收藏"
        assert page.fav_btn.text() == expected, (
            "按钮文字与实际状态不一致：状态=%s 按钮=%r"
            % (st.is_favorite(text), page.fav_btn.text()))
        # 列表里要有星标
        label = page.list_w.item(0).text()
        if st.is_favorite(text):
            assert label.startswith("⭐"), "收藏后列表里没有星标：%r" % label
    finally:
        page.close()


def test_selection_survives_refresh(tmp_path, qapp):
    """**关键回归**：刷新列表不能丢掉当前选中项。

    ## 实测踩到的现象

    `_refresh_list()` 里 `list_w.clear()` 会把选中状态一起清掉。
    收藏之后马上重建列表 → 当前项变成 None → 收藏按钮不知道
    该显示"收藏"还是"取消收藏"，直接禁用。用户想再点一下取消，
    按钮却是灰的。
    """
    page, st = _make_page(tmp_path, qapp)
    try:
        page.cat_combo.setCurrentIndex(page.cat_combo.findText("全部"))
        qapp.processEvents()
        page.list_w.setCurrentRow(2)
        qapp.processEvents()
        keep = page._current_text()
        assert keep

        page._toggle_current_favorite()
        qapp.processEvents()

        assert page._current_text() == keep, (
            "刷新列表后选中项丢了——收藏按钮会因此变成禁用。")
        assert page.fav_btn.isEnabled(), "收藏按钮不该在选中项仍存在时禁用"
    finally:
        page.close()


def test_favorites_category_reflects_data(tmp_path, qapp):
    """「⭐ 收藏」分类只列收藏的条目，数量与数据一致。"""
    page, st = _make_page(tmp_path, qapp)
    try:
        page.cat_combo.setCurrentIndex(page.cat_combo.findText("全部"))
        qapp.processEvents()
        for row in (0, 1, 2):
            page.list_w.setCurrentRow(row)
            qapp.processEvents()
            page._toggle_current_favorite()
            qapp.processEvents()

        page.cat_combo.setCurrentIndex(page.cat_combo.findText("⭐ 收藏"))
        qapp.processEvents()
        assert page.list_w.count() == len(st.favorites), (
            "收藏分类条数(%d)与数据(%d)不一致"
            % (page.list_w.count(), len(st.favorites)))
    finally:
        page.close()


def test_double_click_in_favorites_removes(tmp_path, qapp):
    """在收藏分类里双击 = 取消收藏（而不是上屏）。"""
    page, st = _make_page(tmp_path, qapp)
    try:
        page.cat_combo.setCurrentIndex(page.cat_combo.findText("全部"))
        qapp.processEvents()
        page.list_w.setCurrentRow(0)
        qapp.processEvents()
        text = page._current_text()
        page._toggle_current_favorite()
        qapp.processEvents()
        assert st.is_favorite(text)

        page.cat_combo.setCurrentIndex(page.cat_combo.findText("⭐ 收藏"))
        qapp.processEvents()
        page.list_w.setCurrentRow(0)
        qapp.processEvents()
        page._on_double_click(page.list_w.item(0))
        qapp.processEvents()
        assert not st.is_favorite(text), "收藏分类里双击没有取消收藏"
    finally:
        page.close()


def test_toggle_favorite_returns_state(tmp_path):
    """`toggle_favorite()` 必须返回切换后的状态。

    界面要靠这个返回值决定按钮文字；返回 None 的话调用方只能再查
    一次 `is_favorite()`，多一次判断就多一个可能漏的地方。
    """
    from core.user_state import UserState

    d = str(tmp_path / "s")
    os.makedirs(d, exist_ok=True)
    st = UserState(path=os.path.join(d, "state.json"))
    st.favorites = []

    # 用一个库里存在的颜文字（_accepts 会校验）
    text = "(＾▽＾)"
    assert st.toggle_favorite(text) is True
    assert st.is_favorite(text)
    assert st.toggle_favorite(text) is False
    assert not st.is_favorite(text)


def test_page_refreshes_on_external_favorite(tmp_path, qapp):
    """别处改了收藏，库页要跟着刷新。

    收藏可能在候选条右键、剪贴板提取、导入备份等地方被改。
    """
    page, st = _make_page(tmp_path, qapp)
    try:
        page.cat_combo.setCurrentIndex(page.cat_combo.findText("⭐ 收藏"))
        qapp.processEvents()
        before = page.list_w.count()

        text = "(◕‿◕)"
        st.favorites.insert(0, text)
        st.changed.emit()
        qapp.processEvents()

        assert page.list_w.count() == before + 1, (
            "外部改了收藏，库页没有刷新——用户会看到过期的列表。")
    finally:
        page.close()


def test_page_without_state_has_no_favorites_category(tmp_path, qapp):
    """不传 state 时不显示收藏分类（向后兼容）。

    插件、测试、只关心浏览的场景构造库页时可以不带 state。
    """
    from core.kaomoji_data import KaomojiData
    from ui.pages.library_page import LibraryPage

    page = LibraryPage(KaomojiData())
    try:
        cats = [page.cat_combo.itemText(i)
                for i in range(page.cat_combo.count())]
        assert "⭐ 收藏" not in cats
        assert not page.fav_btn.isVisible()
    finally:
        page.close()
