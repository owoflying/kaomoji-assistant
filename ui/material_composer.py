"""窗口背景材质合成器 —— 供**所有**顶层窗口共用。

## 为什么抽成模块

`_render_composed` 这套逻辑（背景图 → 材质模糊 → 调色 → 整窗透明度）
最初写死在 `UnifiedSettingsWindow` 里，于是只有主窗口吃到了材质：

    主窗口        有材质
    日志窗口      纯色        ← 用户反馈"没吃上"
    候选条        纯色
    插件弹窗      纯色

而这三者的绘制代码是各自独立的 `paintEvent`，不可能各自复制一份合成逻辑。

现在把「合成」抽到这里，任何窗口只要提供 `config` / `theme` / 面板尺寸
就能拿到一张合成好的位图，贴上去即可。

## 一个窗口需要什么

    synth = MaterialComposer(config, theme_provider)
    pixmap = synth.compose(panel_size)

`config` 是配置 dict（读 material_* 各项），`theme_provider` 是
无参函数，返回当前 Theme（读 bg / dark）。

## 缓存

合成一次要 25~90ms（1000x700），**不能每帧算**。缓存键包含所有
影响结果的输入：面板尺寸、主题明暗与底色、材质全部参数、背景图
路径与 mtime、面板不透明度。
"""
import os


def _background_path():
    """当前背景图路径；没设置返回 None。"""
    try:
        from ui.window_material import background_path

        return background_path()
    except Exception:
        return None


def material_active(profile, image_path=None):
    """「材质到底开没开」的**唯一判断点**。

    ## 为什么必须收敛成一个函数

    这条判断以前在四个地方各写了一遍：

        ui/material_composer.py::MaterialComposer.enabled()
        app_runtime.py::_glass_enabled()
        ui/unified_window.py::UnifiedWindow._material_on()
        ui/glass_menu.py::GlassMenu.material_enabled()

    四处逻辑相同、但都在本地 re-implement：

        总开关 material_enabled 打开
        且（材质类型是 blur/frosted/fog，**或**存在背景图）

    任何一处改了口径（比如新增一种材质类型），另外三处不会跟着改，
    表现为"设置页说开了，但某个窗口没反应"。

    :param profile:     `core.theme_profile.resolve()` 的结果（某界面生效参数）
    :param image_path:  该界面当前背景图路径；None 表示"没有背景图"。
                        调用方若不想算路径，可以先判 `material_type`。
    :return: bool
    """
    if not isinstance(profile, dict):
        return False
    if not bool(profile.get("material_enabled", False)):
        return False
    mat = str(profile.get("material_type", "none") or "none").lower()
    if mat in ("blur", "frosted", "fog"):
        return True
    # material_type=none：只要设了背景图也算启用
    return bool(image_path)


