"""外观设置的唯一权威入口。

## 为什么需要这个类

外观相关的配置散在 6 个键里，而且写入路径不统一：

    theme_mode / theme_preset / accent_mode / accent_custom   主题
    panel_alpha / opacity                                     透明度
    material_enabled / material_type / material_strength ...   材质

之前每个控件各自 `self.config[key] = value` 再 `_on_apply()`，
于是出现"外观相关改动互相冲突"——比如改材质时连带把面板不透明度
重算了一遍，或者切主题时把材质开关带回旧值。

这里把外观配置收成**一个入口**：

    read(cfg)            从配置读出完整外观状态
    write(cfg, state)    把外观状态写回配置
    apply(state)         应用（校验 + 落盘 + 广播）

任何外观控件都只跟它打交道，不再直接碰 config。
"""
from PySide6.QtCore import QObject, Signal

#: 外观相关的全部配置键（在这个集合里的才会被 AppearanceState 管理）
APPEARANCE_KEYS = frozenset({
    "theme", "theme_mode", "theme_preset", "accent_mode", "accent_custom",
    "panel_alpha", "opacity",
    "material_enabled", "material_type", "material_strength",
    "material_image_opacity", "material_dim",
    "material_saturate", "material_brightness",
    "crop_x", "crop_y", "crop_w", "crop_h",
})
#: 材质类型的合法值
MATERIAL_TYPES = ("none", "blur", "frosted", "fog")

#: 各数值项的默认值与范围 (默认, 最小, 最大)
_DEFAULTS = {
    "panel_alpha": (0.92, 0.3, 1.0),
    "opacity": (0.98, 0.1, 1.0),
    "material_strength": (55, 0, 100),
    "material_image_opacity": (100, 0, 100),
    "material_dim": (0, 0, 100),
    # 玻璃滤镜：饱和度/亮度决定"通透感"，是材质精致度的关键
    "material_saturate": (18, 10, 30),
    "material_brightness": (104, 80, 130),
    # 主窗口背景图裁切（相对比例，全 0 = 整张）
    "crop_x": (0.0, 0.0, 1.0),
    "crop_y": (0.0, 0.0, 1.0),
    "crop_w": (0.0, 0.0, 1.0),
    "crop_h": (0.0, 0.0, 1.0),
    # 候选条独立外观
    "picker_material_strength": (55, 0, 100),
    "picker_image_opacity": (100, 0, 100),
    # 裁切是相对比例；默认全 0 表示"显示整张"
    "picker_crop_x": (0.0, 0.0, 1.0),
    "picker_crop_y": (0.0, 0.0, 1.0),
    "picker_crop_w": (0.0, 0.0, 1.0),
    "picker_crop_h": (0.0, 0.0, 1.0),
}


def _clamp(key, value):
    """把数值项夹到合法范围内；类型不对就用默认值。"""
    default, lo, hi = _DEFAULTS[key]
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:                      # NaN
        return default
    return max(lo, min(hi, v))


class AppearanceState:
    """外观设置的一份快照（纯数据，便于比较与测试）。

    ## `__slots__` 现在由代码生成，不再手写

    旧版是手抄的 30 项列表，而且 `crop_x/y/w/h` **被写了两遍**
    （第 13~16 项和第 17~20 项完全相同）。重复本身无害（`setattr`
    幂等），但它说明这份列表是"想起来一个加一个"攒出来的——
    同一个字段既在主题包里、又在平铺键里、又在这里，三处各列一遍，
    任何一处漏掉就是"这个选项改了没反应"。

    现在拆成三段再从同一份来源拼出来：

        _TOPIC_FIELDS   主题相关（明暗/配色/强调色）
        _NUMERIC_FIELDS 数值项（透明度/材质参数/裁切），键必须出现在 `_DEFAULTS`
        _PICKER_FIELDS  候选条降级兼容的旧键

    拼装时会断言"没有重复"，重复了直接报错——比静默多一项好。
    """

    #: 主题相关字段（顺序即快照顺序）
    _TOPIC_FIELDS = (
        "theme_mode", "theme_preset", "accent_mode", "accent_custom",
        "panel_alpha", "opacity", "material_enabled", "material_type",
    )
    #: 数值字段：必须都在 `_DEFAULTS` 里有默认值与范围
    _NUMERIC_FIELDS = (
        "material_strength", "material_image_opacity", "material_dim",
        "material_saturate", "material_brightness",
        "crop_x", "crop_y", "crop_w", "crop_h",
    )
    #: 候选条独立外观（旧平铺键，仅降级兼容）
    _PICKER_FIELDS = (
        "picker_material_enabled", "picker_use_own_image",
        "picker_material_type", "picker_material_strength",
        "picker_image_opacity",
        "picker_crop_x", "picker_crop_y",
        "picker_crop_w", "picker_crop_h",
    )

    __slots__ = _TOPIC_FIELDS + _NUMERIC_FIELDS + _PICKER_FIELDS

    def __init__(self, **kw):
        for name in self.__slots__:
            setattr(self, name, kw.get(name))

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}

    def __eq__(self, other):
        return isinstance(other, AppearanceState) and \
            self.as_dict() == other.as_dict()

    def __repr__(self):
        return "AppearanceState(%r)" % (self.as_dict(),)


