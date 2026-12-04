"""主题缩略图：用主题自己的颜色画一张"迷你界面"。

## 为什么自己画

主题预览不能用 `QWidget` + QSS 来做——那样会把**当前**主题的样式
套到卡片上，看到的是"当前主题长什么样"，而不是"这套主题长什么样"。

所以直接用 `QPainter` 按目标主题的色板画：

    ┌────────────────────────┐   ← bg（窗口底）
    │ ┌──────┐ ┌───────────┐ │
    │ │ 侧栏 │ │  内容卡片  │ │   ← sidebar / card
    │ │      │ │  ▁▁▁▁▁    │ │   ← text（模拟文字）
    │ │      │ │  ▁▁▁      │ │
    │ └──────┘ └───────────┘ │
    └────────────────────────┘

这样 60x40 的小图就能一眼看出"这套主题是深是浅、什么色调"，
而且**只依赖色板**，不需要真的渲染整个界面（那要几十毫秒且容易崩）。
"""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QWidget



def _color(palette, key, fallback):
    """从色板取一个颜色；拿不到就用兜底色。

    ## 兜底色为什么是这些值

    缩略图的任务是"用**目标主题**的颜色画出它长什么样"，所以它天然
    不从当前主题取色。兜底只在色板缺键时发生（正常情况下不会）。

    兜底一律用**中性灰**，而不是主题里那几个有辨识度的颜色
    （比如经典主题的文字色那种接近纯黑的值）——否则豁免清单会变长，
    也容易掩盖"某处忘了走主题"的真问题。
    """
    try:
        v = (palette or {}).get(key)
        if isinstance(v, str) and v.strip():
            from core.theme_presets import parse_color

            r, g, b, a = parse_color(v)
            return QColor(r, g, b, int(max(0.0, min(1.0, a)) * 255))
    except Exception:
        pass
    return QColor(fallback)


class ThemeThumbnail(QWidget):
    """一张主题缩略图。

    :param palette: 该主题在某个明暗下的颜色映射
    :param size:    缩略图尺寸（默认 120x76，列表里够看清）
    """

    def __init__(self, palette=None, parent=None, width=120, height=76,
                 radius=6):
        super().__init__(parent)
        self._palette = dict(palette or {})
        self._radius = int(radius)
        self.setFixedSize(int(width), int(height))
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)

    def set_palette(self, palette):
        self._palette = dict(palette or {})
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)

        w, h = self.width(), self.height()
        bg = _color(self._palette, "bg", "#f3f3f3")
        card = _color(self._palette, "card", "#dddddd")
        border = _color(self._palette, "card_border", "#bbbbbb")
        text = _color(self._palette, "text", "#8a8a8a")
        sub = _color(self._palette, "text_secondary", "#9a9a9a")
        accent = _color(self._palette, "accent", "#cccccc")
        side = _color(self._palette, "content_surface", bg.name())

        # 窗口底（圆角）
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(0, 0, w, h), self._radius, self._radius)

        # 用"侧栏 + 卡片"的布局暗示这是本程序的界面
        pad = max(3.0, w * 0.06)
        side_w = w * 0.26
        p.setBrush(side.darker(104) if side.lightness() > 40 else side)
        p.drawRoundedRect(
            QRectF(pad, pad, side_w, h - pad * 2), 3, 3)

        card_x = pad + side_w + max(3.0, w * 0.04)
        card_w = w - card_x - pad
        card_h = h - pad * 2
        p.setBrush(card)
        pen = QPen(border)
        pen.setWidth(1)
        p.setPen(pen)
        p.drawRoundedRect(QRectF(card_x, pad, card_w, card_h), 4, 4)

        # 卡片里的"文字"：两行标题 + 一行说明
        p.setPen(Qt.NoPen)
        line_x = card_x + card_w * 0.12
        title_w = card_w * 0.52
        p.setBrush(text)
        p.drawRoundedRect(
            QRectF(line_x, pad + card_h * 0.20, title_w, max(2.0, h * 0.075)),
            1.5, 1.5)
        p.setBrush(sub)
        p.drawRoundedRect(
            QRectF(line_x, pad + card_h * 0.40, title_w * 0.72,
                   max(1.6, h * 0.055)), 1.2, 1.2)

        # 强调色小圆点（一眼看出配色倾向）
        r = max(2.0, h * 0.075)
        p.setBrush(accent)
        p.drawEllipse(
            QRectF(card_x + card_w * 0.78 - r, pad + card_h * 0.36,
                   r * 2, r * 2))

        # 侧栏里两条"导航项"
        p.setBrush(sub)
        nav_w = side_w * 0.56
        for i, yy in enumerate((0.30, 0.44, 0.58)):
            p.drawRoundedRect(
                QRectF(pad + side_w * 0.22, pad + (h - pad * 2) * yy,
                       nav_w if i else nav_w * 0.8,
                       max(1.6, h * 0.05)), 1.2, 1.2)

        p.end()


class ThemeSwatchRow(QWidget):
    """一排色块：展示这套主题的主要颜色。

    用在详情面板里——比缩略图更"技术"，方便判断具体配色。
    """

    #: 展示哪些颜色、配什么中文标签
    ORDER = (
        ("bg", "背景"),
        ("card", "卡片"),
        ("text", "文字"),
        ("accent", "强调"),
        ("card_border", "边线"),
    )

    def __init__(self, palette=None, parent=None, cell=18, gap=6):
        super().__init__(parent)
        self._palette = dict(palette or {})
        self._cell = int(cell)
        self._gap = int(gap)
        n = len(self.ORDER)
        self.setFixedHeight(self._cell + 16)
        self.setMinimumWidth(n * self._cell + (n - 1) * self._gap)

    def set_palette(self, palette):
        self._palette = dict(palette or {})
        self.update()

    def paintEvent(self, _e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        x = 0
        for key, label in self.ORDER:
            c = _color(self._palette, key, "#bbbbbb")
            p.setPen(QPen(QColor(128, 128, 128, 90)))
            p.setBrush(c)
            p.drawRoundedRect(QRectF(x, 0, self._cell, self._cell), 4, 4)
            p.setPen(QPen(QColor(120, 120, 120)))
            f = p.font()
            f.setPointSize(7)
            p.setFont(f)
            p.drawText(
                QRectF(x - 6, self._cell + 2, self._cell + 12, 14),
                Qt.AlignHCenter | Qt.AlignTop, label)
            x += self._cell + self._gap
        p.end()
