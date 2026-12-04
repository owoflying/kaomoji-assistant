"""外观页：主题、透明度、背景材质的统一入口。

## 为什么要独立成页

原来这些散在「设置」页的「外观」和「背景材质」两个分组里，和热键、
输入、推荐、系统等十几项挤在一起，一屏放不下。加了背景材质之后：

* 用户找不到「面板不透明度」了（被材质那 6 行挤到屏幕外）；
* 外观相关的改动互相冲突（详见 `ui/appearance.py` 的说明）。

现在外观独立成页，结构清晰：

    主题        明暗 / 配色方案 / 编辑自定义主题
    透明度      面板 / 候选条
    背景材质    开关 / 效果 / 强度 / 背景图 / 图片透明度 / 暗化

## 唯一入口

所有读写都走 `AppearanceController`（见 ui/appearance.py），
不直接碰 config。这样"改 A 把 B 带歪"从机制上被杜绝。
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QPushButton, QSlider, QWidget,
)

from ui.fluent_combobox import FluentComboBox
from ui.pages._scaffold import (
    card, card_layout, page_layout, page_title, section_title,
)
from ui.toggle_switch import ToggleSwitch


def _library_entries():
    """主题市场里收藏的主题（按名字排序）。

    读库失败时返回空列表——外观页不该因为主题库损坏而打不开。
    """
    try:
        from core import theme_library as TL

        lib = TL.load_library()
        items = [t for t in lib.get("themes", []) if isinstance(t, dict)]
        items.sort(key=lambda t: str(t.get("name") or ""))
        return items
    except Exception:
        return []


def _resolve_market_preset(preset_id):
    """校验下拉选中的 `theme_preset` 是否可用。

    ## 曾经的弯路：不要在这里写全局色板

    最初版本为了让收藏主题生效，会把它的色板写成**全局**的
    `user_theme.json`。这在独立配置下是灾难：

        给候选条选一套收藏主题
        → 全局 user_theme.json 被覆盖
        → 主窗口和其它界面跟着变（它们本来没要求变）
        → 用户看到"我只改了候选条，怎么全都变了"

    正确做法是让 `resolve_palette()` **认识主题库**（见
    `core/theme_presets._library_preset`），这样：

        * 主配置写 preset = "t-xxx" → 主窗口用它
        * 覆盖层写 preset = "t-yyy" → 只有那个界面用它
        * 互不影响，也不碰全局色板

    所以这里只做一件事：确认这个值有对应主题，免得写个死链。

    :return: 可以写入的值；不可用返回 None
    """
    s = str(preset_id or "")
    if not s:
        return None
    if s == "custom":
        return "custom"
    try:
        from core.theme_presets import load_presets, resolve_palette

        if s in (load_presets() or {}):
            return s               # 内置预设
        pal = resolve_palette(s, "light")
        # 找不到时 resolve_palette 会回退到 classic 并把 preset 改成它
        return s if pal.get("preset") == s else None
    except Exception:
        return s


class AppearancePage(QWidget):
    """外观设置页。

    :param controller: `AppearanceController`（唯一入口）
    :param theme: 当前主题（用于控件配色）
    :param on_apply: 无参回调——外观变了、需要落盘 + 重绘时调用
    """

    #: 页面重建时需要显式清空的控件属性。
    #:
    #: 这些都是"按界面能力决定建不建"的控件。重建时必须置 None——
    #: 否则旧的 Python 引用还挂着，`getattr` 依然能拿到已销毁的控件，
    #: 既让能力判断失效，又会在操作时抛 RuntimeError。
    _DYNAMIC_ATTRS = (
        "_follow_check",
        "theme_combo", "preset_combo", "manage_themes_btn",
        "panel_alpha_slider", "panel_alpha_slider_value",
        "material_check", "material_combo",
        "material_strength_slider", "material_strength_slider_value",
        "material_saturate_slider", "material_saturate_slider_value",
        "material_brightness_slider", "material_brightness_slider_value",
        "material_dim_slider", "material_dim_slider_value",
        "material_image_btn", "material_image_clear",
        "material_image_label",
        "main_crop_btn", "main_crop_reset", "main_crop_label",
    )

    def __init__(self, controller, theme, on_apply=None, parent=None):
        super().__init__(parent)
        self._ctrl = controller
        self._theme = theme
        self._on_apply = on_apply
        self._loading = False
        self._surface_combo = None
        #: 拖动滑块的实时预览回调，由宿主（UnifiedSettingsWindow）注入。
        #:
        #: 语义是"配置的内存值变了，请只让窗口按新参数重绘一次"——
        #: **不落盘、不走 apply_settings**。没注入时拖动就只在松手后生效，
        #: 行为退回旧版，不会出错。
        self._host_refresh = None
        self._build()

    # ------------------------------------------------------------ 构建
    def _build(self):
        """按**表面能力表**渲染界面。

        ## 为什么不一次性把所有控件都建出来再隐藏

        隐藏的控件仍然存在，用户切界面时状态会互相干扰（改过的值残留在
        别的界面上），代码里也要到处判断"这个控件在这个界面该不该用"。
        现在改成：**每个区块按能力决定建不建**，切换界面时重建。

        ## 重建的代价

        控件数量在几十个量级，重建 + 重新布局实测 <15ms，远低于感知阈值。
        而换来的是"界面里出现的每个控件都真的对当前界面有效"——
        这正是之前"候选条也显示裁切选项"这类问题的反面。
        """
        # ⚠ `page_layout()` 返回的是**滚动区里的内容布局**，不是
        # `self.layout()`（那是最外层的滚动区容器）。
        #
        # 之前重建时拿 `self.layout()` 当根布局去清空和追加，于是新控件
        # 被加到滚动区**外层**、没有滚动区的尺寸约束，所有行全被压到
        # 同一点（实测所有控件 y=6、宽 34）——用户看到的就是
        # "按钮全挤在一起"。
        self._root = page_layout(self)
        self._anim_checks = {}
        self._rebuild_body()

    def _rebuild_body(self):
        """按当前表面的能力重建整个页面内容。"""
        # 清空旧内容（用**内容布局**，不是 self.layout()）
        root = getattr(self, "_root", None)
        if root is None:
            self._root = root = page_layout(self)
        while root.count():
            item = root.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

        # ⚠ 必须同时清掉这些**属性引用**。
        #
        # `deleteLater()` 是异步的，而且即使控件被销毁，`self.theme_combo`
        # 这个属性仍然指向那个对象（Python 引用还在）。于是
        # `getattr(self, "theme_combo")` 依然能拿到旧控件，
        # 判断"这个界面有没有该控件"就永远是"有"。
        #
        # 实测就踩到了：切到「对话框」后页面上确实不再显示材质控件，
        # 但 `hasattr` 仍为 True，导致 `_sync_enabled` 去操作已销毁的
        # 控件（RuntimeError），而且能力驱动的判断完全失效。
        for attr in self._DYNAMIC_ATTRS:
            try:
                setattr(self, attr, None)
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")

        from core.surface_spec import (
            ACCENT_FIELDS, CROP_FIELDS, MATERIAL_FIELDS, THEME_FIELDS, spec,
        )

        surface = self._current_surface()
        sp = spec(surface)
        root.addWidget(page_title("外观"))

        # ---- 作用于哪个界面（永远显示，它是页面的主语）----
        root.addWidget(section_title("应用于"))
        c = card()
        lay = card_layout(c)
        self._add_row(lay, "界面", self._surface_row())
        if surface != "main":
            self._add_row(lay, "独立配置", self._follow_check_row())
            self._hint(lay, "打开后，这个界面将有自己的一套设置，"
                            "不再跟随主窗口。关闭则完整沿用主窗口。")
        else:
            self._follow_check = None
            self._hint(lay, "主窗口是其余界面的默认外观来源。"
                            "想让某个界面不一样，在上面选它并打开「独立配置」。")
        if sp.note:
            self._hint(lay, sp.note)
        root.addWidget(c)

        # ---- 主题（所有界面都支持明暗；配色看能力）----
        if sp.supports_any(THEME_FIELDS):
            root.addWidget(section_title("主题"))
            c = card()
            lay = card_layout(c)
            self._add_row(lay, "主题", self._theme_combo())
            self._add_row(lay, "配色方案", self._preset_row())
            if sp.supports_any(ACCENT_FIELDS):
                self._hint(lay, "「自定义」配色可以用右侧的「编辑…」调整颜色；"
                                "强调色也在编辑器里设置。")
            else:
                self._hint(lay, "此界面的强调色跟随主窗口。")
            root.addWidget(c)

        # ---- 透明度 ----
        if sp.supports("panel_alpha"):
            root.addWidget(section_title("透明度"))
            c = card()
            lay = card_layout(c)
            # 标签直接叫「透明度」，不带「面板」二字。
            # 分区标题已经是「透明度」，重复一遍只是啰嗦；
            # 而且这个值作用于整个窗口，叫"面板"反而不准确。
            self._add_row(lay, "透明度", self._panel_alpha_row())
            self._hint(lay, "拉到 100% 完全不透明，"
                            "拉低会透出桌面和背景图。")
            root.addWidget(c)

        # ---- 背景材质 ----
        if sp.supports_any(MATERIAL_FIELDS):
            root.addWidget(section_title("背景材质"))
            c = card()
            lay = card_layout(c)
            self._add_row(lay, "启用背景材质", self._material_toggle())
            into = ""
            if sp.own_image:
                if surface == "main":
                    into = "；可用「选择图片」为主窗口指定背景图，其余界面默认沿用它。"
                else:
                    into = ("；可用「选择图片」为本界面单独指定背景图。"
                            "未开启「独立配置」时沿用主窗口那张，"
                            "开启后本界面只用自己这张（未设置则显示纯色面板）。")
            else:
                into = "；此界面不提供独立背景图，始终沿用主窗口那张。"
            self._hint(lay, "设置了背景图时，面板会自动让位给背景图"
                            "（始终看得见）；没设背景图时显示主题实色面板。"
                            "⚠ 以上都需要「启用背景材质」开着——关掉后"
                            "背景图不会被显示（文件本身不会丢）。"
                            + into)
            self._add_row(lay, "材质效果", self._material_combo())
            self._add_row(lay, "材质强度", self._material_strength_row())
            self._add_row(lay, "玻璃饱和度", self._material_saturate_row())
            self._add_row(lay, "玻璃亮度", self._material_brightness_row())
            if sp.own_image:
                self._add_row(lay, "背景图", self._material_image_row())
            # 「有图但不会显示」的提示：紧跟在背景图那一行下面。
            # 默认隐藏，只在 `_image_inactive_reason()` 有内容时出现。
            lay.addWidget(self._material_hint_row())
            # 裁切只在支持的界面上出现
            if sp.supports_all(CROP_FIELDS):
                self._add_row(lay, "显示图片的一部分", self._main_crop_row())
            self._add_row(lay, "背景暗化/提亮", self._material_dim_row())
            root.addWidget(c)

        # ---- 动画（全局设置，与界面无关，永远显示）----
        root.addWidget(section_title("动画"))
        c = card()
        lay = card_layout(c)
        from core.anim_settings import ANIMATIONS

        for name, key, label, desc in ANIMATIONS:
            chk = self._anim_toggle(name, key)
            self._anim_checks[name] = chk
            self._add_row(lay, label, chk)
        self._add_row(lay, "一键全开/全关", self._anim_all_row())
        self._hint(lay, "关掉只是让动画变成瞬间完成，功能本身不受影响。"
                        "低配机器或远程桌面下全关能降低 CPU 占用。"
                        "（首次启动的欢迎页动画不受这里控制）")
        root.addWidget(c)
        root.addStretch(1)

        # 回填当前值
        self.refresh_from_controller()

    # ---------- 动画开关 ----------
    def _anim_toggle(self, name, key):
        """单个动画开关。"""
        chk = ToggleSwitch(self._theme)
        chk.toggled.connect(lambda v, k=key: self._push_anim(k, v))
        return chk

    def _anim_all_row(self):
        row = QHBoxLayout()
        btn = QPushButton("全部开启")
        btn.clicked.connect(lambda: self._set_all_anims(True))
        row.addWidget(btn)
        btn2 = QPushButton("全部关闭")
        btn2.clicked.connect(lambda: self._set_all_anims(False))
        row.addWidget(btn2)
        row.addStretch(1)
        return row

    def _set_all_anims(self, value):
        """一键开关所有动画。"""
        if self._loading:
            return
        from core.anim_settings import set_all

        cfg = self._ctrl.config()
        set_all(cfg, value)
        self.refresh_from_controller()
        if self._on_apply is not None:
            try:
                self._on_apply(dict(cfg))
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")

    def _push_anim(self, key, value):
        """改一个动画开关。

        ⚠ 动画开关不属于外观主题包，它管的是交互行为，
        所以直接写配置、不走 _push（后者会把未知键丢掉）。
        """
        if self._loading:
            return
        cfg = self._ctrl.config()
        cfg[key] = bool(value)
        if self._on_apply is not None:
            try:
                self._on_apply(dict(cfg))
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")

    # ---------- 界面切换 ----------
    def _surface_row(self):
        """选择当前要编辑哪个界面。"""
        from core.theme_profile import SURFACES

        self._surface_combo = FluentComboBox(self._theme)
        for key, label in SURFACES.items():
            self._surface_combo.addItem(label, key)
        self._surface_combo.setMinimumWidth(150)
        self._surface_combo.currentIndexChanged.connect(
            lambda *_a: self._on_surface_changed())
        return self._surface_combo

    def _follow_check_row(self):
        """是否给当前界面单独配置（关闭 = 沿用主窗口）。"""
        self._follow_check = ToggleSwitch(self._theme)
        self._follow_check.setToolTip(
            "关闭 = 该界面完整沿用主窗口的外观；\n"
            "打开 = 为该界面单独设置。")
        self._follow_check.toggled.connect(self._on_follow_toggled)
        return self._follow_check

    def _current_params(self):
        """当前选中界面**实际生效**的外观参数（主配置 + 该界面覆盖）。

        ⚠ 不要用 `self._ctrl.state()`：controller 只认平铺的旧键，
        而实际生效值是主题包按界面解析出来的。两者在"候选条独立配置"
        时会不一致。
        """
        try:
            from core.theme_profile import resolve

            return resolve(self._ctrl.config(), self._current_surface())
        except Exception:
            return {}

    def _on_surface_changed(self):
        """切换目标界面：**整页重建**。

        不同界面的能力不同（候选条没有裁切、对话框没有材质），
        重建才能保证"看到的每个控件都对当前界面有效"，
        也不用在十几个控件上到处判断"该不该显示"。

        ## ⚠ 必须先把目标界面记下来

        重建会**新建** `_surface_combo`。如果直接把新 combo 的
        `currentData()` 当依据，它此刻还是初始值（main），
        于是"切到候选条"实际又渲染回主窗口——自己把自己覆盖掉。

        实测就踩到了：切到 picker 后 `_current_surface()` 仍是 main，
        给 picker 设的独立配置全写进了主配置。
        """
        if self._loading:
            return
        try:
            target = self._surface_combo.currentData() or "main"
        except Exception:
            target = "main"
        self._pending_surface = target
        self._rebuild_body()
        self._pending_surface = None

    def _current_surface(self):
        """当前选中的界面。

        重建过程中（`_pending_surface` 已设置）优先用它——
        那时 `_surface_combo` 可能还没建好或仍是初始值。
        """
        pend = getattr(self, "_pending_surface", None)
        if pend:
            return pend
        try:
            return self._surface_combo.currentData() or "main"
        except Exception:
            return "main"

    def _on_follow_toggled(self, follow):
        """切「独立配置」：开 = 建一个**空覆盖层**；关 = 删掉覆盖。

        ## ⚠ 为什么不能把当前值全量抄进覆盖层

        上一版是"开独立时把 `resolve()` 的结果全量固化成覆盖层"，
        本意是"此后改动任何一项都由覆盖层接管"。结果是个陷阱：

            开独立 → 覆盖层里 theme_mode 已经是"当前值 dark"
            → 用户把下拉从 dark 改成 dark（看起来是操作了）
            → currentIndexChanged **不触发**（值没变）
            → _push 一次都不执行
            → 用户以为"改了候选条主题"，其实什么都没发生

        更糟的是此时候选条**永远不会刷新**——因为没有任何改动被应用过。

        ## 现在的语义

            覆盖层存在（哪怕是 `{}`）  = 这个界面不再跟随主窗口
            覆盖层里没有的字段         = 仍用主配置的值

        `resolve()` 本来就是"主配置 + 覆盖层"合并，所以空覆盖层
        等价于"刚打开独立、还没改任何东西"，界面显示的就是主配置的值；
        用户改哪一项，哪一项就写进覆盖层。

        这样"开独立"和"改值"是两个独立动作，不会互相吞掉。
        """
        if self._loading:
            return
        from core.theme_profile import clear_override, has_override, set_override

        surface = self._current_surface()
        if surface == "main":
            return
        cfg = self._ctrl.config()
        if follow:
            # 空覆盖层 = "已独立，但还没改过任何值"。
            # 见本方法 docstring：不能把当前值全量抄进去。
            if not has_override(cfg, surface):
                set_override(cfg, surface, {})
        else:
            clear_override(cfg, surface)
        if self._on_apply is not None:
            try:
                self._on_apply(dict(cfg))
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")
        self.refresh_from_controller()

    # ---------- 候选条外观 ----------
    def _main_crop_row(self):
        """主窗口背景图的「只显示一部分」——用可视化裁切对话框。"""
        row = QHBoxLayout()
        self.main_crop_btn = QPushButton("选择显示区域…")
        self.main_crop_btn.setToolTip("打开裁切窗口，拖拽选图里的一块")
        self.main_crop_btn.clicked.connect(self._edit_main_crop)
        row.addWidget(self.main_crop_btn)
        self.main_crop_reset = QPushButton("整张")
        self.main_crop_reset.clicked.connect(self._reset_main_crop)
        row.addWidget(self.main_crop_reset)
        self.main_crop_label = QLabel("")
        self.main_crop_label.setObjectName("Caption")
        row.addWidget(self.main_crop_label)
        row.addStretch(1)
        return row

    def _edit_main_crop(self):
        """弹出可视化裁切框（拖拽选区，不是填数字）。"""
        from ui.crop_dialog import edit_crop
        from ui.window_material import SLOT_MAIN, background_path

        path = background_path(SLOT_MAIN)
        if not path:
            from PySide6.QtWidgets import QMessageBox

            QMessageBox.information(self, "裁切", "请先选择一张背景图。")
            return
        cur = self._current_params()
        crop = edit_crop(path, (cur.get("crop_x", 0.0), cur.get("crop_y", 0.0),
                                cur.get("crop_w", 0.0), cur.get("crop_h", 0.0)),
                         parent=self, title="主窗口背景图 - 选择显示区域",
                         preview_label="主窗口效果预览")
        if crop is None:
            return
        # crop 来自裁切对话框，是全图的相对比例；None/全 0 表示整张
        self._push(crop_x=crop[0], crop_y=crop[1],
                   crop_w=crop[2], crop_h=crop[3])
        self._refresh_main_crop_label()

    def _reset_main_crop(self):
        self._push(crop_x=0.0, crop_y=0.0, crop_w=0.0, crop_h=0.0)
        self._refresh_main_crop_label()

    def _refresh_main_crop_label(self):
        cur = self._current_params()
        try:
            cw = float(cur.get("crop_w", 0.0))
            ch = float(cur.get("crop_h", 0.0))
            if cw <= 0 or ch <= 0:
                self.main_crop_label.setText("整张")
            else:
                self.main_crop_label.setText(
                    "%d%% × %d%% @ (%d%%, %d%%)" % (
                        round(cw * 100), round(ch * 100),
                        round(float(cur.get("crop_x", 0.0)) * 100),
                        round(float(cur.get("crop_y", 0.0)) * 100)))
        except Exception as _e:
            from core.swallow import _report
            _report('外观操作', _e, source="appearance")

    def _add_row(self, layout, label, widget_or_layout):
        """一行设置项：左标签 + 右控件（与设置页同样的视觉规格）。"""
        row = QHBoxLayout()
        row.setContentsMargins(0, 6, 0, 6)
        row.setSpacing(12)
        row.setAlignment(Qt.AlignVCenter)
        lb = QLabel(label)
        lb.setObjectName("BodyText")
        row.addWidget(lb)
        row.addStretch(1)
        if isinstance(widget_or_layout, QWidget):
            row.addWidget(widget_or_layout)
        else:
            row.addLayout(widget_or_layout)
        container = QWidget()
        container.setLayout(row)
        container.setMinimumHeight(36)
        layout.addWidget(container)

    def _hint(self, layout, text):
        """分组底部的说明文字。"""
        lb = QLabel(text)
        lb.setObjectName("Caption")
        lb.setWordWrap(True)
        layout.addWidget(lb)

    # ------------------------------------------------------------ 控件
    def _theme_combo(self):
        self.theme_combo = FluentComboBox(self._theme)
        self.theme_combo.addItem("浅色", "light")
        self.theme_combo.addItem("深色", "dark")
        self.theme_combo.addItem("跟随系统", "system")
        self.theme_combo.currentIndexChanged.connect(
            lambda *_a: self._push(theme_mode=self.theme_combo.currentData()))
        self.theme_combo.setMinimumWidth(120)
        return self.theme_combo

    def _preset_row(self):
        """主题选择：内置预设 + 主题市场里收藏的主题。

        ## 与「主题市场」的分工（避免两处重复）

            外观页    选**当前用哪一套**，以及透明度/材质/动画这些
                       "调当前界面"的事
            主题市场  管理**收藏**有哪些主题：新建、导入、导出、
                       重命名、删除、分享

        所以这里只有一个下拉 + 一个"管理主题…"按钮（跳去市场），
        不再放"编辑颜色"——那是市场里"新建/编辑"的职责，放两处
        只会让人不知道改哪个才生效。
        """
        from core.theme_presets import preset_choices

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        self.preset_combo = FluentComboBox(self._theme)
        self._fill_preset_items(preset_choices)
        self.preset_combo.currentIndexChanged.connect(
            lambda *_a: self._on_preset_changed())
        self.preset_combo.setMinimumWidth(110)
        row.addWidget(self.preset_combo)

        self.manage_themes_btn = QPushButton("管理主题…")
        self.manage_themes_btn.setToolTip(
            "打开主题市场：新建、导入、导出、删除主题")
        self.manage_themes_btn.clicked.connect(self._go_theme_market)
        row.addWidget(self.manage_themes_btn)
        row.addStretch(1)
        return row

    def _fill_preset_items(self, preset_choices=None):
        """填充预设下拉：内置 → 收藏的主题 → 自定义。

        收藏的主题排在内置之后、自定义之前——它们是"整套可直接用的
        配色"，和自定义那种"临时调出来的"性质不同。
        """
        if preset_choices is None:
            from core.theme_presets import preset_choices as _pc

            preset_choices = _pc
        self.preset_combo.blockSignals(True)
        try:
            self.preset_combo.clear()
            for pid, name in preset_choices():
                self.preset_combo.addItem(name, pid)
            for t in _library_entries():
                self.preset_combo.addItem(
                    "%s（收藏）" % t.get("name", "未命名"), t["id"])
            self.preset_combo.addItem("自定义", "custom")
        finally:
            self.preset_combo.blockSignals(False)

    def refresh_presets(self):
        """主题库变化后重建下拉（由宿主在切换页面时调用）。"""
        if getattr(self, "preset_combo", None) is None:
            return
        cur = self.preset_combo.currentData()
        self._fill_preset_items()
        idx = self.preset_combo.findData(cur)
        if idx >= 0:
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(idx)
            self.preset_combo.blockSignals(False)

    def _go_theme_market(self):
        """跳去主题市场页（由宿主连的信号，失败则静默）。"""
        nav = getattr(self, "_nav_cb", None)
        if callable(nav):
            try:
                nav("themes")
                return
            except Exception:
                pass

    def _slider_row(self, attr, config_key, lo, hi, fmt="%d%%",
                    on_change=None):
        """0~100 通用滑块行。

        ## 两段式：拖动时预览，松手才落盘

        原来只在 `sliderReleased` 时应用一次，拖动过程中界面**完全没反应**，
        手感像坏了一半（"拉了没变化，松手才跳一下"）。

        现在拖动中只走内存预览：让窗口按新参数**重绘**，不落盘、
        不走 apply_settings、不重贴 QSS。松手时才真正提交。

        这条路径以前也是可用的，但代价很高——`MaterialComposer` 的缓存键
        把材质参数全算了进去，每一帧都要重模糊一次 1000x700（实测 129ms/档）。
        现在 `MaterialComposer.compose(fast=True)` 会复用上一帧的模糊结果，
        降到 25ms/档（实测 5.1x），拖动才真正跟手。
        """
        row = QHBoxLayout()
        s = QSlider(Qt.Horizontal)
        s.setRange(lo, hi)
        s.setFixedWidth(140)
        val = QLabel("")
        val.setFixedWidth(44)
        s.valueChanged.connect(lambda v: val.setText(fmt % v))
        # 拖动中：实时预览（不落盘）
        s.valueChanged.connect(
            lambda v, k=config_key, sl=s: self._live_preview(sl, k))
        # 松手：提交
        s.sliderReleased.connect(
            lambda *_a: (on_change or self._push_from_slider)(config_key, s))
        row.addWidget(s)
        row.addWidget(val)
        row.addStretch(1)
        setattr(self, attr, s)
        setattr(self, attr + "_value", val)
        return row

    def _live_preview(self, slider, config_key=None):
        """拖动中的即时预览：把值写进**内存配置**并让窗口重绘。

        ⚠ 不落盘、不发 config_applied。松手时才提交，避免：
          * 每拖一格写一次 config.json（磁盘 IO ×N）
          * 每拖一格走一遍 apply_settings（里面还有落盘 + 插件广播）

        只对「只影响绘制」的键生效——明暗/配色这类会重贴 QSS 的项
        不能这样预览（那会变成拖一下就等一两秒）。

        ⚠ 参数顺序刻意是 `(slider, config_key)`：本文件里所有带关键字的
        调用都归 `_push`，而 `test_theme_dataflow._appearance_pushed_keys`
        会用正则扫 `_push(...)` 里的 `xxx=` 并断言它们都是主题包字段。
        如果这里写成 `key=...` 的调用形式，会被误判成"外观页推了个
        不存在的字段 live"——那条守卫测试拦过这一次，所以保持关键字
        参数名与 `_push` 不重叠。
        """
        if getattr(self, "_loading", False):
            return
        field = str(config_key or "")
        if field not in self._LIVE_KEYS:
            return
        try:
            from core.theme_profile import (
                get_overrides, get_profile, resolve, set_override, set_profile,
            )

            surface = self._current_surface()
            value = slider.value()
            if field == "panel_alpha":
                value = value / 100.0
            cfg = self._ctrl.config()
            if surface == "main":
                set_profile(cfg, dict(get_profile(cfg), **{field: value}))
            else:
                # 独立配置的界面：只预览该界面的覆盖层。
                # 覆盖层里还没写过这个字段时，值从"当前生效值"起算，
                # 否则预览会先跳回默认、松手又跳回来。
                existing = get_overrides(cfg).get(surface) or {}
                patch = {field: value}
                if field not in existing:
                    patch = dict(resolve(cfg, surface), **patch)
                set_override(cfg, surface, patch)
            host = getattr(self, "_host_refresh", None)
            if callable(host):
                host()
        except Exception:
            pass

    #: 允许"拖动中实时预览"的键：只影响 paintEvent，不影响 QSS/布局。
    _LIVE_KEYS = frozenset({
        "panel_alpha", "material_strength", "material_saturate",
        "material_brightness", "material_dim", "image_opacity",
    })

    def _panel_alpha_row(self):
        # 面板不透明度：0~100 映射到 0.0~1.0
        return self._slider_row(
            "panel_alpha_slider", "panel_alpha", 0, 100,
            on_change=lambda k, s: self._push(panel_alpha=s.value() / 100.0))

    def _image_inactive_reason(self, surface=None):
        """背景图存在但**不会被显示**时，返回一句给用户看的说明；否则返回空串。

        ## 为什么需要这个提示

        背景图是**独立文件**（`%APPDATA%/KaomojiAssistant/background.png`），
        而「材质总开关」是配置里的一个布尔值。两者没有联动：

            图在磁盘上   → 但 material_enabled=False
            合成器       → `if not enabled(): return False` 直接不画
            界面表现     → 纯色面板，图**完全消失**
            用户看到     → "我的背景图丢了"

        实测就是这么发生的：一次配置重置把 `material_enabled` 打回 false，
        背景图文件明明还在（1032 KB），界面却像被清空了一样，
        而且没有任何提示。

        ## 为什么只提示、不自动改配置

        "关掉材质却还想显示背景图"在某些场景下是合理的（比如只想要纯色
        的、更省资源的界面）。自动把开关拨回去等于替用户做决定，
        下次他还得再关一次。所以这里只**说明原因并指出开关在哪**。

        ## ⚠ 开关状态优先取**界面控件**，其次才是配置

        用户刚点掉开关的那一刻，`_push()` 把新值写进的是一份**副本**
        （`target = dict(cfg)`），真正的落盘由宿主异步完成。如果这里只看
        `self._ctrl.config()`，就会读到旧值，提示要等到下一次整页刷新
        才出现——用户看到的是"图没了，界面却一直不说话"。

        所以先用控件当前状态判，控件不存在时才回退到配置。

        :return: 说明文字；一切正常时返回空串
        """
        try:
            from core.theme_profile import resolve
            from ui.window_material import background_path

            surface = surface or self._current_surface()
            slot = self._own_image_slot() if surface != "main" else None
            # 主窗口看主槽位；其它界面没设自己的图时沿用主图
            img = background_path(slot) if slot else None
            if not img:
                img = background_path()
            if not img:
                return ""          # 压根没设过图，无所谓"不生效"

            # 开关状态：界面控件优先（拿到的是用户**刚做的**操作）
            check = getattr(self, "material_check", None)
            if check is not None:
                enabled = bool(check.isChecked())
            else:
                enabled = bool(resolve(self._ctrl.config(), surface)
                               .get("material_enabled", False))
            if enabled:
                return ""          # 开关开着，图会正常绘制

            return ("已设置背景图，但「启用背景材质」是关闭状态，"
                    "所以背景图不会被显示。\n"
                    "文件本身还在（%s）——打开上面的「启用背景材质」即可恢复。"
                    % img)
        except Exception:
            return ""

    def _material_toggle(self):
        self.material_check = ToggleSwitch(self._theme)
        self.material_check.setToolTip(
            "开启后可用自定义背景图和玻璃效果。\n"
            "关闭则使用纯色背景，最省资源。\n"
            "⚠ 关闭时已选的背景图也不会显示（不影响文件本身）。")
        self.material_check.toggled.connect(self._on_material_toggled)
        return self.material_check

    def _on_material_toggled(self, checked):
        """材质总开关：提交配置，并立刻刷新「背景图不生效」提示。

        ## 为什么要在切换后专门刷一次提示

        关掉开关瞬间，背景图就从界面上消失了——这是用户最容易
        困惑的时刻。如果提示只在校验/重进页面时才更新，用户会看到
        "图没了，但界面上什么都没说"，然后又来问一次。

        `_refresh_image_label()` 读的是**控件当前状态**（见
        `_image_inactive_reason` 的说明），所以不受 `_push` 那份副本
        何时落盘的影响，切换当帧就能算对。
        """
        self._push(material_enabled=bool(checked))
        try:
            self._refresh_image_label()
        except Exception:
            pass

    def _material_combo(self):
        from ui.window_material import material_choices

        self.material_combo = FluentComboBox(self._theme)
        for mid, name in material_choices():
            self.material_combo.addItem(name, mid)
        self.material_combo.setToolTip(
            "毛玻璃：高斯模糊，背景隐约可见\n"
            "磨砂玻璃：轻微模糊 + 细颗粒\n"
            "雾化：半透明叠层，画面柔和")
        self.material_combo.currentIndexChanged.connect(
            lambda *_a: self._push(
                material_type=self.material_combo.currentData()))
        self.material_combo.setMinimumWidth(120)
        return self.material_combo

    def _material_strength_row(self):
        return self._slider_row(
            "material_strength_slider", "material_strength", 0, 100,
            on_change=lambda k, s: self._push(material_strength=s.value()))

    def _material_saturate_row(self):
        """玻璃饱和度 ×10（10 = 1.0x，30 = 3.0x）。

        这是"玻璃精致感"最关键的参数——纯模糊只会糊，提饱和才有通透感。
        """
        row = QHBoxLayout()
        s = QSlider(Qt.Horizontal)
        s.setRange(10, 30)
        s.setFixedWidth(140)
        val = QLabel("")
        val.setFixedWidth(44)
        s.valueChanged.connect(lambda v: val.setText("%.1fx" % (v / 10.0)))
        s.sliderReleased.connect(
            lambda *_a: self._push(material_saturate=s.value()))
        row.addWidget(s)
        row.addWidget(val)
        row.addStretch(1)
        self.material_saturate_slider = s
        self.material_saturate_slider_value = val
        return row

    def _material_brightness_row(self):
        """玻璃亮度 ×100（80 = 0.8x，130 = 1.3x）。"""
        row = QHBoxLayout()
        s = QSlider(Qt.Horizontal)
        s.setRange(80, 130)
        s.setFixedWidth(140)
        val = QLabel("")
        val.setFixedWidth(44)
        s.valueChanged.connect(lambda v: val.setText("%.2fx" % (v / 100.0)))
        s.sliderReleased.connect(
            lambda *_a: self._push(material_brightness=s.value()))
        row.addWidget(s)
        row.addWidget(val)
        row.addStretch(1)
        self.material_brightness_slider = s
        self.material_brightness_slider_value = val
        return row

    def _material_dim_row(self):
        return self._slider_row(
            "material_dim_slider", "material_dim", 0, 100,
            on_change=lambda k, s: self._push(material_dim=s.value()))

    def _material_image_row(self):
        row = QHBoxLayout()
        self.material_image_btn = QPushButton("选择图片…")
        self.material_image_btn.clicked.connect(self._pick_image)
        row.addWidget(self.material_image_btn)
        self.material_image_clear = QPushButton("清除")
        self.material_image_clear.clicked.connect(self._clear_image)
        row.addWidget(self.material_image_clear)
        self.material_image_label = QLabel("")
        self.material_image_label.setObjectName("Caption")
        row.addWidget(self.material_image_label)
        row.addStretch(1)
        return row

    @staticmethod
    def _set_hint_visible(label, visible):
        """显示/隐藏提示行。

        ## 为什么要单独包一层

        1. 空文字也会占高度：只 `setText("")` 的话标签仍然在布局里，
           用户看到一条空白，比不提示还怪。必须显式 `setVisible(False)`。
        2. **`isVisible()` 在父窗口未显示时恒为 False**，离屏测试和
           "页面还没切过去就先算了一遍"这两种情况下，用它判断会永远得到
           "没显示"。所以这里同时记录一个显式状态位 `_hint_shown`，
           让测试和调试能问"逻辑上该不该显示"，而不依赖窗口是否可见。
        """
        try:
            label._hint_shown = bool(visible)
            label.setVisible(bool(visible))
        except Exception:
            pass

    def _material_hint_row(self):
        """「背景图存在但不会显示」的黄色提示行。

        单独一行、默认隐藏，只在 `_image_inactive_reason()` 返回内容时显示。

        ## 为什么不用弹窗

        弹窗只在"用户刚做了某个动作"时出现一次，而这里要解决的正是
        **用户已经忘记了什么时候关的材质开关**。所以他每次打开外观页
        都该看到这行字，而不是被弹一次窗打断。

        ## 为什么不用 QMessageBox / 状态栏

        - 弹窗：一进外观页就弹，太吵；
        - 状态栏：本项目的主面板没有常驻状态栏，加了等于新造一个组件。

        一行 Caption 级的小字，在「选择图片」按钮正下方，位置对得上。
        """
        self._material_hint = QLabel("")
        self._material_hint.setObjectName("Caption")
        self._material_hint.setWordWrap(True)
        # 用主题里的警告色，而不是硬编码黄色——深色主题下纯黄会刺眼。
        #
        # ⚠ 这里**不留字面量兜底色**：`semantic()` 保证 light/dark 两套都有
        # warning，写一个 `or "#xxxxxx"` 反而会被
        # `test_theme_coverage.test_no_stray_hardcoded_colors` 判定成
        # "没收敛到主题的硬编码颜色"（那条守卫是对的——多边形颜色正是
        # "换个预设有的地方不变色"的根源）。
        try:
            from core.theme_presets import parse_color, semantic

            warn = semantic(self._theme.dark).get("warning")
            rgb = parse_color(warn) if warn else None
            if rgb:
                self._material_hint.setStyleSheet(
                    "color: rgb(%d, %d, %d);" % (rgb[0], rgb[1], rgb[2]))
        except Exception:
            pass
        self._material_hint.setVisible(False)
        self._material_hint._hint_shown = False
        return self._material_hint

    # ------------------------------------------------------------ 交互
    def _push(self, **changes):
        """把改动应用到**当前选中的界面**。

        ## 两个去向

        * 选的是「主窗口」→ 写进主配置（theme_profile），
          所有**沿用主配置**的界面会一起跟着变
        * 选的是某个独立配置的界面 → 只写该界面的覆盖层，
          主窗口和其它界面不受影响

        ## 为什么不用 controller

        `AppearanceController` 是"主配置"的编辑器，只认识平铺的旧键。
        多界面覆盖是 `core.theme_profile` 的职责，两者语义不同，
        所以这里直接写主题包，再交给宿主落盘。
        """
        if self._loading:
            return
        from core.theme_profile import (
            get_profile, has_override, set_override, set_profile,
        )

        surface = self._current_surface()
        cfg = self._ctrl.config()

        # ---- 键名白名单：**自动来自主题包字段表**，不再手写 ----
        #
        # ## 这里曾经是一张手写的 alias 表，反复出事
        #
        # 手写表的致命问题：`core.theme_profile.DEFAULT_PROFILE` 加了新字段，
        # 但没人记得同步那张表 → 控件的改动走进 `_push` 后被静默丢弃，
        # 用户看到的是"点了没反应"。
        #
        # 已经踩过的例子：
        #   * 裁切四项（crop_x/y/w/h）漏了 → 「选择显示区域」点击无反应
        #   * theme_mode / theme_preset 漏了 → 换主题整个失效
        #
        # 现在改成**直接从主题包字段表取**：只要字段进了 DEFAULT_PROFILE，
        # 这里自动认识它。以后再也不用维护两处。
        from core.theme_profile import DEFAULT_PROFILE

        alias = {key: key for key in DEFAULT_PROFILE}
        patch = {}
        ignored = []
        for key, val in changes.items():
            if key in alias:
                patch[alias[key]] = val
            elif key in ("opacity",):
                continue        # 候选条透明度已合并到 panel_alpha
            else:
                ignored.append(key)

        # 有字段被丢弃时必须**留下痕迹**——静默丢弃是最难查的 bug 类型。
        if ignored:
            try:
                from core.applog import append_log

                append_log("warn", "appearance",
                           "_push 丢弃了未登记的字段：%r"
                           "（若这是外观选项，请加进 "
                           "core.theme_profile.DEFAULT_PROFILE）" % (ignored,))
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")

        if not patch:
            return

        # 改动只落在副本上，由宿主统一落盘 + 按 scope 分派刷新。
        #
        # ⚠ 不要直接把改动写进宿主 config 再交给宿主比对：
        # `apply_settings` 的 diff 会因"old 读到的已是新值"而恒为空，
        # 换肤分支不执行（这个坑在主题、编辑器预览里各踩过一次）。
        target = dict(cfg)
        if surface == "main":
            prof = get_profile(target)
            prof.update(patch)
            set_profile(target, prof)
        else:
            if not has_override(cfg, surface):
                return          # 未开独立配置时控件本就置灰，不该走到这
            set_override(target, surface, patch)

        self._sync_enabled()
        if self._on_apply is None:
            return

        # ---- 声明这次变更的影响范围 ----
        #
        # 不再让宿主去猜"改了哪些键、该刷新什么"。这里明确说：
        #
        #   改主窗口的任意项 → THEME（若含主题键）+ SURFACE(main)
        #   改某个独立界面   → SURFACE(那个界面)，**不碰主窗口**
        #
        # 这正是"改候选条却把主窗口也换肤"的解耦点。
        from core import config_bus as CB

        theme_keys = ("theme_mode", "theme_preset", "accent_mode",
                      "accent_custom")
        scopes = [CB.SURFACE]
        if surface == "main" and (set(patch) & set(theme_keys)):
            scopes.append(CB.THEME)

        self._apply_with_scopes(target, scopes, surface)

    def _apply_with_scopes(self, target, scopes, surface):
        """把目标配置和新值一起交给宿主（走显式 scope 通道）。

        `target` 是"改完之后的完整配置"，但宿主需要的只是**增量**——
        这里把差异算出来，避免全量替换覆盖掉别处刚改的值。
        """
        try:
            cfg_now = self._ctrl.config()
            delta = {k: v for k, v in target.items()
                     if cfg_now.get(k) != v}
        except Exception:
            delta = {}

        apply_fn = self._on_apply

        def _run():
            try:
                # 宿主若支持精确通道，优先用它
                host_cb = getattr(self, "_on_apply_scoped", None)
                if callable(host_cb):
                    host_cb(delta, scopes, surface)
                else:
                    # 兼容：老回调只认完整配置
                    apply_fn(target)
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")

        # 换材质种类时走过渡动画（明显视觉切换，需要遮掩重算停顿）
        if "material_type" in delta:
            animated = getattr(self, "_animated_apply", None)
            if animated is not None:
                animated(_run)
                self._refresh_after_apply()
                return
        _run()
        self._refresh_after_apply()

    def _refresh_after_apply(self):
        """应用改动后回填控件，让界面反映**真实生效值**。

        ## 为什么需要它

        `_on_apply` 最终由宿主异步处理（写盘 + 广播 + 重绘）。
        而先前那些 `refresh_from_controller()` 调用都发生在
        **配置还没更新**的时刻，于是读到的仍是旧值：

            点候选条 → 独立配置 → 选「深色」
            → `resolve(picker)` 已经是 dark
            → 但下拉框显示 light（回填时配置还没落）

        用户看到的是"选了深色，下拉框跳回浅色"——看起来像没保存。

        这里在应用之后再回填一次，保证界面与实际生效值一致。
        """
        try:
            self.refresh_from_controller()
        except Exception as _e:
            from core.swallow import _report
            _report('外观操作', _e, source="appearance")

    def _push_from_slider(self, _key, _slider):
        """滑块的**兜底**回调：只在调用方没给 `on_change` 时才会走到。

        ## 为什么保留这个"空"方法

        本项目所有滑块都自带 `on_change`（见 `_panel_alpha_row` 等），
        所以这里正常不会被执行。但 `_slider_row` 的签名是
        `on_change or self._push_from_slider`——如果哪天有人加了一个
        不带 `on_change` 的滑块，这里必须**做点有用的事**，而不是 `pass`。

        旧实现是 `pass` + 一句"默认路径不会走到"的注释。那种写法的问题
        在于：真走到了就静默无反应，用户看到的是"滑块拖了没变化"，
        日志里也没有任何线索。

        现在改成真正从滑块读值并提交，同时记一条日志——
        不常用的路径出问题时，至少能在日志里看见。
        """
        if getattr(self, "_loading", False):
            return
        try:
            from core.applog import append_log

            append_log("warn", "appearance",
                       "滑块 %r 未绑定 on_change，已按通用提交处理" % (_key,))
        except Exception:
            pass
        self._push(**{str(_key): _slider.value()})

    def _on_preset_changed(self):
        if self._loading:
            return
        raw = self.preset_combo.currentData() or "classic"
        # 收藏主题的 id 不能直接当 preset（resolve_palette 不认识它），
        # 先解析成 "custom"（见 `_resolve_market_preset` 的说明）
        preset = _resolve_market_preset(raw)
        if preset is None:
            return
        self._push(theme_preset=preset)

    def _sync_preset_btn(self):
        """同步「编辑…」按钮的可用性。

        ## 为什么**始终可用**

        原来写的是 `setEnabled(currentData() == "custom")`——只有选中
        「自定义」才能点编辑。但实际使用中：

            用户选「高对比度」→ 想微调几个颜色 → 编辑按钮是灰的

        这很反直觉：任何预设都可以作为**编辑的起点**（编辑器打开时
        会用当前预设的色板预填），改完保存才转成「自定义」。

        所以这个按钮不该看当前预设是什么，只看"当前界面能不能改外观"
        （`_sync_enabled()` 里按独立配置状态统一控制）。
        """
        try:
            # 可用性交给 `_sync_enabled()` 按「是否独立配置」统一决定；
            # 这里只保证按钮存在时不残留"被禁用"的状态。
            self._sync_enabled()
        except Exception as _e:
            from core.swallow import _report
            _report('外观操作', _e, source="appearance")

    def _sync_enabled(self):
        """按「当前界面 + 是否开独立配置 + 材质是否开启」联动置灰。

        ## 为什么用 _set_enabled 容错

        页面现在**按能力渲染**，不支持的控件根本没被创建
        （`self.material_combo` 可能不存在）。直接 `self.xxx.setEnabled()`
        会在切到「对话框」这类界面时抛 AttributeError。

        所以统一走一个"属性存在才操作"的小工具，而不是到处 try。
        """
        from core.theme_profile import has_override, resolve

        def _set(names, enabled):
            for n in names:
                w = getattr(self, n, None)
                if w is not None:
                    try:
                        w.setEnabled(enabled)
                    except Exception as _e:
                        from core.swallow import _report
                        _report('外观操作', _e, source="appearance")

        try:
            cfg = self._ctrl.config()
            surface = self._current_surface()
            own = surface == "main" or has_override(cfg, surface)
            params = resolve(cfg, surface)
            mat_on = own and bool(params.get("material_enabled", False))

            # 材质相关：关着就置灰
            _set(("material_combo", "material_strength_slider",
                  "material_saturate_slider", "material_brightness_slider",
                  "material_image_btn", "main_crop_btn", "main_crop_reset",
                  "material_dim_slider"), mat_on)

            # 「清除背景图」只在本界面**自己有图**时可用
            clear_btn = getattr(self, "material_image_clear", None)
            if clear_btn is not None:
                slot = self._own_image_slot()
                has_img = False
                if slot:
                    from ui.window_material import background_path

                    has_img = bool(background_path(slot))
                clear_btn.setEnabled(mat_on and has_img)

            # 主题相关：只有开了独立配置（或就是主窗口）才能改
            _set(("theme_combo", "preset_combo", "manage_themes_btn",
                  "panel_alpha_slider"), own)
        except Exception as _e:
            from core.swallow import _report
            _report('外观操作', _e, source="appearance")

    # ------------------------------------------------------------ 背景图
    def _own_image_slot(self):
        """当前界面**自己的**背景图槽位。

        ## 为什么必须按表面取槽位

        原来 `copy_background(path)` / `clear_background()` 都用默认参数
        （`SLOT_MAIN`），于是给「托盘菜单」点「清除背景图」清掉的是
        **主窗口的图**——用户实测反馈过。

        :return: 槽位名；当前界面不支持独立图时返回 None
        """
        from core.surface_spec import spec

        sp = spec(self._current_surface())
        return sp.image_slot if sp.own_image else None

    def _pick_image(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        from ui.window_material import IMAGE_SUFFIXES, copy_background

        slot = self._own_image_slot()
        if not slot:
            return          # 该界面不支持独立背景图（控件本就该置灰）

        patterns = " ".join("*" + e for e in IMAGE_SUFFIXES)
        path, _ = QFileDialog.getOpenFileName(
            self, "选择背景图", "", "图片 (%s);;所有文件 (*.*)" % patterns)
        if not path:
            return
        ok, result = copy_background(path, slot=slot)
        if not ok:
            QMessageBox.warning(self, "背景图", result)
            return
        # 选了图就把材质打开，否则用户选完看不到任何变化。
        # ⚠ 属性名是 `material_check`（无前导下划线）；写成 `_material_check`
        # 会 AttributeError，而且是在"已经复制完图片"之后才炸——
        # 表现为"报错 + 设置不生效"。
        if getattr(self, "material_check", None) is not None:
            self.material_check.setChecked(True)
        self._refresh_image_label()
        self._sync_enabled()
        # 图片本身不在配置里（存在数据目录），仍要通知重绘
        if self._on_apply is not None:
            self._on_apply()

    def _clear_image(self):
        """清除**当前界面自己**的背景图（绝不动主窗口的图）。"""
        from PySide6.QtWidgets import QMessageBox

        from ui.window_material import clear_background

        slot = self._own_image_slot()
        if not slot:
            return
        if slot == "background":
            # 主窗口的图是所有界面的默认来源，删了会影响一批界面，
            # 所以必须确认一次（其它界面各有自己的槽位，删了只影响自己）。
            box = QMessageBox(self)
            box.setWindowTitle("清除背景图")
            box.setIcon(QMessageBox.Question)
            box.setText("要清除主窗口的背景图吗？")
            box.setInformativeText(
                "沿用主窗口背景图的界面也会一起变成纯色面板。\n"
                "已经单独设置过背景图的界面不受影响。")
            yes = box.addButton("清除", QMessageBox.AcceptRole)
            box.addButton("取消", QMessageBox.RejectRole)
            box.exec()
            if box.clickedButton() is not yes:
                return

        if clear_background(slot):
            self._refresh_image_label()
            self._sync_enabled()
            if self._on_apply is not None:
                self._on_apply()

    def _is_override_on(self):
        """当前界面是否开着「独立配置」。"""
        try:
            from core.theme_profile import has_override

            s = self._current_surface()
            return s == "main" or has_override(self._ctrl.config(), s)
        except Exception:
            return False

    def _refresh_image_label(self):
        import os

        from core.surface_spec import spec
        from ui.window_material import background_path

        surface = self._current_surface()
        sp = spec(surface)
        slot = self._own_image_slot()
        try:
            if slot:
                p = background_path(slot)
                if p:
                    self.material_image_label.setText(
                        "%s（本界面独立）" % os.path.basename(p))
                else:
                    # 开了独立配置就是完全独立：没有自己的图 = 纯色面板，
                    # **不会**回落到主窗口那张。文字必须如实说明，
                    # 写成"沿用主窗口"会误导用户。
                    if self._is_override_on():
                        self.material_image_label.setText(
                            "未设置（本界面用纯色面板）")
                    else:
                        self.material_image_label.setText(
                            "未设置（沿用主窗口）")
            else:
                # 不支持独立图 → 如实说明它跟随谁，而不是假装"没设置"
                self.material_image_label.setText(
                    "跟随主窗口（此界面不支持独立背景图）")

            # 有图但不会被显示 → 明确说出来，这才是"背景图看起来不见了"的真正原因
            reason = self._image_inactive_reason(surface)
            hint = getattr(self, "_material_hint", None)
            if hint is not None:
                hint.setText(reason)
                # ⚠ 用 setVisible 而不是只 setText：setText("") 不会让控件
                # 从布局里"消失"，它仍占着一行高度，用户会看到一块空白。
                self._set_hint_visible(hint, bool(reason))
        except Exception as _e:
            from core.swallow import _report
            _report('外观操作', _e, source="appearance")
        del sp

    def _open_theme_editor(self):
        """去主题市场里新建 / 编辑主题。

        ## 为什么改到市场里去

        原来外观页有个「编辑…」直接开主题编辑器，主题市场里又有
        「新建」——两处都能改颜色，用户不知道改哪个才生效，直接问
        "这不和原来外观界面重复了吗"。

        现在职责分开：

            外观页    选**当前用哪套** + 透明度/材质/动画
            主题市场  管理**收藏**有哪些：新建、导入、导出、删除

        保留方法名是为了不破坏既有调用点。
        """
        self._go_theme_market()

    # ------------------------------------------------------------ 刷新
    def refresh_from_controller(self):
        """按**当前选中的界面**回填所有控件（不触发保存）。

        参数来自 `core.theme_profile.resolve(cfg, surface)`——
        主窗口读主配置，其它界面读"主配置 + 该界面覆盖"的合并结果。
        """
        from core.theme_profile import has_override, resolve

        cfg = self._ctrl.config()
        surface = self._current_surface()
        params = resolve(cfg, surface)
        is_main = surface == "main"
        own = is_main or has_override(cfg, surface)

        self._loading = True
        try:
            # 界面选择器与「独立配置」开关
            idx = self._surface_combo.findData(surface)
            if idx >= 0 and self._surface_combo.currentIndex() != idx:
                self._surface_combo.setCurrentIndex(idx)
            # 主窗口不显示这个开关（页面按能力渲染时它压根不存在）
            fc = getattr(self, "_follow_check", None)
            if fc is not None:
                fc.setEnabled(not is_main)
                fc.setChecked(False if is_main else own)

            # 主题 / 配色 / 材质效果（可能因为界面能力不同而没被创建）
            for combo_attr, val in (
                    ("theme_combo", params.get("theme_mode", "light")),
                    ("preset_combo", params.get("theme_preset", "classic")),
                    ("material_combo", params.get("material_type", "none"))):
                combo = getattr(self, combo_attr, None)
                if combo is None:
                    continue
                i2 = combo.findData(val)
                combo.setCurrentIndex(i2 if i2 >= 0 else 0)

            mat_chk = getattr(self, "material_check", None)
            if mat_chk is not None:
                mat_chk.setChecked(bool(
                    params.get("material_enabled", False)))

            # 滑块（单位不同，分别格式化）
            for attr, val, fmt in (
                    ("panel_alpha_slider",
                     int(round(float(params.get("panel_alpha", 0.92)) * 100)),
                     lambda v: "%d%%" % v),
                    ("material_strength_slider",
                     int(params.get("material_strength", 55)),
                     lambda v: "%d%%" % v),
                    ("material_saturate_slider",
                     int(params.get("material_saturate", 18)),
                     lambda v: "%.1fx" % (v / 10.0)),
                    ("material_brightness_slider",
                     int(params.get("material_brightness", 104)),
                     lambda v: "%.2fx" % (v / 100.0)),
                    ("material_dim_slider",
                     int(params.get("material_dim", 0)),
                     lambda v: "%d%%" % v)):
                s = getattr(self, attr, None)
                if s is not None:
                    s.setValue(max(s.minimum(), min(s.maximum(), val)))
                    lbl = getattr(self, attr + "_value", None)
                    if lbl is not None:
                        lbl.setText(fmt(s.value()))

            # 这两个只在对应控件存在时才有意义（按能力渲染）
            if getattr(self, "material_image_label", None) is not None:
                self._refresh_image_label()
            if getattr(self, "main_crop_btn", None) is not None:
                self._refresh_main_crop_label()
            # 动画开关（读原始配置，不属于主题包）
            try:
                from core.anim_settings import ANIMATIONS as _ANIMS

                for name, key, _label, _desc in _ANIMS:
                    chk = getattr(self, "_anim_checks", {}).get(name)
                    if chk is not None:
                        chk.setChecked(bool(cfg.get(key, True)))
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")
        finally:
            self._loading = False
        self._sync_preset_btn()
        self._sync_enabled()

    def set_theme(self, theme_obj):
        """换肤时同步控件配色。"""
        self._theme = theme_obj
        from ui.fluent_combobox import FluentComboBox as _CB

        for c in self.findChildren(_CB):
            try:
                c.set_theme(theme_obj)
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")
        for t in self.findChildren(ToggleSwitch):
            try:
                t.update_theme(theme_obj)
            except Exception as _e:
                from core.swallow import _report
                _report('外观操作', _e, source="appearance")
        self.update()
