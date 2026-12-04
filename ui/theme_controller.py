"""主题变化的分发总线（**不再持有配置副本**）。

## 这个类现在只做一件事

    把「色板变了」这条消息广播出去，并缓存上一份算好的色板。

    ThemeController
      set_config(cfg)    ← 只是把 cfg 转给 rebuild，**不存副本**
      preview(palette)   ← 编辑器预览，不落盘
      current() -> Theme
      subscribe(cb)

## 历史：它曾经是"第二个真相源"

旧版这里有 `self._config = dict(config)`，并且在 `rebuild()` 里
手工把 `theme_profile` 的值再抄一遍到 `cfg` 上——因为当时
`build_theme()` 读的是平铺键，而真正的数据在主题包里。

问题在于：**这个"抄一遍"只发生在 controller 内部**。
任何绕过 controller 直接调 `build_theme(cfg)` 的地方
（`about_page` / `home_page` / `settings_page` 都在直接调）
拿到的仍然是平铺键的值，于是出现：

    外观页显示 dark → resolve() 也是 dark
    但主窗口和托盘菜单停在浅色 → 「必须重启才恢复正常」

这个 bug 在 `theme_profile.get_profile()` 里修好了（它现在会把
平铺键单向同步过去），所以 controller 里那一段抄写是**多余且危险**
的第二套规则——两处都做同一件事，早晚会分叉。

现在删掉，只保留"转发 + 广播"。
"""
from PySide6.QtCore import QObject, Signal, Slot


