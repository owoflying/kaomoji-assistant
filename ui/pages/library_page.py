"""颜文字库页：按分类浏览内置颜文字，点击即可上屏。

## 「 ⭐ 收藏 」是这里的第一个分类

收藏功能的数据层（`UserState.favorites` / `toggle_favorite`）一直都在，
但**从来没接上界面**——用户能收藏，却没有任何地方能看到收藏了什么。

现在把它做成库页分类列表的第一项（排在「全部」之后）：

    ⭐ 收藏   ← 用户标星的
    全部
    开心
    ...

## 收藏怎么操作

* **右键**任意条目 → 「收藏 / 取消收藏」
* 在「收藏」分类里**双击**取消收藏（顺手，不会误删库里的条目）
* 列表里收藏过的条目，文字前会有一个 ⭐ 标记

收藏只记文本，不引用库里的对象——所以即使某个颜文字后来从库里
删了，收藏里仍然留着，用户不会莫名丢东西。
"""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QListWidget, QListWidgetItem, QPushButton, QWidget,
)

from ui.fluent_combobox import FluentComboBox
from ui.pages._scaffold import (
    card, card_layout, page_layout, page_title,
)
from ui.win11_theme import kaomoji_font

_ALL_CATEGORIES = "全部"
#: 收藏分类的显示名（带星标，让它在列表里一眼可辨）
_FAVORITES = "⭐ 收藏"


