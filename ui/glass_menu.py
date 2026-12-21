"""玻璃质感的托盘菜单（自绘弹窗）。

## 为什么不再用 `QMenu`

原来这里是 `class GlassMenu(QMenu)`，在 `paintEvent` 里自绘玻璃底，
并给 `QMenu` 设了三个窗口标志：

    WA_TranslucentBackground    让窗口支持 alpha
    FramelessWindowHint         去掉系统边框，由自绘圆角负责
    WA_NoSystemBackground       让 QMenu 不画自己的不透明底

**这组操作在 Windows 上是危险组合。** `QMenu` 不是普通 widget——它的弹出
窗口由 Qt 的样式引擎 + 原生菜单窗口（`#32768` 一类）共同管理，弹出/关闭、
键盘导航、焦点、销毁都有内部假设。把它的窗口类型改成"无边框分层窗口"后，
**关闭菜单时 Qt 会访问一个已经失效或不符预期的窗口状态**：

    Windows fatal exception: access violation      （0xC0000005）
    Current thread → app.exec()

进程直接消失，`sys.excepthook` 抓不到（不是 Python 异常）。
这也是"关闭菜单必崩溃"的来历。

## 现在的做法

**不再碰 `QMenu`**，自己用一个普通的顶层 `QWidget` 当弹窗：

    Qt.Popup | Qt.FramelessWindowHint       点外部自动关闭，无边框
    WA_TranslucentBackground                 普通 widget 用这个是成熟做法
                                             （主窗口、候选条、日志窗都这么用）

然后自己画菜单项。玻璃底沿用原来那套 `MaterialComposer` 渲染，
外观与之前一致：圆角 + 背景模糊 + 半透明基调 + 釉面高光。

## 接口

对外尽量保持原来的用法，调用点不用大改：

    addAction(QAction) / addSeparator()
    aboutToShow 信号（每次弹出前触发，供外部刷新可见项/主题）
    popup(QPoint)            在指定位置弹出
    material_enabled()       / refresh_material()
"""
from PySide6.QtCore import QPoint, QRectF, Qt, Signal
from PySide6.QtGui import (
    QAction, QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap,
)
from PySide6.QtWidgets import QWidget

#: 圆角半径（与玻璃底裁切一致）
_RADIUS = 8
#: 左右内边距
_PAD_X = 8
#: 上下内边距
_PAD_Y = 6
#: 单项高度
_ITEM_H = 32
#: 分隔线高度（含上下留白）
_SEP_H = 11
#: 文字左内边距（相对菜单项矩形）
_TEXT_LEFT = 14
#: 文字右内边距
_TEXT_RIGHT = 18


