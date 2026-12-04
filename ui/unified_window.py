"""统一主窗口：左侧导航 + 右侧内容区，WinUI 3 Settings 风格。

整合 主页 / 颜文字库 / 我的颜文字 / 快捷短语 / 搜索 / 设置 / 关于，
替代原先独立的 settings/custom/trigger/search 对话框。

**本模块只做组装**，三块职责已拆到独立模块（原先 1172 行混在一起）：
  * 无边框窗口机械逻辑（圆角遮罩/八向缩放/最大化贴工作区/状态保持）
        → `ui/frameless_shell.py::FramelessShell`
  * 侧边栏导航、页面栈调度、开发者页与插件页的挂载销毁
        → `ui/unified_nav.py::NavController`
  * 七个业务页本身 → `ui/pages/*`

这里剩下的就是：搭骨架（标题栏 + 侧栏 + 内容区）、建七个页、
把主题/配置变更广播出去。

视觉上采用 WinUI 3 风格：
  * 无边框窗口（FramelessWindowHint）+ 圆角边框，调用 DWM 系统亚克力（acrylic）
    材质，并叠加一层细微的竖向渐变；
  * 自定义标题栏（应用名 + 关闭按钮），通过 WM_NCHITTEST 实现原生拖拽与八向缩放；
  * 导航与快捷入口全部使用内置的 Fluent System Icons 官方图标字体（随包分发，
    Win10 也能正常显示，不再依赖系统自带的 Segoe Fluent Icons）。
  * 最大化时自动隐藏圆角、阴影与留白，让面板贴合屏幕工作区（不含任务栏）。
"""
import re

from PySide6.QtWidgets import (
    QWidget, QHBoxLayout, QVBoxLayout, QLabel,
    QFrame, QPushButton,
)
from PySide6.QtCore import Qt, Signal, QRect, QPoint, QEvent
from PySide6.QtGui import QColor, QFont

from ui.frameless_shell import FramelessShell
from ui.win_style import _has_dwm
from core.applog import append_log
from ui.win11_theme import (
    apply_child_theme, parse_color, resolved_mode_of,
)
from ui.fluent_icons import icon_label, recolor
from ui.animated_stack import AnimatedStackedWidget
from ui.pages import (
    HomePage, LibraryPage, CustomKaomojiPage, TriggerPage,
    SearchPage, SettingsPage, AboutPage, UsageStatsPage,
)
from ui.unified_nav import NavController
from ui.theme_fade import ThemeFader


def _ui_font(size, weight=QFont.Weight.Normal):
    """标题 / 导航文字字体：优先微软雅黑（Win10 自带、中文清晰），
    Segoe UI 作英文回退，整体比 Segoe UI Variable 更稳、更干净。"""
    f = QFont()
    f.setFamilies(["Microsoft YaHei UI", "Segoe UI", "Segoe UI Variable"])
    f.setPointSize(size)
    f.setWeight(weight)
    return f


# 主题里的颜色可能是 rgba() 字符串，也可能是 hex/颜色名
_RGBA_RE = re.compile(r"rgba?\((\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)")

# 侧栏恒为透明（透出窗口底色/亚克力），与主题无关；单独拎出来便于幂等比较——
# 每次 setStyleSheet 都会让该控件整棵子树重新 polish，值没变就别重设。
_SIDEBAR_SS = "background:transparent;"


def _rgba_parts(spec):
    """把颜色字符串拆成 (r, g, b, alpha:0~1)，hex/颜色名走 QColor 兜底。"""
    m = _RGBA_RE.match(spec or "")
    if m:
        a = float(m.group(4)) if m.group(4) is not None else 1.0
        return int(m.group(1)), int(m.group(2)), int(m.group(3)), a
    c = QColor(spec or "#000000")
    return c.red(), c.green(), c.blue(), c.alphaF()


def _rgba_str(r, g, b, a):
    return "rgba(%d,%d,%d,%.2f)" % (r, g, b, a)


class _NavItem(QWidget):
    """单个导航项：左侧高亮指示条 + 图标 + 文字 + 悬停/选中背景。"""

    clicked = Signal()

    def __init__(self, icon_name, text, theme, parent=None):
        super().__init__(parent)
        self._icon_name = icon_name
        self._text = text
        self._theme = theme
        self._selected = False
        self._anim = None
        # WinUI 3 的 NavigationView 项高度是 36px（原 40 偏高，
        # 一屏放不下几项，也显得笨重）
        self.setFixedHeight(36)
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)

        root = QHBoxLayout(self)
        root.setContentsMargins(8, 0, 10, 0)
        root.setSpacing(12)

        self.indicator = QWidget()
        self.indicator.setFixedSize(3, 16)
        self.ico = icon_label(icon_name, 16, theme.text_secondary)
        self.txt = QLabel(text)
        self.txt.setFont(_ui_font(10.5))
        self.txt.setStyleSheet("background:transparent;")
        root.addWidget(self.indicator)
        root.addWidget(self.ico)
        root.addWidget(self.txt, 1)
        self._apply_style()

    def update_theme(self, theme):
        """换主题时重建图标。

        ## ⚠ 必须 `setParent(None)`，不能只 `deleteLater()`

        原来写的是 `deleteLater()` + `removeWidget()`：

            self.ico.deleteLater()          # 只是"安排删除"，对象还在
            layout.removeWidget(self.ico)   # 从布局移除
            self.ico = icon_label(...)      # 新建
            layout.insertWidget(1, self.ico)

        `deleteLater` 要等事件循环才真正销毁，而 `removeWidget` 只是让
        布局不再管这个控件——**控件依然挂在父窗口上，依然会在原位置
        绘制**。于是新图标盖在旧图标上，形成重影。

        实测表现：导航栏里「我的颜文字」「快捷短语」「插件」「关于」
        前面有淡色重复图标（那几个是懒加载页，切主题时图标被重建）。

        正确做法是先 `setParent(None)` 让它立刻脱离绘制树，再 deleteLater
        释放内存。
        """
        self._theme = theme
        layout = self.layout()
        try:
            layout.removeWidget(self.ico)
            self.ico.setParent(None)    # ← 立即脱离绘制，消除重影
            self.ico.deleteLater()      # 内存稍后释放
        except RuntimeError:
            pass                        # 已经被销毁
        self.ico = icon_label(self._icon_name, 16, theme.text_secondary)
        layout.insertWidget(1, self.ico)
        self._apply_style()

    def _apply_style(self):
        """应用导航项的配色。

        ⚠ **每次 setStyleSheet 都让 Qt 重新解析并 polish 这棵子树**，
        本控件有 3 处要贴（指示条/文字/自身），9 个导航项一轮就是 27 次。
        实测主题切换时这 27 次合计占 0.4 秒以上。

        所以每处都先比对当前样式串，一样就跳过——主题没变时
        这个函数应该完全免费。
        """
        t = self._theme
        bg = t.nav_selected if self._selected else "transparent"

        ind = "background:%s; border-radius:2px;" % (
            t.accent if self._selected else "transparent")
        if self.indicator.styleSheet() != ind:
            self.indicator.setStyleSheet(ind)

        txt = "color:%s; background:transparent;" % (
            t.text if self._selected else t.text_secondary)
        if self.txt.styleSheet() != txt:
            self.txt.setStyleSheet(txt)

        # 圆角用主题令牌（WinUI 3 小控件统一 4px）
        try:
            from ui.win11_theme import RADIUS_CONTROL
        except Exception:
            RADIUS_CONTROL = 4
        own = ("_NavItem{background:%s;border-radius:%dpx;}"
               % (bg, RADIUS_CONTROL))
        if self.styleSheet() != own:
            self.setStyleSheet(own)

    def set_selected(self, selected):
        if self._selected == selected:
            return
        self._selected = selected
        self._apply_style()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(e)