class MaterialComposer:
    """把「背景图 + 材质 + 面板底色 + 整窗透明度」合成成一张位图。

    :param config: 配置 dict
    :param theme_provider: 无参可调用，返回当前 Theme
    :param surface: 这个合成器服务于哪类窗口（"main"/"picker"/"log"/...）。
                    参数通过 `core.theme_profile.resolve()` 算出：
                    **默认沿用主配置**，该窗口有独立设置时才覆盖。
    """

    def __init__(self, config, theme_provider, surface="main"):
        self._config = config
        self._theme_provider = theme_provider
        self._surface = surface or "main"
        self._cache = None
        self._key = None
        #: 拖动中的"降级缓存"：材质参数变了但只是想先看个大概时，
        #: 用上一张已经模糊好的图，省掉 25~90ms 的重算。
        #: 见 `compose(..., fast=True)` 与 `ui/appearance` 的滑块回调。
        self._fast_cache = None
        self._fast_key = None

    # ---------------------------------------------------------- 读配置
    def _params(self):
        """这个表面实际生效的完整参数（主配置 + 该表面的覆盖）。"""
        try:
            from core.theme_profile import resolve

            return resolve(self._config, self._surface)
        except Exception:
            try:
                from core.theme_profile import normalize

                return normalize({})
            except Exception:
                return {}

    def _get(self, name, default):
        try:
            return self._params().get(name, default)
        except Exception:
            return default

    def _surface_config(self):
        """把生效参数包成一个 dict，供 `render_background` 使用。

        `render_background` 等的键名是 `material_type` / `strength` 等，
        而主题包里已经就是这些名字，所以直接透传即可。
        """
        return self._params()

    def _image_path(self):
        """当前该用哪张背景图。

        ## 取图规则

        1. 界面支持独立图、且开了「独立配置」并设过图 → 用它自己的槽位
        2. 否则**一律沿用主窗口那张**（`background`）

        ## 为什么 None 要回落到主槽位

        `effective_image_slot()` 对"不支持独立图"的界面（菜单、对话框等）
        返回 **None**——那是为了阻止有人拿它去 `clear_background()`
        误删主图（用户反馈过这个 bug）。

        但**取图**和**删图**是两回事：取图时必须回落到主窗口那张，
        否则菜单/对话框会突然没有背景图。所以这里显式把 None 映射成
        `SLOT_MAIN`。
        """
        try:
            from core.theme_profile import effective_image_slot
            from ui.window_material import SLOT_MAIN, background_path

            slot = effective_image_slot(self._config, self._surface)
            if not slot:
                slot = SLOT_MAIN
            return background_path(slot)
        except Exception:
            return _background_path()

    def _crop(self):
        """裁切参数 (x, y, w, h)。"""
        try:
            return (float(self._get("crop_x", 0.0)),
                    float(self._get("crop_y", 0.0)),
                    float(self._get("crop_w", 0.0)),
                    float(self._get("crop_h", 0.0)))
        except Exception:
            return None

    def _image_opacity(self):
        """背景图不透明度 0~1。"""
        try:
            return max(0.0, min(1.0, float(
                self._get("image_opacity", 100)) / 100.0))
        except Exception:
            return 1.0

    # ---------------------------------------------------------- 公开
    def enabled(self):
        """材质是否启用（总开关 + 有实际内容）。

        判定收敛到模块级 `material_active()`——全项目只此一处。
        """
        try:
            return material_active(self._params(), self._image_path())
        except Exception:
            return False

    def alpha(self):
        """整窗不透明度 0~1。"""
        try:
            return max(0.0, min(1.0, float(self._get("panel_alpha", 0.92))))
        except Exception:
            return 0.92

    def invalidate(self):
        """配置或主题变了，丢掉缓存。"""
        self._cache = None
        self._key = None
        self._fast_cache = None
        self._fast_key = None

    def compose(self, size, panel_alpha=None, fast=False):
        """合成面板位图。

        :param size: QSize，面板尺寸（已扣除窗口阴影留白）
        :param panel_alpha: 覆盖整窗透明度；None 时用配置里的
        :param fast: **拖动中**的降级模式。为真时，如果只有「材质强度 /
                     饱和度 / 亮度 / 暗化」这些**只影响模糊结果**的参数变了，
                     就复用上一张已经算好的模糊图，只重做整窗透明度。

                     ## 为什么需要它

                     合成一次要 25~90ms（1000x700）。而缓存键把
                     `material_strength` / `material_saturate` /
                     `material_brightness` / `material_dim` 全算了进去——
                     拖一下"材质强度"滑块，**每一帧都要重模糊一次**，
                     手感直接变成幻灯片。

                     但模糊是**幂等可缓存**的：参数没变的部分不必重算。
                     松手时（`fast=False`）再走完整路径，拿到精确结果。

        :return: QPixmap（永不返回 None，失败时给透明图）
        """
        from PySide6.QtGui import QPixmap

        w = max(1, int(size.width()))
        h = max(1, int(size.height()))
        alpha = self.alpha() if panel_alpha is None else panel_alpha
        key = self._cache_key(w, h, alpha)
        if self._cache is not None and self._key == key:
            return self._cache

        if fast:
            coarse = self._coarse_key(w, h)
            if self._fast_cache is not None and self._fast_key == coarse:
                # 只有 alpha 变了：复用模糊结果，重做一次整窗透明度
                return self._realpha(self._fast_cache, alpha)
            try:
                pm = self._render(w, h, alpha)
            except Exception:
                pm = QPixmap(w, h)
                pm.fill()
            self._fast_cache = pm
            self._fast_key = coarse
            self._cache = pm
            self._key = key
            return pm

        try:
            pm = self._render(w, h, alpha)
        except Exception:
            pm = QPixmap(w, h)
            pm.fill()
        self._cache = pm
        self._key = key
        self._fast_cache = None
        self._fast_key = None
        return pm

    def _coarse_key(self, w, h):
        """拖动模式下的缓存键：**故意不含**材质参数。

        只保留"变了就必须重新合成"的输入：尺寸、明暗、底色、背景图。
        材质强度/饱和度/亮度/暗化都被剔掉——它们在拖动中高频变化，
        但复用上一帧的模糊结果已经足够给出方向性反馈。
        """
        try:
            theme = self._theme_provider()
            dark = bool(getattr(theme, "dark", False))
            bg = getattr(theme, "bg", "")
        except Exception:
            dark, bg = False, ""
        bp = self._image_path()
        return (w, h, dark, bg, bp)

    def _realpha(self, base, alpha):
        """把已有的合成图按新的整窗透明度重新裁一遍（几乎零成本）。"""
        from PySide6.QtGui import QColor, QPainter, QPixmap

        if not isinstance(base, QPixmap) or base.isNull():
            return base
        if alpha >= 0.999:
            return base
        pm = QPixmap(base.size())
        pm.fill()
        p = QPainter(pm)
        p.drawPixmap(0, 0, base)
        p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        p.fillRect(pm.rect(), QColor(0, 0, 0, int(round(alpha * 255))))
        p.setCompositionMode(QPainter.CompositionMode_SourceOver)
        p.end()
        return pm

    # ---------------------------------------------------------- 内部
    def _cache_key(self, w, h, alpha):
        """任何影响结果的输入都要进键。"""
        try:
            theme = self._theme_provider()
            dark = bool(getattr(theme, "dark", False))
            bg = getattr(theme, "bg", "")
        except Exception:
            dark, bg = False, ""
        bp = self._image_path()
        mtime = 0.0
        if bp:
            try:
                mtime = os.path.getmtime(bp)
            except Exception:
                mtime = 0.0
        return (
            w, h, dark, bg, round(float(alpha), 4),
            bool(self._get("material_enabled", False)),
            str(self._get("material_type", "none")),
            int(self._get("material_strength", 55)),
            int(self._get("material_saturate", 18)),
            int(self._get("material_brightness", 104)),
            int(self._get("material_dim", 0)),
            # 裁切与图片不透明度也必须进键，否则改了不重算
            tuple(self._crop() or ()), round(self._image_opacity(), 3),
            bp, mtime,
        )

    def _render(self, w, h, alpha):
        """真正合成：材质 → 底色 → 整窗透明度。"""
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QColor, QImage, QPainter, QPixmap

        theme = self._theme_provider()
        dark = bool(getattr(theme, "dark", False))
        canvas = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.transparent)
        p = QPainter(canvas)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)

        # ---- 1. 背景图（有就不画底色，见 frameless_shell 的规则说明）----
        drew_image = False
        if self.enabled():
            bp = self._image_path()
            if bp:
                from PySide6.QtCore import QSize

                from ui.window_material import (
                    normalize_material, render_background,
                )

                mat = normalize_material(self._get("material_type", "none"))
                strength = int(self._get("material_strength", 55))
                sat = max(10, min(30, int(
                    self._get("material_saturate", 18)))) / 10.0
                bri = max(80, min(130, int(
                    self._get("material_brightness", 104)))) / 100.0
                layer = render_background(
                    QSize(w, h), material=mat, strength=strength,
                    image_path=bp, saturate=sat, brightness=bri,
                    contrast=1.01, dark=dark, crop=self._crop())
                dim = int(self._get("material_dim", 0))
                if dim:
                    ll = QPainter(layer)
                    a = min(255, int(dim * 1.6))
                    ll.fillRect(layer.rect(),
                                QColor(0, 0, 0, a) if dark
                                else QColor(255, 255, 255, a))
                    ll.end()
                # 图片不透明度（候选条可单独调）
                iop = self._image_opacity()
                if iop < 0.999:
                    p.setOpacity(iop)
                p.drawPixmap(0, 0, layer)
                p.setOpacity(1.0)
                drew_image = True

        # ---- 2. 没有背景图 → 实色面板 ----
        #
        # ⚠ 这里曾经 import 了 `ui.theme_presets`——那个模块**不存在**
        # （实际是 `core.theme_presets`）。ImportError 被下面的
        # `except Exception: pass` 吃掉，于是实色面板从来没画过。
        #
        # 后果：没设背景图时 `compose()` 返回**全透明图**。
        # 主窗口有自己的底色兜底所以看不出来，但托盘菜单依赖这张图，
        # 结果就是"菜单是透明的/白的"，而且怎么调主题都不对。
        #
        # 教训：这种 `except: pass` 会把"导入写错"伪装成"渲染没效果"，
        # 排查时完全看不到线索。所以现在失败会**写日志**。
        if not drew_image:
            try:
                from core.theme_presets import parse_color

                bg_spec = getattr(theme, "bg", None) or ""
                r, g, b, a = parse_color(bg_spec)
                p.fillRect(0, 0, w, h,
                           QColor(r, g, b, int(max(0.0, min(1.0, a)) * 255)))
            except Exception as e:
                # 主题都拿不到时不填色：留透明，让窗口自己的兜底绘制负责。
                # 但必须留下痕迹——静默吞掉会让上面那种导入错误隐身。
                try:
                    from core.applog import append_log

                    append_log("warn", "material",
                               "实色面板填充失败（合成图将为透明）：%r" % (e,))
                except Exception:
                    pass

        # ---- 3. 整窗透明度 ----
        if alpha < 0.999:
            p.setCompositionMode(QPainter.CompositionMode_DestinationIn)
            p.fillRect(0, 0, w, h, QColor(0, 0, 0, int(round(alpha * 255))))
            p.setCompositionMode(QPainter.CompositionMode_SourceOver)

        p.end()
        return QPixmap.fromImage(canvas)
