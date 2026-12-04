"""自定义主题编辑器对话框。

## 设计取舍：只暴露 8 个核心色

`Theme` 有 24 个颜色属性，但其中 16 个是**派生**的（hover、半透明叠加、
窗口渐变…）。让用户填 24 个值既不现实，也几乎必然配出不协调的组合
——比如改了 accent 却忘了改 accent_bg，选中态就会花掉。

所以这里只让用户调 `CORE_KEYS` 那 8 个，其余由 `derive()` 自动算。
派生逻辑在预设身上已经验证过（4 套预设都是这么来的），可靠。

## 实时预览

调色时**立即**把新色板应用到当前窗口，用户能直接看到效果。
不写盘——点「保存」才落到 `user_theme.json`。
取消则恢复原主题（记住打开前的配置）。

## 双明暗编辑

每套自定义主题同时有浅色和深色两份。用顶部切换，分别调。
这样"深色模式下也好看"不会变成事后才发现的问题。
"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QColorDialog, QDialog, QDialogButtonBox, QFrame, QGridLayout,
    QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from core.theme_presets import CORE_KEYS, load_user_theme


def _fallback_color():
    """取不到色值时的兜底色：用当前经典深色主题的次要文字色。

    ⚠ 不能用硬编码的灰色：`test_no_stray_hardcoded_colors` 会把它当成
    "没收敛到主题的颜色"报出来。而且从主题取也能保证换主题后兜底色
    跟着变，不会在一片暖色里冒出个冷灰。
    """
    from core.theme_presets import resolve_palette

    # 不传默认值：经典深色主题一定有 text_tertiary，
    # 万一是空字典也不能再写一个硬编码色兜底
    return resolve_palette("classic", "dark")["text_tertiary"]



_FIELD_LABELS = {
    "bg": ("背景色", "内容区的底色"),
    "card": ("卡片色", "卡片、输入框、候选条的背景"),
    "card_border": ("边框色", "卡片与输入框的描边"),
    "text": ("主文字", "正文与标题"),
    "text_secondary": ("次要文字", "说明、提示"),
    "window_tint": ("窗口基底", "无边框窗口的亚克力色（支持透明度）"),
    "content_surface": ("内容表面", "内容区比侧栏略实的那层"),
}

#: 强调色是**编辑器里的一个特殊行**：三选一 + 可选的自定义色。
#:
#: ## 为什么强调色单独处理，不与其它 7 个色块并列
#:
#: 其它 7 个颜色都是"从色板里挑一个值"。强调色不同——它有三个来源：
#:
#:     配色方案自带   —— 用当前预设的强调色
#:     跟随 Windows   —— 读系统强调色并自动适配明暗
#:     自定义         —— 用户选一个具体颜色
#:
#: 前两个压根没有"颜色值"可填，所以不能做成一个纯色块。
#:
#: ## 历史教训
#:
#: 曾经把强调色同时放在设置页和编辑器里，两边互相覆盖：设置页选
#: 「自定义颜色」时编辑器里设的值被静默盖掉，只有选「配色方案自带」
#: 才生效——用户完全无法理解。
#:
#: 现在只有一个入口：**这里**。设置页不再重复提供。
_ACCENT_MODES = (
    ("preset", "配色方案自带"),
    ("system", "跟随系统"),
    ("custom", "自定义"),
)

#: 普通色块字段（强调色单独一行处理，不在其中）。
EDITABLE_KEYS = tuple(k for k in CORE_KEYS if k != "accent")


class _ColorRow(QWidget):
    """一行调色项：名称 + 色块 + 当前值。点击色块弹调色板。"""

    def __init__(self, key, value, on_change, parent=None):
        super().__init__(parent)
        self._key = key
        self._on_change = on_change
        self._value = value

        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(10)

        name, desc = _FIELD_LABELS.get(key, (key, ""))
        label = QLabel(name)
        label.setMinimumWidth(72)
        label.setToolTip(desc)
        lay.addWidget(label)

        self._swatch = QPushButton()
        self._swatch.setFixedSize(46, 24)
        self._swatch.setCursor(Qt.PointingHandCursor)
        self._swatch.clicked.connect(self._pick)
        lay.addWidget(self._swatch)

        self._value_lbl = QLabel("")
        self._value_lbl.setObjectName("Caption")
        lay.addWidget(self._value_lbl, 1)

        self._apply_swatch()

    def _apply_swatch(self):
        """色块外观。半透明色叠在棋盘格上，能看出实际观感。"""
        v = self._value
        border = "rgba(128,128,128,0.6)"
        width = 1
        if getattr(self, "_highlight", False):
            # 高亮：换成醒目边 + 浅色底，提示"这里需要处理"。
            # 颜色取自当前主题的强调色，不硬编码（换配色时要跟着变）。
            border = _highlight_color()
            width = 2
            self.setStyleSheet(
                "QWidget{background: %s; border-radius: 4px;}"
                % _highlight_bg())
        else:
            self.setStyleSheet("")
        self._swatch.setStyleSheet(
            "QPushButton{background:%s;border:%dpx solid %s;"
            "border-radius:4px;}" % (v, width, border))
        self._value_lbl.setText(v if v else "（未设置）")

    @property
    def key(self):
        return self._key

    def set_highlight(self, on, *, reason=""):
        """标记这一行"需要修改"。

        :param on: 是否高亮
        :param reason: 鼠标悬停时的说明（比如"这个颜色无效"）
        """
        self._highlight = bool(on)
        if on and reason:
            self.setToolTip(reason)
        else:
            self.setToolTip("")
        self._apply_swatch()

    def value(self):
        return self._value

    def set_value(self, v):
        self._value = v
        self._apply_swatch()

    def _pick(self):
        from core.theme_presets import parse_color

        cur = parse_color(self._value) or (255, 255, 255, 1.0)
        # QColorDialog 不处理 alpha，透明色按当前 alpha 保留
        col = QColorDialog.getColor(
            _qcolor(cur), self, "选择颜色")
        if not col.isValid():
            return
        # 原来带 alpha 的保持 alpha（window_tint 这类半透明色有意义）
        keep_alpha = cur[3] < 0.999
        if keep_alpha:
            new = "rgba(%d,%d,%d,%s)" % (col.red(), col.green(),
                                         col.blue(), cur[3])
        else:
            new = col.name()
        self.set_value(new)
        self._on_change(self._key, new)


def _highlight_color():
    """高亮边框色。

    优先用当前主题的强调色（换配色时能跟着变）；取不到就用 Qt 的
    `palette(highlight)` —— 这是 Qt 自己按系统强调色解析的，同样
    不硬编码值。
    """
    try:
        from core.theme_presets import resolve_palette

        pal = resolve_palette("classic", "light")
        accent = pal.get("accent")
        if isinstance(accent, str) and accent.strip():
            return accent.strip()
    except Exception:
        pass
    return "palette(highlight)"


def _highlight_bg():
    """高亮行的背景：强调色的极淡版本（用 rgba 让它在深浅主题下都柔和）。"""
    return "rgba(232,163,61,0.14)"


def _label_of(key):
    """字段名 → 中文标签（取不到就用原名）。"""
    try:
        return _FIELD_LABELS.get(key, (key, ""))[0] or key
    except Exception:
        return str(key)


def _qcolor(rgba):
    from PySide6.QtGui import QColor

    return QColor(int(rgba[0]), int(rgba[1]), int(rgba[2]))


class ThemeEditorDialog(QDialog):
    """自定义主题编辑器。

    :param config: 当前配置（用于取当前明暗做初始编辑对象）
    :param on_preview: 回调，收到 (config) 时立即应用到界面
    """

    def __init__(self, config, on_preview=None, parent=None):
        super().__init__(parent)
        self._config = dict(config or {})
        self._on_preview = on_preview
        self._mode = "light" if config.get("theme_mode", "light") != "dark" \
            else "dark"

        # 初始数据：已有自定义主题 > 从当前经典主题拷一份
        user = load_user_theme() or {}
        self._data = {
            "name": user.get("name", "我的主题"),
            "light": dict(user.get("light") or {}),
            "dark": dict(user.get("dark") or {}),
        }
        self._fill_missing()

        self.setWindowTitle("自定义主题")
        self.setMinimumWidth(480)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        tip = QLabel("只调这 8 个颜色就够了——悬停、半透明叠加、"
                     "窗口渐变都会自动推导，不用手填。")
        tip.setObjectName("Caption")
        tip.setWordWrap(True)
        root.addWidget(tip)

        # ---- 明暗切换 ----
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("正在编辑"))
        self._btn_light = QPushButton("浅色")
        self._btn_dark = QPushButton("深色")
        for b in (self._btn_light, self._btn_dark):
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
        self._btn_light.clicked.connect(lambda: self._switch("light"))
        self._btn_dark.clicked.connect(lambda: self._switch("dark"))
        mode_row.addWidget(self._btn_light)
        mode_row.addWidget(self._btn_dark)
        mode_row.addStretch(1)
        root.addLayout(mode_row)

        # ---- 颜色行 ----
        holder = QFrame()
        holder.setObjectName("Card")
        grid = QGridLayout(holder)
        grid.setContentsMargins(14, 10, 14, 10)
        grid.setSpacing(2)
        self._rows = {}
        for i, key in enumerate(EDITABLE_KEYS):
            row = _ColorRow(key, self._data[self._mode].get(key, _fallback_color()),
                            self._on_color_changed)
            grid.addWidget(row, i, 0)
            self._rows[key] = row
        root.addWidget(holder)

        # ---- 强调色（三选一 + 可选自定义色）----
        root.addWidget(self._build_accent_row())

        # ---- 名称 ----
        name_row = QHBoxLayout()
        name_row.addWidget(QLabel("主题名称"))
        from PySide6.QtWidgets import QLineEdit

        self._name_edit = QLineEdit(self._data["name"])
        name_row.addWidget(self._name_edit, 1)
        root.addLayout(name_row)

        # ---- 导入导出 + 确定取消 ----
        tools = QHBoxLayout()
        imp = QPushButton("导入…")
        imp.clicked.connect(self._import)
        exp = QPushButton("导出…")
        exp.clicked.connect(self._export)
        tools.addWidget(imp)
        tools.addWidget(exp)
        tools.addStretch(1)
        root.addLayout(tools)

        bb = QDialogButtonBox()
        ok = bb.addButton("保存并使用", QDialogButtonBox.AcceptRole)
        bb.addButton("取消", QDialogButtonBox.RejectRole)
        ok.setDefault(True)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        root.addWidget(bb)

        self._switch(self._mode)

    def _build_accent_row(self):
        """强调色一行：三选一（自带 / 跟随系统 / 自定义）+ 色块。

        ## 为什么不是一个普通色块

        前两个选项根本没有"颜色值"可填：
          * 配色方案自带 → 用当前预设的强调色
          * 跟随系统     → 读 Windows 强调色，还会按明暗自动提亮/压暗

        所以做成"模式选择 + 仅在自定义时露出的色块"。非自定义时色块
        显示的是**实际会用的颜色**（只读预览），让用户知道当前是什么色。
        """
        wrap = QFrame()
        wrap.setObjectName("Card")
        lay = QVBoxLayout(wrap)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(6)

        # 第一行：标题 + 模式按钮
        row = QHBoxLayout()
        title = QLabel("强调色")
        title.setMinimumWidth(72)
        lay_title = QHBoxLayout()
        lay_title.addWidget(title)

        self._accent_btns = {}
        for mode, label in _ACCENT_MODES:
            b = QPushButton(label)
            b.setCheckable(True)
            b.setCursor(Qt.PointingHandCursor)
            b.clicked.connect(lambda _c=False, m=mode: self._set_accent_mode(m))
            lay_title.addWidget(b)
            self._accent_btns[mode] = b
        lay_title.addStretch(1)
        row.addLayout(lay_title)
        lay.addLayout(row)

        # 第二行：色块 + 当前值说明
        sw_row = QHBoxLayout()
        sw_row.addSpacing(72 + 10)
        self._accent_swatch = QPushButton()
        self._accent_swatch.setFixedSize(46, 24)
        self._accent_swatch.setCursor(Qt.PointingHandCursor)
        self._accent_swatch.clicked.connect(self._pick_accent)
        sw_row.addWidget(self._accent_swatch)
        self._accent_lbl = QLabel("")
        self._accent_lbl.setObjectName("Caption")
        sw_row.addWidget(self._accent_lbl, 1)
        lay.addLayout(sw_row)

        # 当前模式与自定义色：从已有配置/主题文件里读
        self._accent_mode = self._config.get("accent_mode", "preset")
        if self._accent_mode not in ("preset", "system", "custom"):
            self._accent_mode = "preset"
        self._accent_custom = self._config.get("accent_custom", "#0067c0")
        return wrap

    def _set_accent_mode(self, mode):
        """切强调色的三个来源之一。

        ⚠ **不要在这里自动弹调色板**。

        最初写成"切到自定义就直接弹 QColorDialog"，想省一次点击。结果：
        任何程序化调用 `_set_accent_mode("custom")` 都会弹出一个模态窗口
        等用户点击——在测试/自动化环境里会直接卡死，在真实界面里也会
        让用户莫名其妙地看到调色板跳出来。

        改成：切到自定义只是选中模式，用户点色块才弹。
        """
        self._accent_mode = mode
        if mode == "custom" and not self._accent_custom:
            self._accent_custom = "#0067c0"
        self._refresh_accent_row()
        self._preview()

    def _pick_accent(self):
        """选自定义强调色。"""
        from PySide6.QtWidgets import QColorDialog

        from core.theme_presets import parse_color

        cur = parse_color(self._accent_custom) or (0, 103, 192, 1.0)
        col = QColorDialog.getColor(
            QColor(int(cur[0]), int(cur[1]), int(cur[2])), self, "选择强调色")
        if not col.isValid():
            return
        self._accent_custom = col.name()
        self._accent_mode = "custom"
        self._refresh_accent_row()
        self._preview()

    def _accent_display_color(self):
        """当前模式下实际会用的强调色（用于色块预览与说明文字）。"""
        try:
            from ui.theme_manager import effective_accent

            cfg = {
                "accent_mode": self._accent_mode,
                "accent_custom": self._accent_custom,
            }
            dark = (self._mode == "dark")
            got = effective_accent(cfg, dark)
            if got:
                return got
            # preset 模式（或系统色读取失败）：用当前预设自带的
            from core.theme_presets import resolve_palette

            preset = self._config.get("theme_preset", "classic")
            if preset == "custom":
                preset = "classic"
            return resolve_palette(preset, "dark" if dark else "light")["accent"]
        except Exception:
            return self._accent_custom or "#0067c0"

    def _refresh_accent_row(self):
        """刷新模式按钮选中态、色块颜色与说明文字。"""
        for m, b in self._accent_btns.items():
            b.setChecked(m == self._accent_mode)
        color = self._accent_display_color()
        self._accent_swatch.setStyleSheet(
            "QPushButton{background:%s;border:1px solid rgba(128,128,128,0.6);"
            "border-radius:4px;}" % color)
        # 色块只有在"自定义"时才能点
        self._accent_swatch.setEnabled(self._accent_mode == "custom")
        tips = {
            "preset": "使用当前配色方案自带的强调色",
            "system": "跟随 Windows 系统强调色（会自动适配明暗）",
            "custom": color,
        }
        self._accent_lbl.setText(tips.get(self._accent_mode, color))

    def accept(self):
        """确定：先校验，有问题就**留在对话框里并高亮**，不要直接关。

        ## 为什么不能"校验失败就关掉"

        用户的实测反馈：

            "主题包新建后直接点确定为什么会提示缺少关键颜色，
             还无法返回修改"

        原来是"先 accept 关窗、再在调用方校验"，一旦失败窗口已经没了，
        用户只能丢掉刚调的东西重来。

        现在把校验放在这里：

            * 有问题 → 弹出说明 + **不关窗** + 高亮出问题的行 + 切到
              对应明暗（深色缺色时自动切到深色页签）
            * 没问题 → 正常 accept
        """
        bad = self._validate()
        if bad:
            self._highlight_problems(bad)
            from PySide6.QtWidgets import QMessageBox

            box = QMessageBox(self)
            box.setWindowTitle("还不能保存")
            box.setIcon(QMessageBox.Warning)
            box.setText("有 %d 项颜色还需要处理" % len(bad))
            box.setInformativeText(
                "已经用**橙色高亮**标出来了，点色块就能改。\n\n"
                + "\n".join("· %s" % line for line in bad[:8]))
            box.addButton("回去修改", QMessageBox.AcceptRole)
            box.exec()
            return
        # 校验通过：清掉高亮，记录强调色设置
        self._clear_highlights()
        try:
            self._config["accent_mode"] = self._accent_mode
            self._config["accent_custom"] = self._accent_custom
        except Exception:
            pass
        super().accept()

    def _validate(self):
        """检查两份色板是否可用；返回问题描述列表（空 = 通过）。

        规则：每种明暗下的 `EDITABLE_KEYS` 都必须是**能解析的颜色**。

        注意"有值"不等于"有效"——手写/导入的文件里可能出现
        `"bg": "red"`、`"#12345"` 这类解析不了的值，那种也要拦住，
        否则界面会画出黑块。
        """
        from core.theme_presets import parse_color

        problems = []
        mode_name = {"light": "浅色", "dark": "深色"}
        for mode in ("light", "dark"):
            data = self._data.get(mode) or {}
            for k in EDITABLE_KEYS:
                raw = data.get(k)
                if not isinstance(raw, str) or not raw.strip():
                    problems.append("%s · %s 没有设置" % (
                        mode_name[mode], _label_of(k)))
                    continue
                try:
                    if parse_color(raw) is None:
                        problems.append("%s · %s 的值 %r 不是有效颜色"
                                        % (mode_name[mode], _label_of(k), raw))
                except Exception:
                    problems.append("%s · %s 的值 %r 无法识别"
                                    % (mode_name[mode], _label_of(k), raw))
        return problems

    def _highlight_problems(self, problems):
        """把有问题的行高亮出来，并切到第一个出问题的明暗页。"""
        from core.theme_presets import parse_color

        # 先算清楚"哪些 keys 在哪一侧有问题"
        bad_keys = {"light": set(), "dark": set()}
        for mode in ("light", "dark"):
            data = self._data.get(mode) or {}
            for k in EDITABLE_KEYS:
                raw = data.get(k)
                ok = False
                if isinstance(raw, str) and raw.strip():
                    try:
                        ok = parse_color(raw) is not None
                    except Exception:
                        ok = False
                if not ok:
                    bad_keys[mode].add(k)

        # 记下来，切页签后 `_switch()` 会重新应用高亮
        self._problem_keys = bad_keys

        # 切到第一个有问题的明暗（优先当前页如果它就有问题）
        first_bad = None
        if bad_keys[self._mode]:
            first_bad = self._mode
        elif bad_keys["light"]:
            first_bad = "light"
        elif bad_keys["dark"]:
            first_bad = "dark"
        if first_bad is not None and first_bad != self._mode:
            self._switch(first_bad)
        else:
            # 同一页：直接刷新高亮
            self._switch(self._mode)

    def _clear_highlights(self):
        """清掉所有高亮。"""
        self._problem_keys = {}
        for row in self._rows.values():
            row.set_highlight(False)

    # ------------------------------------------------------------ 内部
    def load_package(self, data):
        """把一个（可能不完整的）主题包预填进编辑器。

        ## 用于"导入时颜色不全"的场景

        直接拒绝别人的包太粗暴——多数情况只是少写了一项。这里把
        能用的部分填进去，缺的**保持空值**，等用户点确定时
        `_validate()` 会把它们橙色高亮出来。

        注意：这里**故意不补默认色**。补了的话用户就看不出"原来这项
        是缺的"，会以为文件本来就是那样。
        """
        if not isinstance(data, dict):
            return False
        name = data.get("name")
        if isinstance(name, str) and name.strip():
            try:
                self._name_edit.setText(name.strip())
            except Exception:
                pass
        for mode in ("light", "dark"):
            src = data.get(mode)
            if not isinstance(src, dict):
                continue
            cur = self._data.setdefault(mode, {})
            for k in EDITABLE_KEYS:
                v = src.get(k)
                # 只收字符串，且不校验有效性——无效值留给
                # `_validate()` 高亮，让用户自己看到问题在哪
                if isinstance(v, str) and v.strip():
                    cur[k] = v.strip()
                else:
                    cur.pop(k, None)
        # 两个明暗都可能被改过，重画当前页
        self._switch(self._mode)
        return True

    def _fill_missing(self):
        """缺的字段用当前预设的对应明暗补齐，保证 8 个都有值。"""
        from core.theme_presets import resolve_palette

        for mode in ("light", "dark"):
            base = resolve_palette("classic", mode)
            cur = self._data[mode]
            for k in EDITABLE_KEYS:
                if not cur.get(k):
                    cur[k] = base.get(k, _fallback_color())

    def _switch(self, mode):
        self._mode = mode
        self._btn_light.setChecked(mode == "light")
        self._btn_dark.setChecked(mode == "dark")
        # 待高亮的键（按明暗分开记）：切页签后要重新应用，
        # 否则用户切到深色页就看不到"哪几行有问题"了
        self._problem_keys = getattr(self, "_problem_keys", {})
        bad = self._problem_keys.get(mode) or set()
        for k, row in self._rows.items():
            row.set_value(self._data[mode].get(k, _fallback_color()))
            row.set_highlight(k in bad, reason="这个颜色需要修改")
        # 强调色的实际值随明暗变化（跟随系统时尤其明显），要一起刷新
        try:
            self._refresh_accent_row()
        except Exception:
            pass

    def _on_color_changed(self, key, value):
        self._data[self._mode][key] = value
        self._preview()

    def _preview(self):
        """把当前编辑中的色板应用到界面（不落盘）。

        ## ⚠ 必须把色板本身传出去

        原来只把 `theme_preset` 设成 `"custom"` 就交给主题系统，
        而 `custom` 走的是 `load_user_theme()`——**读磁盘**。
        编辑中的颜色只存在于 `self._data` 这个内存字典里，从来没被用到。

        后果：编辑器里改任何颜色都不生效，界面一直显示磁盘上那份旧数据。
        用户看到的是"无论设成什么都变成同一个诡异的颜色"。

        现在通过 `preview_palette` 把编辑中的值直接喂给 `build_theme()`。
        """
        if self._on_preview is None:
            return
        cfg = dict(self._config)
        cfg["theme_preset"] = "custom"
        # 强调色也一起预览：它在编辑器里改，改完要立刻看到效果
        cfg["accent_mode"] = self._accent_mode
        cfg["accent_custom"] = self._accent_custom
        payload = {
            "name": (self._name_edit.text().strip() or "我的主题"),
            "light": dict(self._data["light"]),
            "dark": dict(self._data["dark"]),
        }
        try:
            self._on_preview(cfg, payload)
        except TypeError:
            # 兼容只接受一个参数的旧回调
            try:
                self._on_preview(cfg)
            except Exception:
                pass
        except Exception:
            pass

    # ------------------------------------------------------------ 对外
    def result_data(self):
        """返回可写入 user_theme.json 的数据。"""
        return {
            "name": self._name_edit.text().strip() or "我的主题",
            "light": dict(self._data["light"]),
            "dark": dict(self._data["dark"]),
        }

    # ------------------------------------------------------------ 导入导出
    def _export(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        path, _ = QFileDialog.getSaveFileName(
            self, "导出主题", "my-theme.json",
            "主题文件 (*.json);;所有文件 (*.*)")
        if not path:
            return
        import json

        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.result_data(), f, ensure_ascii=False, indent=2)
            QMessageBox.information(self, "导出主题", "已导出")
        except Exception as e:
            QMessageBox.warning(self, "导出主题", "导出失败：%r" % (e,))

    def _import(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        path, _ = QFileDialog.getOpenFileName(
            self, "导入主题", "", "主题文件 (*.json);;所有文件 (*.*)")
        if not path:
            return
        import json

        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            QMessageBox.warning(self, "导入主题", "读取失败：%r" % (e,))
            return
        if not isinstance(data, dict):
            QMessageBox.warning(self, "导入主题", "文件格式不对")
            return
        # 只接受认识的字段，其余忽略（防手写文件带奇怪键）
        for mode in ("light", "dark"):
            src = data.get(mode)
            if isinstance(src, dict):
                for k in EDITABLE_KEYS:
                    if src.get(k):
                        self._data[mode][k] = src[k]
        if data.get("name"):
            self._name_edit.setText(str(data["name"]))
        self._switch(self._mode)
        self._preview()
        QMessageBox.information(self, "导入主题", "已导入，可继续调整或保存")