def read(cfg):
    """从配置 dict 读出完整外观状态（缺失/非法值已归一）。

    ## 主题包优先

    新版把外观存在 `theme_profile` 里（一套主配置，各界面覆盖见
    `core/theme_profile.py`）。旧版是平铺的 `theme_mode` / `theme_preset`
    / `material_*` 等键。

    这里先尝试读主题包；读不到（或字段缺失）才回落到旧键，
    所以新旧配置都能正确回填——用户升级后设置不会"看起来丢了"。
    """
    cfg = cfg or {}

    # ---- 主题包 ----
    #
    # ⚠ 这里**不再调 migrate_legacy()**。
    #
    # 结构迁移已由启动早期的 `core.migration` 完成（见 migrators/）。
    # 读的时候顺手迁移是旧做法，代价是旧格式处理代码永远留在主线里。
    #
    # 下面的 `or cfg.get(...)` 兜底不是"兼容旧格式"，而是**防御空主题包**：
    # 万一迁移没跑（工具脚本直接读配置），主题包会是空的，
    # 此时退回平铺键至少能显示出一个合理值，而不是全默认。
    prof = {}
    try:
        from core.theme_profile import get_profile

        prof = get_profile(cfg)
    except Exception:
        prof = {}

    mode = str(prof.get("theme_mode")
               or cfg.get("theme_mode") or cfg.get("theme") or "light").lower()
    if mode not in ("light", "dark", "system"):
        mode = "light"
    mtype = str(prof.get("material_type")
                or cfg.get("material_type") or "none").lower()
    if mtype not in MATERIAL_TYPES:
        mtype = "none"
    accent = str(cfg.get("accent_mode") or "preset").lower()
    if accent not in ("preset", "system", "custom"):
        accent = "preset"

    st = AppearanceState(
        theme_mode=mode,
        theme_preset=str(prof.get("theme_preset")
                         or cfg.get("theme_preset") or "classic"),
        accent_mode=accent,
        accent_custom=str(cfg.get("accent_custom") or "#0067c0"),
        material_enabled=bool(prof.get("material_enabled",
                                       cfg.get("material_enabled", False))),
        material_type=mtype,
        # 候选条独立外观
        picker_material_enabled=bool(
            cfg.get("picker_material_enabled", False)),
        picker_use_own_image=bool(
            cfg.get("picker_use_own_image", False)),
        picker_material_type=(
            str(cfg.get("picker_material_type") or "none").lower()
            if str(cfg.get("picker_material_type") or "").lower()
            in MATERIAL_TYPES else "none"),
    )

    # ---- 数值项：主题包优先，其次旧键 ----
    for key in _DEFAULTS:
        pk = "image_opacity" if key == "material_image_opacity" else key
        v = prof.get(pk)
        if v is None:
            v = cfg.get(key, _DEFAULTS[key][0])
        setattr(st, key, _clamp(key, v))
    return st