class LibraryPage(QWidget):
    selected = Signal(str)

    def __init__(self, data, theme=None, parent=None, state=None):
        """库页。

        :param state: `UserState` 实例；传了才有收藏功能。
            不传时页面上不出现「⭐ 收藏」分类（保持向后兼容，
            例如测试或插件构造时只关心浏览）。
        """
        super().__init__(parent)
        self.data = data
        self._theme = theme
        self._state = state
        self._init_ui()
        self._refresh_list()
        # 收藏可能在别处被改动（候选条右键、剪贴板提取、导入备份…），
        # 这里跟着刷新，避免"我在别处收藏了，回来列表里没有"。
        if state is not None:
            try:
                state.changed.connect(self._on_state_changed)
            except Exception:
                pass

    def _on_state_changed(self):
        """用户状态变化（收藏/最近）后刷新列表。"""
        try:
            self._refresh_list()
        except Exception:
            pass

    # ------------------------------------------------------------ 构建
    def _init_ui(self):
        root = page_layout(self)
        root.addWidget(page_title("颜文字库"))

        # 分类选择卡片
        cat_card = card()
        cat_root = card_layout(cat_card, horizontal=True)
        cat_root.addWidget(QLabel("分类"))
        self.cat_combo = FluentComboBox(self._theme)
        self.cat_combo.setMinimumWidth(180)
        self._fill_categories()
        self.cat_combo.currentTextChanged.connect(self._refresh_list)
        cat_root.addWidget(self.cat_combo, 1)
        root.addWidget(cat_card)

        # 列表卡片
        list_card = card()
        list_root = card_layout(list_card, margins=(12, 12, 12, 12), spacing=8)
        self.list_w = QListWidget()
        self.list_w.setFont(kaomoji_font(14))
        self.list_w.itemDoubleClicked.connect(self._on_double_click)
        # 右键菜单：收藏 / 取消收藏
        self.list_w.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_w.customContextMenuRequested.connect(self._on_context_menu)
        list_root.addWidget(self.list_w, 1)

        op_row = QHBoxLayout()
        self.copy_btn = QPushButton("选中上屏")
        self.copy_btn.clicked.connect(self._choose)
        op_row.addWidget(self.copy_btn)

        # 收藏按钮：选中哪条就切换哪条的收藏状态
        self.fav_btn = QPushButton("收藏")
        self.fav_btn.clicked.connect(self._toggle_current_favorite)
        self.fav_btn.setVisible(self._has_favorites())
        op_row.addWidget(self.fav_btn)

        op_row.addStretch(1)
        self.count_label = QLabel("")
        self.count_label.setObjectName("Caption")
        op_row.addWidget(self.count_label)
        list_root.addLayout(op_row)

        root.addWidget(list_card, 1)

    # ------------------------------------------------------------ 数据
    def _has_favorites(self):
        """当前是否具备收藏能力（有 state 实例）。"""
        return self._state is not None

    def _favorites(self):
        if self._state is None:
            return []
        try:
            return list(self._state.favorites)
        except Exception:
            return []

    def _is_fav(self, text):
        if self._state is None:
            return False
        try:
            return self._state.is_favorite(text)
        except Exception:
            return False

    def _fill_categories(self):
        """重建分类项：收藏（有 state 时）→ 全部 → 各分类。"""
        self.cat_combo.clear()
        if self._has_favorites():
            self.cat_combo.addItem(_FAVORITES)
        self.cat_combo.addItem(_ALL_CATEGORIES)
        self.cat_combo.addItems(self.data.get_category_names())

    def set_theme(self, theme):
        self._theme = theme
        if getattr(self, "cat_combo", None) is not None:
            self.cat_combo.set_theme(theme)

    def reload_categories(self):
        """重建分类下拉（插件启用/停用后分类集合可能变化），尽量保留当前选择。"""
        if getattr(self, "cat_combo", None) is None:
            return
        current = self.cat_combo.currentText()
        self.cat_combo.blockSignals(True)
        self._fill_categories()
        idx = self.cat_combo.findText(current)
        self.cat_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.cat_combo.blockSignals(False)
        self._refresh_list()

    # ------------------------------------------------------------ 列表
    def _items_for_current_category(self):
        """当前分类下要显示的条目。"""
        cat = self.cat_combo.currentText()
        if cat == _FAVORITES:
            return self._favorites()
        return self.data.get_items(None if cat == _ALL_CATEGORIES else cat)

    def _refresh_list(self):
        """重建列表。

        ## ⚠ 必须保住"当前选中项"

        `list_w.clear()` 会把选中状态一起清掉。而收藏/取消收藏之后
        我们马上要重建列表——如果不恢复选中，就会出现：

            选中 (＾▽＾) → 点收藏 → 列表刷新 → 当前项变成 None
            → 收藏按钮不知道该显示"收藏"还是"取消收藏"
            → 用户想再点一下取消，按钮却是灰的

        所以这里先记下原来选中的文本，重建后再按文本选回去。
        """
        keep = self._current_text()
        items = self._items_for_current_category()
        self.list_w.clear()
        for kao in items:
            # 收藏过的条目加个星标，非收藏分类里也一眼看得出
            label = ("⭐ " + kao) if self._is_fav(kao) else kao
            item = QListWidgetItem(label)
            # UserRole 存**原始文本**，显示文本带星标只用于展示
            item.setData(Qt.UserRole, kao)
            self.list_w.addItem(item)

        # 恢复选中（按原始文本找，不受星标前缀影响）
        if keep is not None:
            for i in range(self.list_w.count()):
                if self.list_w.item(i).data(Qt.UserRole) == keep:
                    self.list_w.setCurrentRow(i)
                    break

        self.count_label.setText("共 %d 条" % len(items))
        self._sync_fav_button()

    def _current_text(self):
        """当前选中条目的原始颜文字（去掉星标）。"""
        item = self.list_w.currentItem()
        if item is None:
            return None
        return item.data(Qt.UserRole)

    def _sync_fav_button(self):
        """按当前选中项更新收藏按钮的文字。"""
        btn = getattr(self, "fav_btn", None)
        if btn is None or not self._has_favorites():
            return
        text = self._current_text()
        if text is None:
            btn.setText("收藏")
            btn.setEnabled(False)
            return
        btn.setEnabled(True)
        btn.setText("取消收藏" if self._is_fav(text) else "收藏")

    # ------------------------------------------------------------ 交互
    def _choose(self):
        text = self._current_text()
        if text is None:
            return
        self.selected.emit(text)

    def _toggle_current_favorite(self):
        text = self._current_text()
        if text is None:
            return
        self._toggle_favorite(text)

    def _toggle_favorite(self, text):
        """切换某条的收藏状态并刷新列表。"""
        if self._state is None:
            return
        try:
            self._state.toggle_favorite(text)
        except Exception:
            return
        self._refresh_list()

    def _on_double_click(self, _item):
        """双击：在「收藏」分类里 = 取消收藏，其它分类 = 直接上屏。

        在收藏列表里双击取消、而不是上屏，是因为"进收藏列表"通常就是
        为了整理——想上屏的话右键菜单和按钮都有。
        """
        if self.cat_combo.currentText() == _FAVORITES:
            text = self._current_text()
            if text is not None:
                self._toggle_favorite(text)
            return
        self._choose()

    def _on_context_menu(self, pos):
        """右键菜单：收藏 / 取消收藏。"""
        if not self._has_favorites():
            return
        item = self.list_w.itemAt(pos)
        if item is None:
            return
        from PySide6.QtWidgets import QMenu

        text = item.data(Qt.UserRole)
        menu = QMenu(self)
        act = menu.addAction("取消收藏" if self._is_fav(text) else "收藏")
        chosen = menu.exec(self.list_w.mapToGlobal(pos))
        if chosen is act:
            self._toggle_favorite(text)