class UnifiedSettingsWindow(FramelessShell):
    """统一设置/管理窗口（外壳 + 导航 + 页面组装的组合层）。"""

    output_selected = Signal(str)       # 搜索/库页选中颜文字 -> 注入
    config_applied = Signal(dict)       # 设置页应用配置
    finished = Signal()                 # 窗口关闭（类似 QDialog.finished）
    #: 某个**懒加载**页面刚被创建 (page_key)。
    #: 宿主（AppRuntime）据此给这些页面补连信号——它们在启动时还不存在。
    page_created = Signal(str)

    # 圆角 / 留白 / 标题栏尺寸（由 FramelessShell 使用）
    # 窗口圆角对齐 WinUI 3 规范（8px；原 12px 偏"圆润"，不像系统窗口）
    try:
        from ui.win11_theme import RADIUS_WINDOW as _RADIUS
    except Exception:
        _RADIUS = 8
    _PAD = 12          # 窗口边缘到面板内容的距离（也是阴影与缩放热区宽度）
    _TITLEBAR_H = 40

    def __init__(self, data, config, state, user_kao, triggers,
                 save_config=None, open_log=None, dev_refs=None,
                 plugins=None, parent=None, ui_registry=None,
                 theme_ctrl=None):
        super().__init__(parent)
        self.data = data
        self.config = config
        self.state = state
        self.user_kao = user_kao
        self.triggers = triggers
        self.save_config = save_config
        self.open_log = open_log
        self.dev_refs = dev_refs or {}
        self.plugins = plugins      # PluginManager（可为 None：插件功能整体禁用）
        # 界面元素登记表：插件靠它按 id 定位控件（见 core/ui_registry.py）
        self.ui_registry = ui_registry
        # 开发者模式权威状态：用独立标志位，不依赖 self.config["developer_mode"]，
        # 避免与设置页自动保存时的字典替换/刷新相互干扰。
        self._developer_mode = bool(config.get("developer_mode", False))

        # 主题唯一真相：有 controller 就用它（AppRuntime 注入），
        # 没有就自己建一个（测试/独立使用时）。
        #
        # ⚠ 不要自己 build_theme —— 那会让主窗口和 app 各有一份，
        # 换肤时必然不同步（这正是"切换自定义主题有概率生效"的成因）。
        from ui.theme_controller import ThemeController

        #: controller 是否由本窗口自己拥有。
        #:
        #: True  —— 独立使用（测试、单独跑窗口）：窗口是唯一驱动者，
        #:           收到新 config 要推给 controller。
        #: False —— AppRuntime 注入：controller 由 AppRuntime 驱动，
        #:           窗口只能读，不能推（否则会覆盖预览态）。
        self._owns_theme_ctrl = theme_ctrl is None
        self.theme_ctrl = theme_ctrl or ThemeController(config, parent=self)
        self.theme = self.theme_ctrl.current()
        #: 外观设置的唯一入口（主题/透明度/材质的读写都走它）
        from ui.appearance import AppearanceController

        self.appearance_ctrl = AppearanceController(config, parent=self)
        self._shadow_color = parse_color(self.theme.shadow_color)
        self._theme_ss = ""          # 缓存当前主题的完整 QSS，供 _refresh_content_sheet 复用
        self._content_surface = None  # 缓存内容区表面色，QSS 重贴的幂等判据之一
        #: 背景材质缓存：(QPixmap, opacity)。模糊整窗要 40~120ms，
        #: 不能每帧算，只在「尺寸/材质参数/背景图」变化时重建。
        self._bg_cache = None
        self._bg_cache_key = None

        self._init_window()
        self._init_ui()
        self._apply_theme()

    # ==================================================================
    # 骨架搭建
    # ==================================================================
    def _init_window(self):
        super()._init_window()
        self.setMinimumSize(900, 640)
        self.resize(1024, 720)
        self._update_mask()

    def _init_ui(self):
        # central 也用自绘透明容器（理由同标题栏，见 _build_titlebar）
        from ui.transparent_host import TransparentHost

        central = TransparentHost(object_name="CentralBody")
        self.setCentralWidget(central)
        self.central = central
        root = QVBoxLayout(central)
        self._root_layout = root
        root.setContentsMargins(self._PAD, self._PAD, self._PAD, self._PAD)
        root.setSpacing(0)

        root.addWidget(self._build_titlebar())

        # ---------- 主体：左导航 + 右内容 ----------
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        self.sidebar = QWidget()
        self.sidebar.setFixedWidth(248)
        sroot = QVBoxLayout(self.sidebar)
        sroot.setContentsMargins(12, 14, 12, 14)
        sroot.setSpacing(6)

        self._nav_container = QWidget()
        self._nav_layout_box = QVBoxLayout(self._nav_container)
        self._nav_layout_box.setContentsMargins(0, 0, 0, 0)
        self._nav_layout_box.setSpacing(4)

        # 导航控制器：内置导航由 NavController.NAV_ITEMS 驱动
        #
        # ⚠ NAV_ITEMS 的元组顺序是 **(key, 显示名, 图标名)**。
        # 原来这里写成 `for icon_name, text, key in ...`，把顺序搞反了，
        # 于是 "key" 拿到的是图标名。之前 7 项碰巧没暴露——它们的
        # key 与 icon 同名（home/settings/about/library 等都是）；
        # 新增「外观」(appearance / flash) 后，侧边栏 key 变成 "flash"，
        # 点了页面不切换。
        self._nav = NavController(self, self._make_nav_item)
        for key, text, icon_name in NavController.NAV_ITEMS:
            item = self._make_nav_item(icon_name, text)
            item.clicked.connect(lambda k=key: self._set_page(k))
            self._nav_layout_box.addWidget(item)
            self._nav.add_existing_item(key, item)
        # 开发者模式专属导航项：仅当已解锁才出现（插入到末尾的 stretch 之前）
        if self.config.get("developer_mode", False):
            self._nav.add_nav_item("developer", "开发者", "code")
        # 「插件」页：**正式功能**，不再受 use_test_features 门控
        if self.plugins is not None:
            self._nav.add_nav_item("plugin", "插件", "plugin")
        self._nav_layout_box.addStretch(1)
        sroot.addWidget(self._nav_container, 1)

        body.addWidget(self.sidebar)

        # 1px 分隔线：左侧亚克力侧栏 与 右侧内容区表面 之间，增强层次
        divider = QFrame()
        divider.setObjectName("Divider")
        divider.setFixedWidth(1)
        body.addWidget(divider)

        # 右侧内容区（带平滑过渡的栈式容器）
        self.content = AnimatedStackedWidget()
        self.content.setObjectName("ContentArea")
        body.addWidget(self.content, 1)

        root.addLayout(body)

        # 主题切换的过渡（后退+遮罩+加载提示）。
        # 传入 _PAD/_RADIUS：遮罩要贴合窗口自绘的圆角底板，
        # 而不是铺满整个 central（否则会盖住圆角与外阴影）。
        self._theme_fader = ThemeFader(
            self, central, root, pad=self._PAD, radius=self._RADIUS)

        self._build_pages()
        self._wire_page_signals()
        self._register_ui_elements()
        self._set_page("home", animate=False)

    def _register_ui_elements(self):
        """把所有内置界面的稳定 id 登记到 registry，供插件定位。

        路径遍历的根由 `set_roots_provider` 提供：这里返回各业务页，
        让 `home/GreetingCard[0]/QLabel[1]` 这类路径能解析。
        """
        reg = self.ui_registry
        if reg is None:
            return
        from core import ui_ids
        try:
            ui_ids.register_shell(reg, self)
            names = ui_ids.register_home(reg, self.home_page)
            reg.set_roots_provider(self._ui_roots)
            append_log("info", "ui", "已登记 %d 个界面元素 id（主页）" % names)
            # 界面就绪：重放插件在 setup() 期间排队的 api.ui 操作。
            # 装配顺序是「先加载插件、后建窗口」，插件 setup 时元素表还是空的，
            # 那些调用被排队到这里才真正生效。
            pending = len(getattr(reg, "_on_ready", []))
            reg.mark_ready()
            if pending:
                append_log("info", "ui", "界面就绪，已重放 %d 项插件界面修改" % pending)
        except Exception as e:
            append_log("warn", "ui", "登记界面元素失败：%r" % (e,))

    def _ui_roots(self):
        """路径遍历的根容器：各业务页（其 objectName 即路径首段）。"""
        out = []
        for key, page in self._nav.pages.items():
            if page is None:
                continue
            if not page.objectName():
                page.setObjectName(key)
            out.append(page)
        return out

    def _build_titlebar(self):
        """自定义标题栏：最小化 / 最大化 / 关闭三键。

        ## ⚠ 为什么用 `TransparentHost` 而不是裸 `QWidget`

        裸 `QWidget` 会用 palette 的 Window 色填充自己。实测在主窗口里
        QSS 的 `background:transparent`、`setAutoFillBackground(False)`、
        甚至覆盖实例 `paintEvent` **都压不住**——渲染出来是固定的
        `#6d7073`，横跨整个标题栏，成为"调面板不透明度没反应、
        背景图看不见"的最后一处遮挡。

        `TransparentHost` 是**自带 paintEvent 的自绘控件**，Qt 对它
        不会走 palette 自动填充路径。项目里 `MaterialCard` 同理且
        已验证可靠。
        """
        from ui.transparent_host import TransparentHost

        self.titlebar = TransparentHost(object_name="TitleBar",
                                        height=self._TITLEBAR_H)
        troot = QHBoxLayout(self.titlebar)
        troot.setContentsMargins(8, 0, 8, 0)
        troot.setSpacing(8)
        troot.addStretch(1)

        self._min_btn = QPushButton("\u2212")          # −
        self._min_btn.setObjectName("TitleButton")
        self._min_btn.setFixedSize(40, 30)
        self._min_btn.setCursor(Qt.PointingHandCursor)
        self._min_btn.clicked.connect(self.showMinimized)

        self._max_btn = QPushButton("\u25a1")          # □
        self._max_btn.setObjectName("TitleButton")
        self._max_btn.setFixedSize(40, 30)
        self._max_btn.setCursor(Qt.PointingHandCursor)
        self._max_btn.clicked.connect(self._toggle_maximize)

        self._close_btn = QPushButton()
        self._close_btn.setObjectName("TitleClose")
        self._close_btn.setFixedSize(34, 30)
        self._close_btn.setCursor(Qt.PointingHandCursor)
        self._close_ico = icon_label("close", 14, self.theme.text)
        cb_layout = QHBoxLayout(self._close_btn)
        cb_layout.setContentsMargins(0, 0, 0, 0)
        cb_layout.addStretch(1)
        cb_layout.addWidget(self._close_ico)
        cb_layout.addStretch(1)
        self._close_btn.clicked.connect(self.close)

        troot.addWidget(self._min_btn)
        troot.addWidget(self._max_btn)
        troot.addWidget(self._close_btn)
        return self.titlebar

    def _make_nav_item(self, icon_name, text):
        return _NavItem(icon_name, text, self.theme)

    def _title_btn_rects(self):
        """三个标题栏按钮在窗口坐标系中的矩形（用于 WM_NCHITTEST 排除点击）。"""
        return [QRect(btn.mapTo(self, QPoint(0, 0)), btn.size())
                for btn in (self._min_btn, self._max_btn, self._close_btn)]

    def _build_pages(self):
        """创建业务页并挂进内容栈。
        ## 为什么除了首页都改成懒加载

        实测：8 个页面全建要 **2.6~3.3 秒**，占启动总时间的 60%~70%。
        其中最贵的是设置页（1645ms）和关于页（482ms）。

        但用户开机第一眼看的是首页，其余页面大多是"偶尔点一次"。
        全量预建等于让所有人每次启动都付这个代价。

        现在只有首页立即构造，其余在**第一次切过去**时构造。
        没点开的页面永远不建，连内存也省。

        ⚠ 有几点需要照顾（都已处理）：
          * `self.settings_page` / `self.about_page` 等属性被别的模块直接引用
            （例如 `_schedule_auto_update` 访问 about_page）——所以用
            `_page(key)` 统一访问器，取的时候会触发懒加载；
          * 页面构造要 `self.theme`，主题可能在页面建好之前就切换了——
            物化时用**当前**主题，而不是构造闭包时捕获的旧值。
        """
        def _settings_page():
            """设置页工厂：构造后注入 state。

            设置页的「推荐」分组要显示学习进度、提供重置按钮，
            这些都依赖 UserState。但 SettingsPage 构造函数只收 config
            （保持它的可测试性），所以在这里补注。
            """
            page = SettingsPage(self.config)
            page._app_state = self.state
            # 构造时 refresh_from_config 已经跑过一轮，那时 _app_state 还没注入，
            # 推荐统计是空的。这里补刷一次（只是个 Label 赋值，开销可忽略）。
            try:
                page._refresh_rank_stats()
            except Exception:
                pass
            return page

        def _appearance_page():
            """外观页工厂：接统一入口 AppearanceController。

            所有读写都走 controller（见 ui/appearance.py），
            不直接改 config——这样"改透明度把材质带歪"从机制上被杜绝。
            """
            from ui.pages.appearance_page import AppearancePage

            page = AppearancePage(
                self.appearance_ctrl, self.theme,
                on_apply=self._on_appearance_applied)
            # 精确通道：外观页会明确告诉"改了哪些键、影响哪个界面"，
            # 宿主照做，不再靠 diff 推断（见 core/config_bus.py）
            page._on_apply_scoped = self._on_appearance_scoped
            page._theme_preview_cb = self._appearance_theme_preview
            # 主题编辑器保存后必须强制重载（色板已写盘，不能靠 diff 判断）
            page._force_reload_cb = self._force_reload_theme
            # 「管理主题…」跳到主题市场页（两处职责分开，见该页说明）
            page._nav_cb = self._set_page
            # 换材质种类时走「后退 + 遮罩」过渡，与换肤体感一致
            page._animated_apply = self.apply_material_with_fade
            # 拖动滑块的**实时预览**：只让窗口按新参数重绘，不落盘。
            # 以前拖动时界面毫无反应（要到松手才应用一次），手感像坏了一半。
            page._host_refresh = self._live_refresh_appearance
            page.refresh_from_controller()
            return page

        def _themes_page():
            """主题市场页。

            「应用」按钮的语义：把选中的主题设为当前 `theme_preset`。

                内置主题（classic/midnight/…）→ 直接切 preset
                自定义主题                    → 先把它写成当前 custom
                                                 色板，再切到 custom

            后者沿用既有的 custom 机制，不新增配置项。
            """
            from ui.theme_market import ThemeMarketPage

            page = ThemeMarketPage(
                self.config, self.theme,
                on_apply=self._apply_market_theme)
            return page

        self._lazy_factories = {
            "library": lambda: LibraryPage(self.data, state=self.state),
            "custom": lambda: CustomKaomojiPage(self.user_kao, self.theme),
            "triggers": lambda: TriggerPage(self.triggers, self.theme),
            "usage": lambda: UsageStatsPage(self.state, self.theme),
            "search": lambda: SearchPage(self.data, self.user_kao,
                                         self.theme.name),
            "settings": _settings_page,
            "appearance": _appearance_page,
            "themes": _themes_page,
            "about": lambda: AboutPage(self.config, self.state,
                                       self.save_config, self.open_log),
        }

        # 首页立即建：它是启动后的默认页
        self.home_page = HomePage(self.config, self.state, self.user_kao,
                                  self.triggers, self.data)
        self._nav.register_page("home", self.home_page)

        # 其余页面登记为懒加载
        for key, factory in self._lazy_factories.items():
            self._nav.register_lazy_page(key, factory)

        # 开发者模式标签页：**懒加载**，与业务页同样按需创建。
        #
        # 它有 131~180 个控件（是所有页面里最多的），而绝大多数用户
        # 一辈子不会打开它。留着它白白拖慢每次主题切换
        # （实测：移除后 setStyleSheet 从 647ms 降到 442ms）。
        if self.config.get("developer_mode", False):
            self._nav.add_nav_item("developer", "开发者", "code")
            self._nav.register_lazy_page("developer", self._build_dev_page)
        # 插件页：**正式功能**，只要有 PluginManager 就创建
        self.plugin_page = None
        if self.plugins is not None:
            from ui.pages import PluginPage
            self.plugin_page = PluginPage(self.plugins, self.theme.name)
            self._nav.register_page("plugin", self.plugin_page)
        # 插件集合变化（启用/停用/重载/重扫）时刷新库页分类与插件页列表
        if self.plugins is not None:
            self.plugins.changed.connect(self._on_plugins_changed)
            # UI 登记项变化（注册/注销设置面板、独立页）时同步界面
            self.plugins.ui_changed.connect(self._nav.sync_plugin_pages)
            self._nav.sync_plugin_pages()

    #: 懒加载页面 key -> 对外属性名（外部模块直接访问这些属性）
    #: 页面 key -> 对外属性名。
    #:
    #: ⚠ 方向是 **key → attr**。`__getattr__` 里要反查
    #: （用属性名找 key），别再写反了。
    _LAZY_ATTRS = {
        "library": "library_page",
        "custom": "custom_page",
        "triggers": "trigger_page",
        "search": "search_page",
        "settings": "settings_page",
        "about": "about_page",
    }
    #: 反查表：属性名 -> key（由上面自动生成，避免两处维护）
    _LAZY_BY_ATTR = {v: k for k, v in _LAZY_ATTRS.items()}

    def has_page(self, key):
        """这个页面**是否已经构造出来**（懒加载页面在没点开前返回 False）。"""
        return key in self._nav.pages

    def _existing_page(self, key):
        """取页面——**只返回已经存在的**，绝不触发懒加载。

        与 `_page()` 的区别就是这一点，非常关键：

        * `_page(key)`：不存在就当场构造（适合"用户点了这个标签"的路径）
        * `_existing_page(key)`：不存在就返回 None（适合"顺手同步一下
          已经开着的页面"的路径）

        在换肤、配置刷新这类会频繁调用的路径上误用 `_page()`，
        会把用户没打开过的页面一并建出来，白花 300~400ms。
        """
        return self._nav.pages.get(key)

    def _page(self, key):
        """取某个页面，必要时先把它构造出来。

        外部模块（如 app_runtime）会直接访问 `self.settings_page` 这类属性。
        为了不破坏这些调用方，`__getattr__` 会兜底把属性名映射回页面 key
        并触发懒加载——见 `_LAZY_ATTRS`。
        """
        page = self._nav.pages.get(key)
        if page is None:
            self._nav._materialize(key)
            page = self._nav.pages.get(key)
            if page is not None:
                self._install_hover_feedback(page)
        return page

    def _install_hover_feedback(self, widget):
        """给页面里的按钮装上平滑的悬停过渡。

        在**页面首次物化时**统一装一次：项目里有 60+ 处 `QPushButton(...)`，
        逐个改造不现实；这样新页面也自动覆盖到。
        """
        try:
            from ui.hover_feedback import install_hover_faders

            install_hover_faders(widget)
        except Exception:
            pass

    def __getattr__(self, name):
        """让 `self.about_page` 这类懒加载属性在第一次访问时自动物化。

        ⚠ 只在**正常属性查找失败**时才被调用，所以已存在的属性不受影响。

        ⚠ `_LAZY_ATTRS` 是**类属性**，不能用 `self.__dict__.get(...)` 取
        （实例字典里没有）。直接走 `type(self)` 取，并且要避开对
        未初始化实例的递归访问。
        """
        # 反查表：属性名 -> 页面 key
        by_attr = getattr(type(self), "_LAZY_BY_ATTR", None)
        if by_attr:
            key = by_attr.get(name)
            if key is not None:
                # ⚠ 这里**不能调 self._page()**：_page 内部会访问 self._nav，
                # 而 _nav 也不存在时会再次触发 __getattr__，无限递归。
                # 直接走 __dict__ 拿，拿不到就说明实例还没初始化完。
                nav = self.__dict__.get("_nav")
                if nav is not None:
                    page = nav.pages.get(key)
                    if page is None:
                        nav._materialize(key)
                        page = nav.pages.get(key)
                    if page is not None:
                        return page
        raise AttributeError(
            "%r object has no attribute %r" % (type(self).__name__, name))

    def _build_dev_page(self):
        """构造开发者页（懒加载：第一次切到它时才调用）。"""
        from ui.dev import DevPage

        page = DevPage(
            self.dev_refs, self.config, self.save_config, self.theme.name)
        page.developer_mode_disabled.connect(self._disable_dev_tab)
        page.test_features_changed.connect(self._on_test_features_changed)
        self.dev_page = page
        return page

    def _wire_page_signals(self):
        """连接页面信号。

        ⚠ 页面是**懒加载**的：除首页外，其余页面在启动时还不存在。
        这里不能直接 `self.library_page.xxx` —— 那会触发物化，
        把刚省下的构造时间又花回去。

        改成：首页立即连；其余在 `page_created` 里按 key 补连。
        """
        self.home_page.nav_request.connect(self._set_page)
        self.page_created.connect(self._on_page_created_wire)

    def _on_page_created_wire(self, key):
        """某个懒加载页面刚建好——补连它的信号。"""
        page = self._nav.pages.get(key)
        if page is None:
            return
        try:
            if key in ("library", "search"):
                page.selected.connect(self.output_selected.emit)
            elif key == "settings":
                page.config_applied.connect(self._on_settings_applied)
            elif key == "about":
                # 连点版本号解锁开发者模式后，实时添加「开发者」标签
                page.developer_mode_enabled.connect(
                    self._nav.enable_dev_tab)
        except Exception:
            import traceback
            traceback.print_exc()

    # ==================================================================
    # 页面调度（转发给 NavController，保留原方法名以免破坏调用方）
    # ==================================================================
    def _set_page(self, key, animate=True):
        self._nav.set_page(key, animate)
        # 懒加载的页面在这里才被造出来——统一补装悬停过渡。
        #
        # ⚠ 必须延迟到下一轮事件循环：页面刚构造时，内部一些按钮还挂在
        # 尚未布局完成的子容器里，`findChildren` 抓不全（实测 14 个只抓到 4 个）。
        # singleShot(0) 让布局先跑完，再扫一次。
        from PySide6.QtCore import QTimer as _QTimer

        page = self._nav.pages.get(key)
        _QTimer.singleShot(0, lambda p=page: self._install_hover_feedback(p))

    def on_page_shown(self, key):
        """页面切到前台后的刷新钩子。"""
        # 通知插件：页面切换了。
        #
        # 插件常用它做进到某页才加载数据这类懒初始化——
        # 之前没有这个事件，只能靠定时器猜时机。
        try:
            if getattr(self, "plugins", None) is not None:
                self.plugins.emit("page_changed", key)
        except Exception:
            pass
        if key == "home":
            self.home_page.refresh_stats()
        elif key == "search":
            page = self._page("search")
            if page is not None:
                page.focus_query()

    def _add_nav_item(self, key, title, icon, nav_layout=None):
        return self._nav.add_nav_item(key, title, icon, nav_layout)

    def _remove_nav_item(self, key, nav_layout=None):
        return self._nav.remove_nav_item(key, nav_layout)

    def _sync_plugin_pages(self):
        self._nav.sync_plugin_pages()

    def _sync_plugin_tab(self):
        self._nav.sync_plugin_tab()

    def _enable_dev_tab(self):
        self._nav.enable_dev_tab()

    def _disable_dev_tab(self):
        """关闭开发者模式：置 config 标志为 false 并保存，实时移除标签页，跳回设置页。"""
        if not self._developer_mode:
            return
        self._developer_mode = False
        self.config["developer_mode"] = False
        # 关闭开发者模式时连带关闭「测试模式」：测试功能总开关只存在于开发者页，
        # 关掉开发者模式应一并关掉测试模式，否则测试功能会逃逸到正式环境。
        # use_test_features=False 后，下方 save_config 会按 TEST_FEATURE_DEFAULTS
        # 把仍在测试中的功能项强制归位默认值。
        self.config["use_test_features"] = False
        # 同步清空关于页的开发者模式状态，否则它仍记着 developer_mode=True，
        # 再次连点版本号会被短路、不再发出 developer_mode_enabled，无法二次进入。
        # （懒加载：页面没建过就不用清，它的闭包每次读的都是最新 config）
        _about = self._existing_page("about")
        if _about is not None:
            _about.reset_developer_mode()
        self._nav.disable_dev_tab()
        # ⚠ **不再卸载插件**：插件已是正式功能，与开发者模式无关。
        # 历史：插件曾在测试门控下，关闭开发者模式时必须 unload，才能让它通过
        # api.ui 做的界面修改回滚（否则"插件插的东西还留在界面上"）。
        # 现在插件不归测试模式管，这里自然也不需要动它。
        # 跳回设置页（保留与进入一致的淡入动画体验）
        self._set_page("settings")
        # 保存放到 UI 更新之后：即使落盘异常，也不能让页签继续显示在界面上。
        if self.save_config:
            try:
                self.save_config(self.config)
            except Exception:
                pass
        # 落盘后同步让设置页重新评估测试项可见性，与开发者页切换开关走同一刷新路径
        self._on_test_features_changed()

    def _unload_all_plugins(self):
        """卸载所有已加载插件（连带回滚它们做的界面修改）。

        关闭测试模式时必须调用：插件虽然被配置门控"禁用"了，但如果已经在内存里
        加载，它的回调与界面修改仍然生效。`unload()` 会走 `_detach`，
        而 `_detach` 里包含 `MutatorHub.rollback(plugin_id)`。
        """
        if self.plugins is None:
            return 0
        n = 0
        try:
            loaded = [pid for pid, rec in list(self.plugins.plugins.items())
                      if rec.get("state") == "loaded"]
        except Exception:
            return 0
        for pid in loaded:
            try:
                self.plugins.unload(pid)
                n += 1
            except Exception:
                pass
        if n:
            try:
                append_log("info", "plugins",
                           "测试模式关闭：已卸载 %d 个插件并回滚其界面修改" % n)
            except Exception:
                pass
        return n

    def _on_plugins_changed(self):
        """插件集合变化：库页分类与插件页列表需要重建。"""
        lib = self._existing_page("library")
        if lib is not None:
            try:
                lib.reload_categories()
            except Exception:
                pass
        if self.plugin_page is not None:
            self.plugin_page.refresh()

    # ==================================================================
    # 主题与配置
    # ==================================================================
    def _apply_theme(self):
        t = self.theme
        ss = t.style_sheet(glass=self._material_on())
        surface = self._adjusted_content_surface()
        # QSS 重贴会让窗口内所有控件重新 polish：本窗实测 setStyleSheet ≈170ms，
        # 内容区再贴一次 ≈130ms。设置页任何一处改动都会走 apply_config → 这里，
        # 若不做幂等短路，改个滑块也要白卡 300ms。样式串与内容区表面色都没变时
        # 直接跳过这两步重贴，后面的控件级刷新（廉价）照常执行。
        if ss != self._theme_ss or surface != self._content_surface:
            self._theme_ss = ss
            self._content_surface = surface
            self.setStyleSheet(ss)
            # 内容区表面较侧栏略实，形成 Win11 设置式层次（半透明以透出亚克力）。
            # 关键：content 必须应用「完整」主题 QSS，否则它的 setStyleSheet 会切断
            # 主窗口全局 QSS 的级联，导致其内部子页的 QPushButton#AccentButton、
            # 滑块、开关等收不到样式（浅色模式下白底白字不可见）。
            self._refresh_content_sheet()
            # 子页的自定义控件同样是全量重贴 QSS（实测 ≈50ms），只有主题真变了才需要。
            self._apply_theme_to_pages(t)
        # 下面几步都是「把值写回小控件」，幂等——值没变就别重设样式表，
        # 否则每次 setStyleSheet 都会让该控件及其子控件重新 polish。
        if self.sidebar.styleSheet() != _SIDEBAR_SS:
            self.sidebar.setStyleSheet(_SIDEBAR_SS)
        recolor(self._close_ico, t.text)
        for btn in (self._min_btn, self._max_btn):
            want = "color:%s;" % t.text_secondary
            if btn.styleSheet() != want:
                btn.setStyleSheet(want)
        # 导航项刷新主题
        for _, item in self._nav.nav_items:
            item.update_theme(t)
        # 把「已解析」的主题名同步给插件管理器，供插件弹窗/消息框取深浅色
        if self.plugins is not None:
            try:
                self.plugins.set_theme_name(t.name)
            except Exception:
                pass
        self._update_backdrop()
        self.update()

    def _live_refresh_appearance(self):
        """拖动外观滑块时的**实时预览**：只重绘，不落盘、不走 apply_settings。

        与 `refresh_visuals()` 的区别只在语义归属：这个方法是给
        `AppearancePage._host_refresh` 用的钩子，入口写成一个具名方法
        而不是让页面自己摸 `self.update()`，这样页面不需要知道
        主窗口内部有没有卡片缓存要清。

        ⚠ 这里**不能**调 `apply_config()`：它要重贴 QSS（1~2.5 秒），
        拖动中每来一格都等这么久，就是"滑块拖起来像幻灯片"的成因。
        """
        try:
            self.refresh_visuals()
        except Exception:
            pass

    def refresh_visuals(self):
        """只重绘、不重贴 QSS / 不刷子页。

        用于「仅影响绘制」的配置变更（如 `panel_alpha` 不透明度）。
        走完整的 `apply_config()` 会重贴 QSS 并刷新所有子页，实测 ≈320ms；
        这类改动下一帧就能反映新值。

        ⚠ 内容区表面色（`content_surface`）随 panel_alpha 变化，但**不能**
        在这里调 `_refresh_content_sheet()` —— 它会把完整主题 QSS（几百条规则）
        重贴到内容区，实测 **348ms**，拖动滑块时每一档都会卡。改为只更新
        `ContentArea` 那一条规则（见 `_patch_content_surface`）。
        """
        surface = self._adjusted_content_surface()
        if surface != self._content_surface:
            self._content_surface = surface
            self._patch_content_surface(surface)
        self.update()
        # ⚠ 子控件不会因为窗口 update() 自动重绘。
        #
        # 卡片的玻璃底是按「背后那块背景」裁出来的，材质一变它就必须
        # 重新裁——但卡片自己不知道配置变了。这里显式清掉它们的缓存
        # 再让它们重绘。
        self.invalidate_material_cards()

    def apply_material_with_fade(self, apply_fn):
        """切换材质时套用与换肤同样的「后退 + 遮罩」过渡。

        ## 为什么需要

        材质重算即使优化到 25~90ms，卡片逐一重绘 + 整窗合成仍有可感停顿；
        而用户已经习惯了换肤有过渡动画，材质切换却是"突然卡一下就好了"，
        体感很差。

        复用 `ThemeFader` 让两者行为一致：遮罩升起 → 后台重算 → 淡出。

        :param apply_fn: 真正应用材质变更的函数（可以是生成器）
        """
        try:
            self._theme_fader.run(
                apply_fn, dark=bool(getattr(self.theme, "dark", False)))
        except Exception:
            # 动画失败就同步执行，不能因为过渡问题让设置不生效
            try:
                fn = apply_fn
                gen = fn()
                if hasattr(gen, "__iter__"):
                    for _ in gen:
                        pass
            except Exception:
                pass

    def invalidate_material_cards(self):
        """清空所有卡片/内部元素的玻璃缓存并请求重绘。

        材质参数（类型/强度/饱和度/亮度/暗化）变化后必须调用：
        卡片缓存的是裁剪好的背景图，不失效就会继续显示旧材质。
        """
        try:
            from ui.pages._scaffold import MaterialCard

            for card in self.findChildren(MaterialCard):
                card._mat_cache = None
                card._mat_key = None
                card.update()
        except Exception:
            pass
        # 窗口自己的合成图也要重算
        self._composed_cache = None
        self._composed_key = None

    def _patch_content_surface(self, surface):
        """更新内容区表面背景色（自绘，不走 QSS）。

        **为什么不用样式表**：`setStyleSheet` 会让整棵子树重新 polish ——
        内容区有 7 个页面、几百个控件，实测 **260ms**。拖动不透明度滑块
        逐档触发就是"一卡一卡"的直接原因。

        改成 `AnimatedStackedWidget.set_surface()` 自绘后，一次更新是
        「设个 QColor + update()」，亚毫秒级。
        """
        try:
            self.content.set_surface(surface)
        except Exception:
            # 极端情况（老控件）退回全量重贴，保证功能不乱
            self._refresh_content_sheet()

    def apply_config(self, config):
        """外部配置变更后刷新窗口主题与内部页。

        主题**真的变了**时，用一次淡入淡出把突变藏起来（见
        `ui/theme_fade.py`）：淡出 → 换主题 → 淡入。

        其它配置项变化（比如不透明度）不涉及配色跳变，直接应用。

        ⚠ 如果调用方（`AppRuntime._apply_theme_with_fade`）已经把
        换肤动作包在自己的淡出里，会设置 `_in_theme_fade` 标记，
        这里就不要再套一层动画（否则会淡出两次、肉眼可见地闪）。
        """
        # 主题是否真的变了：比较 controller 的当前色板，而不是自己算指纹。
        #
        # 重构前这里有独立的 `_theme_signature`，和 app 的 `_applied_style`、
        # picker 的 `_theme_obj` 各自维护——三份缓存必然不同步。
        # 现在只有 controller 一份真相，这里只比较它的输出。
        old_key = getattr(self, "_theme_key", None)
        new_key = self._theme_key_of(self.theme_ctrl)
        # dark 参数只决定遮罩颜色，用解析后的明暗
        new_mode = resolved_mode_of(config)
        _do = lambda: self._apply_config_now(config)      # noqa: E731
        if getattr(self, "_in_theme_fade", False):
            _do()
            return
        if old_key is not None and old_key != new_key:
            self._theme_fader.run(_do, dark=(new_mode == "dark"))
        else:
            _do()

    @staticmethod
    def _theme_key_of(ctrl):
        """controller 当前主题的轻量指纹（只取影响配色的几个键）。"""
        try:
            p = ctrl.current_palette()
            return (p.get("mode"), p.get("preset"), p.get("bg"),
                    p.get("card"), p.get("accent"))
        except Exception:
            return None

    def _apply_config_now(self, config):
        """真正执行配置应用（不含过渡动画）。"""
        self.config = config
        # 主题的唯一真相是 controller。窗口收到新配置时要不要"推给它"，
        # 取决于 controller 是否由**自己拥有**：
        #
        #   * 独立使用（测试、单独跑窗口）：`_owns_theme_ctrl` 为 True，
        #     窗口就是唯一驱动者，必须把 config 推给 controller，
        #     否则 controller 永远停在初始配置上（换主题无效）。
        #   * AppRuntime 注入：config 由 AppRuntime 统一推给 controller，
        #     窗口只是消费者。此时**不能**再推——否则会覆盖预览态
        #     （预览广播 → 这里 apply_config → 推配置 → 预览被清掉）。
        if self._owns_theme_ctrl:
            try:
                self.theme_ctrl.set_config(config, notify=False)
            except Exception:
                pass
        self.theme = self.theme_ctrl.current()
        self._theme_key = self._theme_key_of(self.theme_ctrl)
        self._acrylic_on = _has_dwm
        self._shadow_color = parse_color(self.theme.shadow_color)
        self._apply_theme()
        # 让关于页/设置页始终指向统一窗口的权威配置字典：
        # 设置页每次 _on_apply 会替换自己的 self.config 为新副本，这里重新指向
        # 同一份唯一权威字典，避免 developer_mode 在页间读不一致（二次解锁失效）。
        #
        # ⚠ **必须用 `_existing_page()`，不能用 `_page()`**：
        # `_page()` 的语义是"不存在就创建"，在换肤路径上调用会把用户
        # 根本没打开过的设置页/关于页当场构造出来（各约 300~400ms），
        # 白白拖慢每次主题切换。实测切一次主题因此多花 379ms。
        # 没建过的页面在物化时直接用构造参数里的 config（同一个 dict），
        # 本来就是权威字典，不需要在这里补。
        _settings = self._existing_page("settings")
        if _settings is not None:
            _settings.config = config
            _settings.refresh_from_config()
        _about = self._existing_page("about")
        if _about is not None:
            _about.config = config
        # 测试功能可见性可能随外部应用配置变化（如关闭测试模式），同步插件页显隐
        pages_before = set(self._nav.pages)
        self._sync_plugin_tab()
        if set(self._nav.pages) != pages_before:
            # 页面集合变了才需要补刷：新增/移除的页是 _apply_theme() 之后才挂进来的。
            # 常规 apply_config 里 _apply_theme() 已经刷过一遍，再来一次纯属浪费
            # （实测每次多花 ≈50ms，加在热键录制「完成」这种高频路径上很致命）。
            self._apply_theme_to_pages(self.theme)
            self._update_backdrop()

    def _apply_theme_to_pages(self, t):
        """把主题广播给所有暴露 set_theme 的子页，避免多处各写一遍。"""
        # 插件扩展页：先重垫「完整主题 QSS + 插件自定义」（幂等），保证原生控件
        # 的深浅色规则始终最新；随后页面的 set_theme(theme)（若有）再做额外定制。
        for w in list(self._nav.plugin_pages.values()):
            try:
                apply_child_theme(w, t)
            except Exception:
                pass
        for page in self._nav.pages.values():
            if hasattr(page, "set_theme"):
                page.set_theme(t)

    def _on_settings_applied(self, new_cfg):
        self.config_applied.emit(new_cfg)

    # ---------- 外观页回调 ----------
    def _on_appearance_applied(self, new_cfg=None):
        """外观页改了任何一项：把**目标配置快照**交给宿主落盘 + 重绘。

        ⚠ 必须传 `new_cfg`（appearance_ctrl.changes_for() 算出来的），
        不能传 `dict(self.config)`。

        原因：`AppearanceController.update()` 已经**不再直接改** config
        （那样宿主的 `apply_settings` 比对不出差异，切主题会静默失效）。
        如果这里再传 `dict(self.config)`，那还是旧值，等于什么都没做。
        """
        try:
            self.config_applied.emit(dict(new_cfg or self.config))
        except Exception:
            pass

    def _apply_market_theme(self, preset_id):
        """主题市场点「应用」：切换主窗口当前主题。

        :param preset_id: 内置预设 id（"midnight"）或收藏主题 id（"t-..."）

        ## 收藏主题直接写 id，不写全局色板

        最初版本是"把收藏主题的色板写成全局 custom，再切到 custom"。
        那样会让**所有**界面一起变，包括那些设了独立配置的——用户
        只想要主窗口换个样子，结果候选条也跟着变了。

        现在 `resolve_palette()` 已经认识主题库（`_library_preset`），
        直接把收藏主题的 id 写进 `theme_preset` 就行：

            主配置 preset = "t-xxx"   → 主窗口用它
            候选条覆盖层不动          → 候选条保持原样
        """
        try:
            self._appearance_set_preset(preset_id or "classic")
            return True
        except Exception:
            return False

    def _appearance_set_preset(self, preset_id):
        """把 `theme_preset` 应用到配置并重绘（走精确配置通道）。

        ## ⚠ 必须写进主题包，不能只写顶层键

        `core/theme_profile.get_profile()` 会**忽略**顶层的
        `config["theme_preset"]`——它以 `theme_profile` 字典为唯一真相
        （见该模块的说明）。只写顶层键的结果是：

            config["theme_preset"] = "midnight"      ← 看着改了
            get_profile(cfg)["theme_preset"] == 旧值  ← 实际没改
            → 界面纹丝不动

        所以这里用 `set_profile()` 写入主题包，再交给配置通道去落盘+重绘。
        """
        from core.theme_profile import get_profile, set_profile

        prof = get_profile(self.config)
        prof["theme_preset"] = str(preset_id or "classic")
        target = dict(self.config)
        set_profile(target, prof)
        delta = {"theme_profile": target.get("theme_profile"),
                 "theme_preset": target.get("theme_preset")}

        try:
            from core import config_bus as CB

            scopes = [CB.THEME, CB.SURFACE]
            rt = getattr(self, "runtime", None) or getattr(
                self, "_runtime", None)
            fn = getattr(rt, "apply_config_change", None)
            if callable(fn):
                fn(delta, scopes=scopes, surface="main")
                return
        except Exception:
            pass
        # 退化：老路径
        try:
            merged = dict(self.config)
            merged.update(delta)
            self.config_applied.emit(merged)
        except Exception:
            pass

    def _on_appearance_scoped(self, delta, scopes, surface):
        """外观页的精确变更：转给宿主的 pply_config_change。

        :param delta: 增量键值（只含真正变化的）
        :param scopes: 影响范围（core.config_bus 的常量）
        :param surface: 影响哪个界面

        ## 为什么不再发 config_applied

        那条路靠 diff 判断，对 surface_overrides 这种嵌套结构不可靠：
        顶层字典对象没变、里面的值变了，diff 判不出来 —— 于是
        "改了候选条却完全不刷新"，甚至顺带把主窗口也换了一次肤。

        这里直接走显式通道，宿主照着 scopes 做，不看 diff。
        """
        try:
            rt = getattr(self, "runtime", None) or getattr(
                self, "_runtime", None)
            fn = getattr(rt, "apply_config_change", None)
            if callable(fn):
                fn(delta, scopes=scopes, surface=surface)
                return
        except Exception:
            pass
        # 兜底：拿不到 runtime 时（独立构造的窗口 / 测试）只合并进本地
        # 配置并发信号，不做额外的失败动作。
        #
        # ⚠ 这里不能抛异常：以前失败会让 crash_guard 弹窗，
        # 在测试里表现为"切换页面后多出游离顶层窗口"。
        try:
            if delta:
                self.config.update(delta)
            self.config_applied.emit(dict(self.config))
        except Exception:
            pass

    def _force_reload_theme(self):
        """强制重新加载主题（绕开差异比对）。

        ## 为什么不能走 `config_applied` → `apply_settings`
        主题编辑器保存时，色板已经写到 `themes.json`。如果当前
        preset 本来就是 `custom`，配置里的 `theme_preset` 没有变化，
        `apply_settings` 的 diff 为空 → 不重载 → 用户改的强调色
        完全看不见（实测：编辑器点确定后 apply_settings 调用 0 次）。

        所以这里直接让 controller rebuild，并广播新主题。
        """
        try:
            ctrl = getattr(self, "theme_ctrl", None)
            if ctrl is None:
                return
            ctrl.set_config(self.config, notify=True)
        except Exception:
            pass

    def _appearance_theme_preview(self, cfg, palette=None):
        """外观页里主题编辑器的实时预览转交给宿主（AppRuntime）。"""
        cb = getattr(self, "_theme_preview_cb", None)
        if cb is not None:
            try:
                cb(cfg, palette)
                return
            except Exception:
                pass
        # 独立使用时没有宿主：直接换主题对象重绘
        try:
            if palette is not None:
                from ui.theme_manager import build_theme

                saved = self.config.get("theme_preset")
                self.config["theme_preset"] = "custom"
                try:
                    self.theme = build_theme(self.config,
                                             preview_palette=palette)
                finally:
                    if saved is None:
                        self.config.pop("theme_preset", None)
                    else:
                        self.config["theme_preset"] = saved
                self._apply_theme()
        except Exception:
            pass

    def _on_test_features_changed(self):
        """开发者页切换「测试功能」总开关后，让设置页重新评估测试项的可见性。

        use_test_features 已由 dev_page 写入共享 config 并存盘，这里仅把最新
        配置同步给设置页并刷新可见性，避免整页重排带来的额外开销。

        ⚠ **不再卸载插件**：插件已成为正式功能，关闭测试模式不应影响它。
        （历史：插件曾在测试门控下，关闭时必须 unload 才能回滚其界面修改。）
        """
        _settings = self._existing_page("settings")
        if _settings is not None:
            _settings.config = self.config
            _settings.apply_test_feature_visibility()
        self._sync_plugin_tab()

    # ---------- 面板基底 / 内容区表面（按 panel_alpha 缩放） ----------
    def _adjusted_content_surface(self):
        """根据 panel_alpha 调整内容区表面透明度。"""
        r, g, b, a = _rgba_parts(self.theme.content_surface)
        alpha = float(self.config.get("panel_alpha", 0.92))
        return _rgba_str(r, g, b, max(0.0, min(1.0, a * alpha)))

    def _refresh_content_sheet(self):
        """刷新内容区表面色。

        ## 关于「content 要不要单独贴完整 QSS」

        历史注释说：`content` 自身 `setStyleSheet` 会切断主窗口全局 QSS
        的级联，所以必须把完整主题 QSS 一并设给它。

        **实测证明这个担心不成立**：

        * `AccentButton` 的 palette 在"贴完整 QSS"与"清空"两种状态下
          完全相同（文字色与强调色底均未变）；
        * 像素级渲染也一致（按钮中心采样色相同，尺寸不变）。

        所以那段重复贴是白花的——实测单次约 300ms，而
        `app.setStyleSheet()` 已经把同样的规则覆盖到了 content 及其子树。

        现在改为：**只在 content 残留了旧样式时才清空它**（保证级联通路
        干净），不再重复贴整串 QSS。

        表面色仍走自绘（`AnimatedStackedWidget.set_surface`），
        它随不透明度滑块频繁变化，不能进 QSS。
        """
        try:
            # 清掉可能残留的旧样式：让主窗口的全局 QSS 自然级联下来。
            # ⚠ 判断长度而不是无条件调用——`setStyleSheet("")` 本身也会
            # 触发一次重算，样式已经是空的时候就别碰。
            if self.content.styleSheet():
                self.content.setStyleSheet("")
        except RuntimeError:
            pass
        self.content.set_surface(self._adjusted_content_surface())

    def _material_on(self):
        """背景材质是否启用（总开关 + 有实际内容）。

        材质关着时用纯主题色——最省资源，也避免模糊计算的 40~120ms 开销。

        判定收敛到 `ui.material_composer.material_active()`。这里只负责
        把「本界面生效的参数」（含表面覆盖层）取出来喂给它。
        """
        from ui.material_composer import material_active
        from ui.window_material import background_path

        try:
            from core.theme_profile import resolve

            return material_active(resolve(self.config, "main"),
                                   background_path())
        except Exception:
            return False

    def _material_paint_params(self):
        """给内部元素（卡片/输入框）用的材质参数；材质关闭时返回 None。

        :return: `(material_type, strength, tint_color, radius)` 或 None

        卡片自己不会读配置（它是通用控件，页面各处都在用），
        而是问**窗口**要参数——这样"材质开关"只有一个判断点。

        ## tint 用 rgba 而不是纯色

        卡片底色要半透明才能透出背后的背景。这里直接返回主题 card 色
        对应的 rgba（alpha 由主题给），卡片再自行做可读性保底。
        """
        if not self._material_on():
            return None
        mat = str(self.config.get("material_type", "none") or "none").lower()
        strength = int(self.config.get("material_strength", 55))
        if mat == "none":
            # 只设了背景图、没选材质：卡片用最轻的磨砂质感
            mat = "frosted"
            strength = min(strength, 35)
        try:
            from ui.win11_theme import RADIUS_CARD

            radius = RADIUS_CARD
        except Exception:
            radius = 8
        # 卡片底色：浅色主题用白，深色用深灰，都带半透明
        card = self.theme.card
        try:
            from PySide6.QtGui import QColor

            c = QColor(card)
            if self.theme.dark:
                c.setAlphaF(0.55)
            else:
                c.setAlphaF(0.62)
            tint = c
        except Exception:
            tint = card
        return (mat, strength, tint, radius)

    def _background_material(self):
        """给 frameless_shell 提供背景材质：`(pixmap, opacity)` 或 None。

        ## 缓存策略

        模糊整窗（约 1000x700）单次 40~120ms，**绝不能每帧算**——
        窗口每次重绘都会调到这里。

        所以按"影响结果的输入"做缓存键：

            窗口尺寸 + 材质类型 + 强度 + 背景图路径/修改时间 + 主题明暗

        任何一项变了才重算。键里带背景图的 mtime，用户换了图能立刻生效。
        """
        try:
            from ui.window_material import background_path, render_background
        except Exception:
            return None

        panel_w = max(1, self.width())
        panel_h = max(1, self.height())
        img_path = background_path()
        mat = str(self.config.get("material_type", "none") or "none").lower()
        strength = int(self.config.get("material_strength", 55))
        # 图片不透明度（0~100）→ 0~1
        img_opacity = int(self.config.get("material_image_opacity", 100)) / 100.0

        # 文件修改时间参与缓存键：换图后立即重建
        mtime = 0.0
        if img_path:
            try:
                import os as _os

                mtime = _os.path.getmtime(img_path)
            except Exception:
                mtime = 0.0

        key = (panel_w, panel_h, mat, strength, img_path, mtime,
               self.theme.dark, int(self.config.get("material_dim", 0)))
        if self._bg_cache is not None and self._bg_cache_key == key:
            return self._bg_cache

        try:
            from PySide6.QtCore import QSize

            # ⚠ 按**面板**尺寸渲染，不是窗口尺寸。
            #
            # 无边框窗口有 `_PAD` 边距（12px）用于画阴影，实际面板是
            # `窗口 - 2*_PAD`。按窗口尺寸渲染材质图会让它比面板大一圈，
            # 绘制时从 panel.topLeft() 开始贴 → 内容整体错位、
            # 且边缘露出未处理的区域。

            pad = getattr(self, "_PAD", 0)
            maxed = self.isMaximized()
            panel_w = max(1, self.width() - (0 if maxed else 2 * pad))
            panel_h = max(1, self.height() - (0 if maxed else 2 * pad))

            pm = render_background(
                QSize(panel_w, panel_h),
                material=mat,
                strength=strength,
                image_path=img_path,
                fallback_color=self.theme.bg,
            )
            # 额外暗化/提亮：让上层文字在花哨背景图上仍能看清
            dim = int(self.config.get("material_dim", 0))
            if dim:
                from PySide6.QtGui import QColor, QPainter

                q = QPainter(pm)
                # 浅色背景叠白提亮、深色背景叠黑压暗，都往"低对比"方向
                a = int(dim * 1.6)
                q.fillRect(pm.rect(),
                           QColor(0, 0, 0, a) if self.theme.dark
                           else QColor(255, 255, 255, a))
                q.end()
            self._bg_cache = (pm, img_opacity)
            self._bg_cache_key = key
            return self._bg_cache
        except Exception:
            return None

    def _adjusted_panel_base(self):
        """面板基底色，按 panel_alpha（语义=不透明度，值越大越实）缩放。

        ## ⚠ 不要按材质状态改写 alpha（曾经踩过的坑）

        上一版写成：

            材质开：a = 0.35 + 0.50 * alpha   （0.35~0.85）
            材质关：a = alpha                 （0.4~1.0）

        理由看起来合理——"材质要能看见，面板得透一点"。但实际后果：

        * 滑块拉到 100%，面板只到 85%；拉到 50%，只到 60%。
          **用户调滑块的效果被压缩掉一半，上限还被砍掉了**，
          体感就是"透明度调了没用"。
        * 一开一关材质，同样的滑块位置得到完全不同的观感，
          于是"改改材质配置就又能用了"——看起来像随机 bug。

        透明度和材质是两件独立的事：
          * 面板不透明度 → 只由 panel_alpha 决定，**值是多少就是多少**
          * 背景图能不能透出来 → 由 material_image_opacity 控制
          * 材质效果强弱 → 由 material_strength 控制

        三者互不干涉。要"让背景更明显"，用户调后两个滑块即可。
        """
        alpha = float(self.config.get("panel_alpha", 0.92))
        r, g, b, _ = _rgba_parts(self.theme.bg)
        a = max(0.0, min(1.0, alpha))
        return _rgba_str(r, g, b, a)

    # ---------- 生命周期 ----------
    def showEvent(self, e):
        super().showEvent(e)
        self._update_mask()
        self._update_backdrop()
        self._update_max_btn_glyph()
        self.home_page.refresh_stats()

    def closeEvent(self, e):
        self.finished.emit()
        super().closeEvent(e)
        # 窗口状态的保存/清零统一放在 hideEvent：close() 与 hide()（选中颜文字后
        # 收起面板）两条路径都会经过它，不会漏。

    def _update_max_btn_glyph(self):
        self._max_btn.setText("\u25a1" if not self.isMaximized() else "\u25d9")

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.WindowStateChange:
            self._update_max_btn_glyph()