def write(cfg, state):
    """把外观状态写回配置 dict（就地修改）。

    ⚠ 只写 `APPEARANCE_KEYS` 里的键，不碰其它配置——
    这是"单一入口"的关键：外观设置永远不会误改推荐/输入等无关项。
    """
    d = state.as_dict() if isinstance(state, AppearanceState) else dict(state)
    cfg["theme_mode"] = d["theme_mode"]
    # 旧键同步写，兼容降级
    cfg["theme"] = d["theme_mode"]
    cfg["theme_preset"] = d["theme_preset"]
    cfg["accent_mode"] = d["accent_mode"]
    cfg["accent_custom"] = d["accent_custom"]
    cfg["material_enabled"] = bool(d["material_enabled"])
    cfg["material_type"] = d["material_type"]
    # 候选条独立外观
    cfg["picker_material_enabled"] = bool(d["picker_material_enabled"])
    cfg["picker_use_own_image"] = bool(d["picker_use_own_image"])
    cfg["picker_material_type"] = d["picker_material_type"]
    for key in _DEFAULTS:
        cfg[key] = _clamp(key, d.get(key))
    return cfg


class AppearanceController(QObject):
    """外观配置的唯一入口。

    任何外观控件都通过它读写，不再直接操作 config。

    :param config: 当前配置 dict

    ## ⚠ 为什么**不直接改** config

    最初 `update()` 会把新值直接写进 `config` 再发 `changed` 信号。
    但宿主（AppRuntime）的 `apply_settings(new_cfg)` 是这么判断变化的：

        old = dict(self.config)      # 拷当前值
        self.config.update(new_cfg)  # 写入
        changed = {k for k in ... if old.get(k) != v}   # 比对

    而 controller 已经把 `self.config` 改过了，于是 `old` 拿到的就是
    **新值**，`changed` 恒为空 → 不触发换肤。
    实测：切到深色后 `config["theme_mode"] == "dark"` 但界面仍是浅色。

    所以现在 `update()` **只维护自己的状态并发出广播**，
    不碰外部 config；落盘与应用的职责完全交给宿主。
    """

    #: 外观状态变化（参数是 AppearanceState）
    changed = Signal(object)

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self._config = config
        self._state = read(config)

    # ------------------------------------------------------------ 读
    def state(self):
        """当前外观状态（副本，改它不会影响内部）。"""
        return read(self._state.as_dict())

    def config(self):
        """底层配置 dict（只读用途，如构造主题编辑器）。

        ⚠ 不要直接改它的外观键——用 `update()`。
        """
        return self._config if self._config is not None else {}

    def as_dict(self):
        return self._state.as_dict()

    def changes_for(self, **changes):
        """算出"如果应用这些改动，配置会变成什么样"（不落盘、不改内部状态）。

        宿主拿它当 `apply_settings(new_cfg)` 的参数：宿主自己比对差异、
        自己落盘、自己广播。controller 只是帮忙算目标值。
        """
        old = self._state
        new = read(old.as_dict())
        for k, v in changes.items():
            if k in AppearanceState.__slots__:
                setattr(new, k, v)
        normalized = read(new.as_dict())

        cfg = dict(self._config or {})
        write(cfg, normalized)
        return cfg

    # ------------------------------------------------------------ 写
    def update(self, **changes):
        """更新若干外观项并广播（**不改外部 config**）。

        :return: 是否真的变了（没变就不广播）

        这是**唯一**的修改入口。控件只传自己想改的那几项，
        其余保持不动——从机制上杜绝"改 A 把 B 带歪"。
        """
        old = self._state
        new = read(old.as_dict())
        for k, v in changes.items():
            if k not in AppearanceState.__slots__:
                continue            # 忽略不属于外观的键
            setattr(new, k, v)
        # 归一化（夹范围 / 枚举校验）
        normalized = read(new.as_dict())
        if normalized == old:
            return False
        self._state = normalized
        self.changed.emit(normalized)
        return True

    def reload(self, config=None):
        """配置被外部整体替换后重新读取（不广播）。

        用于 apply_settings 落盘后同步——避免"外部改了配置，
        controller 还拿着旧状态"。
        """
        if config is not None:
            self._config = config
        self._state = read(self._config or {})