class ThemeController(QObject):
    """主题变化的分发总线。

    :param config: 初始配置 dict。**只读，不复制、不持有**——
                   真相始终是调用方传进来的那一份（AppRuntime.config）

    ## 信号

    `changed(dict)`：主题发生了变化，参数是最新的完整色板（含派生色）。
    订阅者据此重绘，不需要自己去 build_theme。
    """

    #: 主题变化。参数是完整色板 dict（含 dark/mode/preset/name）。
    changed = Signal(dict)

    def __init__(self, config=None, parent=None):
        super().__init__(parent)
        #: ⚠ 不复制。config 由 AppRuntime 原地 clear+update，身份不变，
        #: 所以这里拿到的永远是当前值。存副本反而会过期。
        self._config = config if config is not None else {}
        #: 预览色板；None 表示"不在预览态"
        self._preview = None
        #: 最近一次构建出的色板，供 current() 快速返回
        self._palette = None
        #: 防止 notify 期间再次触发（订阅者回调里改 config 会递归）
        self._notifying = False
        self.rebuild()

    # ---------------------------------------------------------------- 状态
    def config(self):
        """当前配置的**浅拷贝**（只读用途）。

        调用方要改配置请走 AppRuntime.apply_settings，不要改这里。
        """
        return dict(self._config)

    def bind_config(self, config):
        """换绑到另一份权威配置字典（AppRuntime 重建时用）。"""
        self._config = config if config is not None else {}
        self.rebuild()

    @property
    def previewing(self):
        """是否处于预览态（编辑器打开着）。"""
        return self._preview is not None

    def current(self):
        """当前生效的 Theme 对象。所有人从这里取，不要自己 build。"""
        from ui.win11_theme import Theme

        if self._palette is None:
            self.rebuild()
        return Theme(self._palette.get("mode", "light"),
                     palette=self._palette)

    def current_palette(self):
        """当前生效的完整色板 dict。"""
        if self._palette is None:
            self.rebuild()
        return dict(self._palette)

    # ---------------------------------------------------------------- 变更
    def set_config(self, config, notify=True):
        """配置变了，重算色板（退出预览态）。

        ⚠ 这里**不保存** `config`。调用方传的是 AppRuntime 的权威字典；
        存下来就成了第二份副本，而 AppRuntime 之后会原地更新它，
        副本立刻过期——旧版正是这么产生「读到旧值」的。
        """
        if config is not None:
            self._config = config
        self._preview = None
        self.rebuild(notify=notify)

    def update_config(self, **kwargs):
        """原地更新若干配置键到**绑定字典**上（不退出预览）。

        只用于「明暗跟随系统」这种不需要落盘的瞬时切换。
        """
        if isinstance(self._config, dict):
            self._config.update(kwargs)
        self.rebuild()

    def set_preview(self, palette):
        """进入/更新预览态。

        :param palette: `{"name","light","dark"}` 或 None（= 退出预览）

        预览不改 `config`，只改"取色板时的数据来源"。这样
        `current()` 在预览和正式两种状态下走的是**同一段代码**，
        只是输入不同——这正是重构要消除的分叉。
        """
        self._preview = dict(palette) if palette else None
        self.rebuild()

    def clear_preview(self):
        """退出预览，回到已保存的主题。"""
        if self._preview is None:
            return
        self._preview = None
        self.rebuild()

    # ---------------------------------------------------------------- 内部
    def rebuild(self, notify=True):
        """按当前 state 重新构建色板，并按需广播。

        ## 明暗/配色的来源

        一律走 `theme_profile.get_profile()`。它会做三件事：
        迁移旧键 → 归一化 → **把结果单向同步回平铺键**。

        所以这里不需要（也不该）再自己抄一遍——那会造成第二套规则，
        而两套规则的分歧正是「外观页显示 dark、主窗口还停在浅色」
        这类 bug 的来源。
        """
        from ui.theme_manager import build_theme

        # 不复制 config：build_theme 只读，而且 get_profile 会就地
        # 同步平铺键（这份同步必须落到权威字典上才有效）。
        cfg = self._config if isinstance(self._config, dict) else {}
        try:
            from core.theme_profile import get_profile

            get_profile(cfg)
        except Exception:
            pass

        # 预览态：色板来自编辑器，不走磁盘
        preview = None
        build_cfg = cfg
        if self._preview is not None:
            build_cfg = dict(cfg)
            build_cfg["theme_preset"] = "custom"
            preview = self._preview

        theme = build_theme(build_cfg, preview_palette=preview)
        self._palette = dict(theme._palette) if hasattr(theme, "_palette") \
            else self._palette_from(theme)

        if notify:
            self._notify()

    @staticmethod
    def _palette_from(theme):
        """从 Theme 对象反推色板（兼容没有 _palette 的实现）。"""
        from core.theme_presets import ALL_COLOR_KEYS

        p = {k: getattr(theme, k, "") for k in ALL_COLOR_KEYS}
        p["dark"] = theme.dark
        p["mode"] = theme.name
        p["preset"] = theme.preset
        p["name"] = getattr(theme, "preset_name", theme.preset)
        return p

    def _notify(self):
        """广播变化。带递归保护——订阅者回调里不应该再改主题。"""
        if self._notifying:
            return
        self._notifying = True
        try:
            self.changed.emit(self.current_palette())
        finally:
            self._notifying = False

    # ---------------------------------------------------------------- 订阅
    @Slot()
    def _run_pending_dispatch(self):
        """执行主线程排队中的回调。

        ## 为什么放在 ThemeController 上

        子线程异常时需要在**主线程**弹窗（Qt 控件只能在主线程创建）。
        `QMetaObject.invokeMethod(..., QueuedConnection)` 需要一个
        **主线程已存在的** QObject 当接收者——ThemeController 正好是：
        由 AppRuntime 在主线程构造，生命周期与程序一致。

        详见 `AppRuntime._dispatch_to_main`。
        """
        owner = getattr(self, "_dispatch_owner", None)
        if owner is None:
            return
        try:
            pending = getattr(owner, "_pending_dispatch", None) or []
            while pending:
                fn = pending.pop(0)
                try:
                    fn()
                except Exception:
                    pass
        except Exception:
            pass

    def subscribe(self, callback):
        """订阅主题变化。返回一个可调用的取消订阅函数。

        :param callback: `callback(palette_dict)`

        用"返回值就是取消函数"而不是 `unsubscribe(cb)`：后者在
        lambda 场景下没法精确移除（每次都是新对象）。
        """
        self.changed.connect(callback)

        def _off():
            try:
                self.changed.disconnect(callback)
            except (RuntimeError, TypeError):
                pass        # 已经断开/对象已销毁

        return _off