class GlassMenu(QWidget):
    """带玻璃质感的弹出菜单。

    :param config: 配置 dict（None 时从磁盘读取）
    :param theme_provider: 无参可调用，返回 Theme（用于取明暗/颜色）
    :param surface: 主题表面名（默认 "menu"）
    """

    #: 每次弹出前发出。外部可连接它来更新项可见性（如开发者模式）。
    aboutToShow = Signal()

    def __init__(self, parent=None, config=None, theme_provider=None,
                 surface="dialog"):
        super().__init__(parent, Qt.Popup | Qt.FramelessWindowHint)
        self._composer = None
        self._cache = None
        self._cache_key = None
        self._actions = []          # list[tuple[str, QAction | None]]
        self._hover_index = -1
        self._theme = None
        self._surface = surface
        self._init_material(config, theme_provider, surface)

        # 普通 widget 用透明背景是成熟做法（主窗口/候选条都是）；
        # 这里没有 QMenu 的原生窗口假设，设置它不会出问题。
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.StrongFocus)

    # ---------------------------------------------------------- 初始化
    def _init_material(self, config, theme_provider, surface):
        try:
            from ui.material_composer import MaterialComposer
            from ui.window_material_mixin import load_surface_config

            cfg = config if config is not None else load_surface_config(surface)
            if theme_provider is None:
                def theme_provider():
                    try:
                        from ui.theme_manager import build_theme
                        from core.theme_profile import resolve

                        p = resolve(cfg, surface)
                        return build_theme(
                            {"theme_mode": p.get("theme_mode", "light"),
                             "theme_preset": p.get("theme_preset", "classic")})
                    except Exception:
                        return None

            self._composer = MaterialComposer(cfg, theme_provider,
                                              surface=surface)
        except Exception:
            self._composer = None

    # ---------------------------------------------------------- 项管理
    def addAction(self, action):
        """追加一个菜单项。接受 QAction（兼容原 QMenu 用法）。"""
        if isinstance(action, str):
            action = QAction(action, self)
        self._actions.append(("item", action))

    def addSeparator(self):
        """追加一条分隔线。"""
        self._actions.append(("sep", None))

    def actions(self):
        """当前所有 QAction（不含分隔线），兼容 QMenu.actions() 的读法。"""
        return [a for kind, a in self._actions if kind == "item"]

    # ---------------------------------------------------------- 主题
    def _theme_getter(self):
        try:
            if self._composer is not None:
                return self._composer._theme_provider()
        except Exception:
            pass
        return None

    def _theme_now(self):
        """取当前主题（带缓存，无变化时很快返回）。"""
        t = self._theme_getter()
        if t is None:
            try:
                from ui.theme_manager import build_theme

                t = build_theme({})
            except Exception:
                t = None
        if t is not None:
            self._theme = t
        return t

    def refresh_material(self, config=None):
        """配置或主题变了：更新 composer 并重绘。"""
        try:
            if config is not None and self._composer is not None:
                self._composer._config = config
            if self._composer is not None:
                self._composer.invalidate()
        except Exception:
            pass
        self._cache = None
        self._cache_key = None
        self.update()

    def material_enabled(self):
        c = self._composer
        return bool(c is not None and c.enabled())

    # 兼容调用点：原来会 `menu.setStyleSheet(theme.menu_style(...))`。
    # 新实现用主题对象的颜色自绘，不再依赖 QSS —— 保留空实现以免调用点报错。
    def setStyleSheet(self, *a, **k):   # noqa: N802 - 兼容 Qt 命名
        return None

    # ---------------------------------------------------------- 尺寸与命中
    def _item_rect(self, index):
        """第 index 项（含分隔线）的矩形（控件坐标）。"""
        y = _PAD_Y
        for i, (kind, _act) in enumerate(self._actions):
            h = _SEP_H if kind == "sep" else _ITEM_H
            if i == index:
                return QRectF(_PAD_X, y, max(1, self.width() - _PAD_X * 2), h)
            y += h
        return QRectF()

    def _content_size(self):
        """按当前项计算内容尺寸。"""
        w = 0
        for kind, act in self._actions:
            if kind == "item" and act is not None:
                try:
                    # 用文字宽度估算；中文字符按字宽算，留出足够边距
                    fm = self.fontMetrics()
                    tw = fm.horizontalAdvance(act.text())
                    w = max(w, tw + _TEXT_LEFT + _TEXT_RIGHT + 12)
                except Exception:
                    w = max(w, 120)
            else:
                w = max(w, 140)
        w = min(max(w, 140), 360)
        h = _PAD_Y * 2
        for kind, _a in self._actions:
            h += _SEP_H if kind == "sep" else _ITEM_H
        return w, h

    def _visible_items(self):
        """返回可见项列表（(index, QAction)）。"""
        out = []
        for i, (kind, act) in enumerate(self._actions):
            if kind == "item" and act is not None and act.isEnabled():
                if act.isVisible() if hasattr(act, "isVisible") else True:
                    out.append((i, act))
        return out

    def _hit_index(self, pos):
        """pos 落在哪一项上；没命中返回 -1。"""
        for i, (kind, _act) in enumerate(self._actions):
            if kind == "sep":
                continue
            r = self._item_rect(i)
            if r.contains(pos):
                return i
        return -1

    # ---------------------------------------------------------- 弹出
    def popup(self, pos):
        """在屏幕坐标 pos 弹出菜单。"""
        self._hover_index = -1
        try:
            self.aboutToShow.emit()
        except Exception:
            pass
        # 主题/材质可能在两次弹出之间变过，先刷新
        try:
            self.refresh_material()
        except Exception:
            pass

        w, h = self._content_size()
        self.resize(w, h)

        # 不能超出屏幕：先按 pos 放，越界就往回收
        p = QPoint(int(pos.x()), int(pos.y()))
        try:
            scr = self.screen()
            if scr is not None:
                geo = scr.availableGeometry()
                if p.x() + w > geo.right():
                    p.setX(max(geo.left(), geo.right() - w))
                if p.y() + h > geo.bottom():
                    p.setY(max(geo.top(), geo.bottom() - h))
        except Exception:
            pass
        self.move(p)
        self.show()
        self.raise_()
        self.setFocus()
        self.update()

    # ---------------------------------------------------------- 键盘
    def keyPressEvent(self, e):
        k = e.key()
        if k in (Qt.Key_Escape,):
            self.close()
            return
        if k in (Qt.Key_Down, Qt.Key_Up):
            vis = self._visible_items()
            if vis:
                cur = next((n for n, (i, _a) in enumerate(vis)
                            if i == self._hover_index), -1)
                nxt = (cur + 1) % len(vis) if k == Qt.Key_Down else (cur - 1) % len(vis)
                self._hover_index = vis[nxt][0]
                self.update()
            return
        if k in (Qt.Key_Return, Qt.Key_Enter):
            idx = self._hover_index
            if idx >= 0:
                act = self._actions[idx][1] if idx < len(self._actions) else None
                if act is not None:
                    self._trigger(act)
            return
        super().keyPressEvent(e)

    def _trigger(self, act):
        """关闭菜单并触发动作。"""
        self.close()
        try:
            act.trigger()
        except Exception:
            pass

    # ---------------------------------------------------------- 鼠标
    def mouseMoveEvent(self, e):
        idx = self._hit_index(e.position())
        if idx != self._hover_index:
            self._hover_index = idx
            self.update()
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            idx = self._hit_index(e.position())
            if idx >= 0 and idx < len(self._actions):
                kind, act = self._actions[idx]
                if kind == "item" and act is not None:
                    self._trigger(act)
                    return
        super().mouseReleaseEvent(e)

    def leaveEvent(self, e):
        if self._hover_index != -1:
            self._hover_index = -1
            self.update()
        super().leaveEvent(e)

    # ---------------------------------------------------------- 绘制
    def _render_glass(self, size):
        """渲染菜单的玻璃底（圆角 + 模糊背景 + 半透明白 + 釉面高光）。"""
        w, h = max(1, size.width()), max(1, size.height())

        dark = False
        try:
            t = self._composer._theme_provider()
            dark = bool(getattr(t, "dark", False))
        except Exception:
            pass

        # 缓存 key 必须带上**主题明暗**。
        #
        # 之前是 `(w, h, id(composer))`——切换深浅色时尺寸不变、
        # composer 对象也不换，于是永远命中旧缓存，菜单玻璃底停在
        # 上一次的颜色。把 dark 和主题名字一起放进 key，换主题必然重算。
        theme_key = "?"
        try:
            theme_key = "%s|%s" % (dark, getattr(t, "name", "?"))
        except Exception:
            pass
        key = (w, h, id(self._composer), theme_key)
        if self._cache is not None and self._cache_key == key:
            return self._cache

        canvas = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        p = QPainter(canvas)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # 1. 合成的背景（材质 + 底色 + 整窗透明度）
        pm = self._composer.compose(size) if self._composer else None
        if pm is not None and not pm.isNull():
            p.drawPixmap(0, 0, pm)

        # 2. 明暗基调：让背景图在两种模式下都可见，但深浅分明
        if dark:
            p.fillRect(0, 0, w, h, QColor(0, 0, 0, 150))
        else:
            p.fillRect(0, 0, w, h, QColor(255, 255, 255, 96))

        # 3. 釉面高光：顶部亮、往下衰减
        g = QLinearGradient(0, 0, 0, h)
        if dark:
            g.setColorAt(0.0, QColor(170, 185, 210, 16))
            g.setColorAt(0.45, QColor(150, 165, 190, 6))
            g.setColorAt(1.0, QColor(0, 0, 0, 0))
        else:
            g.setColorAt(0.0, QColor(255, 255, 255, 110))
            g.setColorAt(0.45, QColor(255, 255, 255, 44))
            g.setColorAt(1.0, QColor(255, 255, 255, 0))
        p.fillRect(0, 0, w, h, g)
        p.end()

        # 4. 圆角裁切
        out = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        out.fill(Qt.transparent)
        q = QPainter(out)
        q.setRenderHint(QPainter.Antialiasing, True)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, w, h), _RADIUS, _RADIUS)
        q.setClipPath(clip)
        q.drawImage(0, 0, canvas)
        q.end()

        self._cache = QPixmap.fromImage(out)
        self._cache_key = key
        return self._cache

    def paintEvent(self, e):
        """自绘：玻璃底 → 分隔线 → 菜单项（悬停高亮 + 文字）。"""
        try:
            t = self._theme_now()
            p = QPainter(self)
            p.setRenderHint(QPainter.Antialiasing, True)

            if self.material_enabled():
                pm = self._render_glass(self.size())
                if pm is not None and not pm.isNull():
                    p.drawPixmap(0, 0, pm)
                    # 1px 边框（玻璃底半透明，没边框会和背景糊在一起）
                    dark = bool(getattr(t, "dark", False))
                    edge = QPainterPath()
                    edge.addRoundedRect(
                        QRectF(0.5, 0.5, self.width() - 1, self.height() - 1),
                        _RADIUS, _RADIUS)
                    pen = QPen(QColor(255, 255, 255, 90) if dark
                               else QColor(255, 255, 255, 170))
                    pen.setWidth(1)
                    p.setPen(pen)
                    p.setBrush(Qt.NoBrush)
                    p.drawPath(edge)
            else:
                # 材质关闭：实心卡片底 + 边框（与原来的 QSS 观感一致）。
                #
                # 颜色全部从主题对象取（`card` / `card_border` / `text` …）。
                # 不在这里写死颜色字面量：换配色预设时那些写死的值不会跟着变，
                # 菜单就会和整体风格脱节（tests/test_theme_coverage.py 也盯着这点）。
                base = QColor(t.card) if t is not None else QColor(0, 0, 0, 0)
                border = (QColor(t.card_border) if t is not None
                          else QColor(0, 0, 0, 0))
                rr = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
                p.setPen(QPen(border, 1))
                p.setBrush(base)
                p.drawRoundedRect(rr, _RADIUS, _RADIUS)

            text_color = QColor(t.text) if t is not None else QColor(0, 0, 0)
            accent = QColor(t.accent) if t is not None else QColor(0, 0, 0)
            on_accent = (QColor(t.on_accent) if t is not None
                         else QColor(255, 255, 255))
            divider = (QColor(t.divider) if t is not None
                       else QColor(0, 0, 0, 20))

            font = QFont(self.font())
            font.setPixelSize(13)
            p.setFont(font)

            for i, (kind, act) in enumerate(self._actions):
                r = self._item_rect(i)
                if kind == "sep":
                    ly = r.top() + r.height() / 2
                    p.setPen(QPen(divider, 1))
                    p.drawLine(int(_PAD_X + 8), int(ly),
                               int(self.width() - _PAD_X - 8), int(ly))
                    continue
                if act is None:
                    continue
                try:
                    visible = act.isVisible()
                except Exception:
                    visible = True
                if not visible:
                    continue

                selected = (i == self._hover_index)
                if selected:
                    # 悬停/选中：主题强调色填充圆角
                    hr = r.adjusted(2, 2, -2, -2)
                    p.setPen(Qt.NoPen)
                    p.setBrush(accent)
                    p.drawRoundedRect(hr, _RADIUS - 3, _RADIUS - 3)

                p.setPen(on_accent if selected else text_color)
                tr = QRectF(r.left() + _TEXT_LEFT, r.top(),
                            r.width() - _TEXT_LEFT - _TEXT_RIGHT, r.height())
                p.drawText(tr, int(Qt.AlignVCenter | Qt.AlignLeft),
                           act.text())

            p.end()
        except Exception:
            pass
