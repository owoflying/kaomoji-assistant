"""导入 / 导出的内容选择对话框：看清楚要动哪些数据，再逐项勾选。

## 为什么需要这个对话框

原来的「数据迁移」只有两个按钮：导出全部、从备份导入全部。

    · 用户看不到**具体会带上什么**——只有一句"设置、外观、AI 训练数据…"
      的笼统描述，和导入时一个按分类聚合的摘要
    · 一个也挑不了——想只迁移自定义颜文字，只能把整套 AI 训练权重、
      背景图、插件配置一起带过去
    · 反过来，导入别人的备份时没法避开"AI 训练数据"这类**因人而异**的东西
      （它带着备份主人的用词习惯，换个人用反而更不准）

这个对话框把"动哪些数据"变成一个可以逐项确认的清单：

    每一行 = 一个分类（设置 / 外观 / AI 训练数据 / 使用记录 / 自定义内容 / 插件设置）
    每行显示 = 文件数 + 体积 + 具体文件名 + "这是什么" + "勾上会怎样"
    顶部 = 全选 / 全不选 / 反选
    底部 = 「共 N 项，X MB」实时汇总 + 主按钮（禁用条件与原因）

## 两个方向共用同一套界面

导出和导入的取舍逻辑是对称的：导出是"从本机挑几类打进包"，
导入是"从包里挑几类写进本机"。所以两边用同一个对话框，
只是数据源（本机 vs 备份包）和按钮文案不同。

这样做还有个好处：**用户看到的分类描述是完全一致的**，
不会出现"导出时叫 AI 训练数据、导入时叫学习数据"这种错位。

## 关于禁用

没有任何一项可选时主按钮禁用，并且**把原因写在按钮旁边**。
以前这类对话框的常见毛病是按钮灰着但不说为什么，用户只能一个个试。
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QFrame, QHBoxLayout, QLabel,
    QPushButton, QScrollArea, QVBoxLayout, QWidget,
)

from core import backup


class BackupSelectDialog(QDialog):
    """选择要导出/导入的分类。

    :param info:      `{分类id: {"count": n, "size": bytes, "files": [...]}}`
    :param mode:      "export" 或 "import"，只影响文案
    :param preselected: 初始勾选的分类（None = 本机有数据的全选）
    :param context:   顶部的一句上下文（如备份创建时间 / 本机数据目录）
    :param theme:     Theme 对象；None 时自己去取
    """

    def __init__(self, info, mode="export", preselected=None, context="",
                 theme=None, parent=None, on_items_changed=None):
        super().__init__(parent)
        self._info = info or {}
        self._mode = mode
        self._boxes = {}
        self._on_items_changed = on_items_changed
        self.setWindowTitle("选择要导出的内容" if mode == "export"
                            else "选择要导入的内容")
        self.setMinimumWidth(560)
        self.setModal(True)

        if theme is None:
            try:
                from ui.window_material_mixin import surface_theme

                theme, _p = surface_theme("dialog")
            except Exception:
                theme = None
        self._theme = theme
        if theme is not None:
            try:
                self.setStyleSheet(theme.style_sheet())
            except Exception:
                pass

        self._build(context, preselected)

    # ------------------------------------------------------------ 构建
    def _build(self, context, preselected):
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)

        intro = QLabel(
            "选择要包含的内容。取消勾选的项**不会被读取，也不会被写入**。"
            if self._mode == "export" else
            "选择要还原的内容。未勾选的项**不会改动本机现有数据**。")
        intro.setObjectName("Caption")
        intro.setWordWrap(True)
        root.addWidget(intro)

        if context:
            ctx = QLabel(context)
            ctx.setObjectName("Caption")
            ctx.setWordWrap(True)
            root.addWidget(ctx)

        # ---- 顶部操作条 ----
        bar = QHBoxLayout()
        bar.setSpacing(8)
        for text, fn in (("全选", lambda: self._set_all(True)),
                         ("全不选", lambda: self._set_all(False)),
                         ("反选", self._invert)):
            b = QPushButton(text)
            b.setMinimumHeight(28)
            b.clicked.connect(fn)
            bar.addWidget(b)
        bar.addStretch(1)
        root.addLayout(bar)

        # ---- 分类清单（可滚动）----
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setMinimumHeight(300)

        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 6, 0)
        body_lay.setSpacing(6)

        has_any = False
        for cat in backup.CATEGORY_ORDER:
            item = self._info.get(cat) or {}
            # ⚠ 不因为 count==0 就把整行砍掉。
            #
            # 砍掉的后果是"用户看不见这类选项"，于是他不知道自己没导的
            # 是「压根没有」还是「被跳过了」——后者会让人以为工具漏做了事。
            # 现在照常渲染，只是勾选框禁用并标注「（无数据）」。
            body_lay.addWidget(self._make_row(cat, item, preselected))
            has_any = True

            # 插件本体：在分类卡片下面展开**逐个插件**的勾选
            if cat == "plugin_bodies" and item.get("plugins"):
                body_lay.addWidget(self._make_plugin_panel(item["plugins"]))

        if not has_any:
            empty = QLabel("这里还没有可迁移的数据。")
            empty.setObjectName("Caption")
            empty.setAlignment(Qt.AlignCenter)
            body_lay.addWidget(empty)
        body_lay.addStretch(1)
        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        # ---- 底部汇总 + 按钮 ----
        self._summary = QLabel("")
        self._summary.setObjectName("Caption")
        self._summary.setWordWrap(True)
        root.addWidget(self._summary)

        self._buttons = QDialogButtonBox()
        ok_text = "导出…" if self._mode == "export" else "导入"
        self._ok_btn = self._buttons.addButton(ok_text, QDialogButtonBox.AcceptRole)
        self._buttons.addButton("取消", QDialogButtonBox.RejectRole)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        root.addWidget(self._buttons)

        self._refresh_summary()

    def _make_row(self, cat, item, preselected):
        """一个分类一行：勾选框 + 名称 + 数量 + 说明。"""
        card = QFrame()
        card.setObjectName("Card")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(4)

        info = backup.CATEGORY_INFO.get(cat) or {}
        count = int(item.get("count") or 0)
        size = int(item.get("size") or 0)

        head = QHBoxLayout()
        head.setSpacing(8)

        box = QCheckBox(info.get("title") or backup.category_label(cat))
        box.setObjectName("BodyText")
        if count > 0:
            if preselected is None:
                box.setChecked(True)
            else:
                box.setChecked(cat in preselected)
        else:
            # 本机/包里没有这类数据：仍然显示（让用户知道"这类是空的"），
            # 但禁用，避免勾了之后导出报错。
            box.setChecked(False)
            box.setEnabled(False)
            box.setText(box.text() + "（无数据）")
        box.toggled.connect(lambda *_a: self._refresh_summary())
        head.addWidget(box)
        head.addStretch(1)

        stat = QLabel("%d 个文件 · %s" % (count, backup.human_size(size))
                      if count else "无")
        stat.setObjectName("Caption")
        head.addWidget(stat)
        lay.addLayout(head)

        detail = info.get("detail")
        if detail:
            d = QLabel(detail)
            d.setObjectName("Caption")
            d.setWordWrap(True)
            lay.addWidget(d)

        effect = info.get("effect")
        if effect:
            e = QLabel("→ " + effect)
            e.setObjectName("Caption")
            e.setWordWrap(True)
            lay.addWidget(e)

        files = item.get("files") or []
        if files:
            shown = files[:4]
            text = "、".join(shown)
            if len(files) > len(shown):
                text += " …等 %d 个" % len(files)
            f = QLabel(text)
            f.setObjectName("Caption")
            f.setWordWrap(True)
            f.setToolTip("\n".join(files))
            lay.addWidget(f)

        self._boxes[cat] = box
        return card

    def _make_plugin_panel(self, plugins):
        """「插件本体」卡片下的逐插件清单。

        ## 为什么需要这一层

        只有一个「插件本体」勾选框时，用户只能全带或全不带。
        但真实场景里经常是"带走我自己写的两个，别把示例插件也搬过去"，
        或者反过来："那些示例我本机有，不用重复装"。

        所以展开到插件粒度：每个插件一行，显示名称、版本、文件数、体积。

        ## 与上级勾选框的联动

        父级勾选 = 全选/全不选这些插件；但**单独取消某个插件不会**
        取消父级（否则用户取消一个子项就等于放弃了整个分类，
        与他的意图相反）。父级的勾选状态由"是否还有子项被选中"驱动。
        """
        self._plugin_boxes = {}

        panel = QFrame()
        panel.setObjectName("Card")
        lay = QVBoxLayout(panel)
        lay.setContentsMargins(28, 6, 12, 10)   # 左缩进，体现从属关系
        lay.setSpacing(2)

        # 顶部一行小操作
        row = QHBoxLayout()
        tip = QLabel("包含哪些插件：")
        tip.setObjectName("Caption")
        row.addWidget(tip)
        row.addStretch(1)
        for text, fn in (("全选", lambda: self._set_all_plugins(True)),
                         ("全不选", lambda: self._set_all_plugins(False))):
            b = QPushButton(text)
            b.setMinimumHeight(24)
            b.setMaximumHeight(24)
            b.clicked.connect(fn)
            row.addWidget(b)
        lay.addLayout(row)

        for p in plugins:
            pid = str(p.get("id") or "")
            if not pid:
                continue
            name = str(p.get("name") or pid)
            ver = str(p.get("version") or "")
            n = int(p.get("count") or p.get("files_count") or 0)
            if not n:
                files = p.get("files") or []
                n = len(files) if isinstance(files, list) else 0
            size = int(p.get("size") or 0)

            label = name
            if ver:
                label += "  v%s" % ver
            if pid != name:
                label += "  （%s）" % pid

            box = QCheckBox(label)
            box.setObjectName("Caption")
            box.setChecked(True)
            box.setToolTip("%s\n%d 个文件 · %s\nid: %s"
                           % (name, n, backup.human_size(size), pid))
            box.toggled.connect(lambda *_a: self._refresh_summary())
            lay.addWidget(box)

            stat = QLabel("    %d 个文件 · %s" % (n, backup.human_size(size)))
            stat.setObjectName("Caption")
            lay.addWidget(stat)

            self._plugin_boxes[pid] = box

        # 父级状态跟着子项走
        self._sync_parent_from_plugins()
        return panel

    def _set_all_plugins(self, checked):
        for box in getattr(self, "_plugin_boxes", {}).values():
            box.setChecked(bool(checked))

    def _sync_parent_from_plugins(self):
        """让「插件本体」的勾选框反映子项状态（只改勾选态，不覆盖用户意图）。"""
        boxes = getattr(self, "_plugin_boxes", None)
        parent = self._boxes.get("plugin_bodies")
        if not boxes or parent is None or not parent.isEnabled():
            return
        any_on = any(b.isChecked() for b in boxes.values())
        all_on = all(b.isChecked() for b in boxes.values())
        if not any_on:
            parent.setChecked(False)
        elif all_on:
            parent.setChecked(True)
        else:
            # 半选：Qt 的 QCheckBox 支持 PartiallyChecked，
            # 但父框 isChecked() 在 part 态下是 False，会误判成"没选"。
            # 这里保持勾上（表示"这一类要参与"），由 selected_plugins 精确列出。
            parent.setChecked(True)

    # ------------------------------------------------------------ 状态
    def _set_all(self, checked):
        for box in self._boxes.values():
            if box.isEnabled():
                box.setChecked(bool(checked))
        self._set_all_plugins(bool(checked))

    def _invert(self):
        for box in self._boxes.values():
            if box.isEnabled():
                box.setChecked(not box.isChecked())
        boxes = getattr(self, "_plugin_boxes", {})
        for box in boxes.values():
            box.setChecked(not box.isChecked())
        self._sync_parent_from_plugins()

    def selected_categories(self):
        """勾选且**有数据**的分类（有序）。"""
        out = []
        for cat in backup.CATEGORY_ORDER:
            box = self._boxes.get(cat)
            if box is None or not box.isChecked() or not box.isEnabled():
                continue
            out.append(cat)
        return out

    def selected_plugins(self):
        """勾选的插件 id 列表。

        :return: None 表示"不筛插件"（插件本体没选，或没有插件信息）；
                 列表表示只要这些插件（可能是空列表 = 用户全不选）。
        """
        if "plugin_bodies" not in self.selected_categories():
            return None
        boxes = getattr(self, "_plugin_boxes", None)
        if not boxes:
            return None
        return [pid for pid, box in boxes.items() if box.isChecked()]

    def _refresh_summary(self):
        cats = self.selected_categories()
        count = size = 0
        for cat in cats:
            item = self._info.get(cat) or {}
            count += int(item.get("count") or 0)
            size += int(item.get("size") or 0)

        # 插件本体被部分勾选时，按实际选中的插件重算这一类的文件数与体积
        extra = ""
        if "plugin_bodies" in cats:
            picked = self.selected_plugins()
            boxes = getattr(self, "_plugin_boxes", None)
            if boxes and picked is not None:
                mine = [p for p in (self._info.get("plugin_bodies", {})
                                    .get("plugins") or [])
                        if str(p.get("id")) in picked]
                if mine:
                    whole = self._info.get("plugin_bodies") or {}
                    count -= int(whole.get("count") or 0)
                    size -= int(whole.get("size") or 0)
                    for p in mine:
                        count += int(len(p.get("files") or [])
                                     or p.get("files_count") or 0)
                        size += int(p.get("size") or 0)
                    extra = "，其中插件本体选了 %d 个" % len(mine)
                elif not mine:
                    # 一个插件都没选 → 等于没选「插件本体」
                    cats = [c for c in cats if c != "plugin_bodies"]

        if not cats:
            self._summary.setText(
                "没有勾选任何内容 — 请至少选择一项。")
            self._ok_btn.setEnabled(False)
        else:
            names = "、".join(backup.category_label(c) for c in cats)
            self._summary.setText(
                "已选 %d 类（%s）：共 %d 个文件，%s%s"
                % (len(cats), names, count, backup.human_size(size), extra))
            self._ok_btn.setEnabled(count > 0)

        if callable(self._on_items_changed):
            try:
                self._on_items_changed(cats)
            except Exception:
                pass


class Selection:
    """用户在对话框里选了什么。

    ## 为什么要有这个类型，而不是返回裸元组/None

    早先 `ask_categories()` 返回两种形状：

        取消    → None
        确认    → 分类列表，或 (分类列表, 插件列表)

    调用方于是必须写成 `cats, plugins = ask_categories(...)` 再判 None，
    但只要**先解包后判空**就会炸：

        cats, plugins = ask_categories(...)   # 用户一取消 → TypeError:
        if cats is None:                      # cannot unpack non-iterable
            return                            # NoneType object

    这个坑实际发生过两次（导出、导入各一次），因为"取消"是最常见的操作之一。

    现在统一返回本对象（取消时为 None，但**只有一种形状**），
    调用方 `sel = ask_categories(...)` → `if sel is None: return`，
    取字段用 `sel.categories` / `sel.plugins`，解包错误从根上消失。
    """

    __slots__ = ("categories", "plugins")

    def __init__(self, categories=None, plugins=None):
        #: 选中的分类（有序列表）
        self.categories = list(categories or [])
        #: 选中的插件 id；None 表示"不筛插件"
        self.plugins = plugins

    def __iter__(self):
        # 兼容 `cats, plugins = sel` 的旧写法，避免改一处漏一处
        return iter((self.categories, self.plugins))

    def __len__(self):
        return 2

    def __getitem__(self, i):
        return (self.categories, self.plugins)[i]

    def __repr__(self):
        return "Selection(categories=%r, plugins=%r)" % (
            self.categories, self.plugins)


def ask_categories(info, mode="export", preselected=None, context="",
                   theme=None, parent=None, with_plugins=False):
    """弹出选择框。

    :param with_plugins: 为真时额外询问**选哪些插件**。
    :return: `Selection`；用户取消时返回 **None**（唯一的空值形状）。

    ## 为什么取消返回 None 而不是空 Selection

    「取消」和「一项都没选」是两件事：前者是用户放弃操作（什么都不做），
    后者是按钮本来就禁用、到不了这里。用 None 区分，调用方就不用猜。

    ## 为什么不再返回裸元组

    见 `Selection` 的说明——"有时元组、有时 None" 让调用方必然写出
    `a, b = f()` 这种会在取消时炸的解包。现在只有一种返回形状。
    """
    dlg = BackupSelectDialog(
        info, mode=mode, preselected=preselected,
        context=context, theme=theme, parent=parent)
    if dlg.exec() != QDialog.Accepted:
        return None
    cats = dlg.selected_categories()
    plugins = dlg.selected_plugins() if with_plugins else None
    return Selection(cats, plugins)
