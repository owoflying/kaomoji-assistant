"""配置读写与「测试功能」门禁。

配置是运行时本地 JSON（`%APPDATA%/KaomojiAssistant/config.json` 或源码根目录），
不随包分发。这里集中三件事：

1. 默认值表——新增配置项只要往 `DEFAULT_CONFIG` 加一行，旧配置文件缺字段也不会报错；
2. 落盘前的门禁归位——`use_test_features` 关闭时把未毕业功能强制恢复默认值，
   防止「只隐藏了 UI、功能却仍在生效」的逃逸；
3. 磁盘读写——唯一的配置读入口与写入口；
4. **类型校验**——手改 config.json 写错类型（如 `"max_recent": "30"`）时
   按默认值回退并记一条日志，绝不让错误类型流进业务代码
   （`int("三十")` 会在启动期直接抛异常）。

刻意不依赖 Qt：配置层要能在无界面环境下被测试。
"""
import json
import os

from core import runtime

DEFAULT_CONFIG = {
    "hotkey": "<ctrl>+<shift>+k",
    # ---- 主题（新结构：三个正交维度）----
    # theme_mode 决定明暗，theme_preset 决定配色方案，两者可自由组合。
    # 旧的 "theme" 键保留可读（迁移用），见 migrate_theme_config()。
    "theme": "light",                  # 兼容旧配置/旧调用方
    "theme_mode": "light",             # light | dark | system
    "theme_preset": "classic",         # classic | midnight | warm | contrast | custom
    "accent_mode": "preset",           # preset | system | custom
    "accent_custom": "#0067c0",        # accent_mode=custom 时的颜色
    "panel_alpha": 0.92,
    # ---- 背景材质（自定义背景图 + 玻璃效果）----
    #: 总开关。关闭后完全忽略背景图和材质，用主题纯色（最省资源）。
    "material_enabled": False,
    #: 材质类型：none / blur（毛玻璃）/ frosted（磨砂）/ fog（雾化）
    "material_type": "none",
    #: 材质强度 0~100（模糊半径、噪点密度、雾化浓度都按它缩放）
    "material_strength": 55,
    #: 背景图不透明度 0~100。
    #:
    #: ⚠ 已废弃，与 `panel_alpha` 合并——两者控制的是同一件事
    #: （"背景能透多少"），同时存在只会让用户困惑。
    #: 保留键位是为了兼容旧配置；新代码不再读取，也不再暴露成滑块。
    "material_image_opacity": 100,
    #: 额外叠一层暗化/提亮 0~100（让上层文字更易读）
    "material_dim": 0,
    # ---- 动画开关 ----
    #
    # 每类动画单独可控。关掉只是变成"瞬间完成"，功能本身不受影响。
    # 低配机器/远程桌面下全关能明显降低 CPU 占用。
    #: 侧边栏切页的淡入过渡
    "anim_page_switch": True,
    #: 按钮悬停/按下的高光过渡
    "anim_hover": True,
    #: 候选条弹出时的淡入 + 上浮
    "anim_picker": True,
    #: 换主题时的"后退 + 遮罩"过渡
    "anim_theme": True,
    #: 开关控件的滑块滑动
    "anim_toggle": True,

    # ---- 候选条独立外观（与主窗口互不影响）----
    #
    # 候选条是弹出在光标附近的小窗口，视觉需求与主窗口完全不同：
    # 它要"看得清字"，主窗口要"背景好看"。所以给一套独立配置。
    "picker_material_enabled": False,
    #: 是否用**单独的背景图**（否则沿用主窗口那张）
    "picker_use_own_image": False,
    #: 候选条材质类型：none / blur / frosted / fog
    "picker_material_type": "none",
    #: 候选条材质强度 0~100
    "picker_material_strength": 55,
    #: 候选条自己的背景图不透明度 0~100
    "picker_image_opacity": 100,
    #: 背景图裁切区域（"只显示图片的一部分"）：x/y/w/h 均为 0~1 的相对比例。
    #: 全 0 表示不裁切、整图铺满。存相对值是为了窗口尺寸变化时不变形。
    "picker_crop_x": 0.0,
    "picker_crop_y": 0.0,
    "picker_crop_w": 0.0,
    "picker_crop_h": 0.0,
    #: 玻璃饱和度倍数 ×10（10 = 1.0x 不变，18 = 1.8x 提艳）。
    #:
    #: 这是"玻璃精致感"的关键：纯模糊只会显得糊，把饱和度提上来
    #: 才有那种通透的彩色玻璃质感。
    "material_saturate": 18,
    #: 玻璃亮度倍数 ×100（100 = 1.0x，104 = 1.04x 轻微提亮）
    "material_brightness": 104,
    "opacity": 0.98,
    "input_method": "direct",
    "max_recent": 30,
    "auto_popup": True,
    #: 打字时按情绪自动推荐颜文字（0 = 完全关闭）
    "emotion_suggest": True,
    #: 是否使用 AI（神经网络）判断情绪。
    #:
    #: 关掉后完全走纯算法（关键词匹配）：可预测、无模型文件读写，
    #: 但看不懂"今天一点都不开心"这类否定句。
    "emotion_use_ai": True,
    #: 推荐灵敏度 0~100：越低越保守（少打扰），越高越容易触发
    "emotion_sensitivity": 50,
    #: 是否根据用户选择持续调整模型（个性化学习）
    "emotion_learning": True,
    "page_size": 3,
    "autostart": False,
    "auto_hide_on_blur": True,
    "developer_mode": False,
    "use_uia_elevation": False,
    "use_test_features": False,
    # 自动更新：启动后延迟检查新版本，下载校验通过后提示安装
    "auto_update": True,
    # 插件启用状态表：{"<plugin_id>": True/False}；未出现的插件视为停用
    "plugins_enabled": {},
    # ---- 主题包（`core/theme_profile` 的存储位置）----
    #
    # ⚠ 这两个键**必须**在这里声明，否则 `validate_config` 不认识它们，
    # 手改 config.json 写错类型会原样流进业务代码。
    #
    # 之前它们确实漏了：`theme_profile` 和 `surface_overrides` 全项目
    # 都在读（`core/theme_profile.py` 整章、`ui/unified_window.py`），
    # 但 DEFAULT_CONFIG 里没有，于是掉进"未知键→原样保留"那条分支，
    # 类型校验完全绕过了。
    #
    # None 是刻意选的默认值：`migrate_legacy()` 会把 None/空 dict 都当作
    # "尚未迁移"，从平铺旧键生成完整主题包。用真实 dict 当默认值反而会
    # 让迁移误判为"已迁移过"。
    "theme_profile": None,
    "surface_overrides": None,
    # ---- 推荐排序（`core/rank_net` / `ui/pages/settings_page`）----
    "rank_learning": True,
    "show_reason_tags": True,
}

#: 允许为 None 的键（默认值是 None 时，`_check_type` 不校验具体类型，
#: 由各自的消费者做归一化）。列出来是为了让"哪些键故意不校验"可见。
_NULLABLE_KEYS = frozenset({"theme_profile", "surface_overrides"})

# 处于测试模式的功能项；值为「关闭态默认」。
#
# **已毕业的功能不再列在这里**。历史记录：
#   * `use_uia_elevation` 曾在此，已转为正式功能（首次使用会在欢迎页给出
#     风险说明并要求勾选确认，见 ui/welcome_dialog.py）；
#   * 插件系统同批毕业，不再受 `use_test_features` 门控。
# 现在这个表只剩「仍在测试中的功能」，新增未毕业功能时加到这里。
TEST_FEATURE_DEFAULTS = {}

# 输入方式中始终可用的默认项。
#
# 三种方式现已全部转为正式功能（原先把非 direct 的视为测试功能，
# 关闭测试模式会被强制回退到 direct）。保留这个常量是为了向后兼容
# 既有调用方与测试，语义改为「所有输入方式都可用」。
ALWAYS_AVAILABLE_INPUT_METHODS = frozenset({"direct", "clipboard", "type"})

# 取值受约束的配置项：值不在集合内即视为非法（回退默认）。
#
# ⚠ theme 保留 ("light","dark","system") 是**旧配置的合法值**，
# 新代码统一读 theme_mode；校验时两者都要认，否则老配置会被判非法。
_CONFIG_ENUMS = {
    "theme": ("light", "dark", "system"),
    "theme_mode": ("light", "dark", "system"),
    # ⚠ theme_preset 不写死枚举：用户自定义主题/未来新增预设的 id 是任意的，
    # 由 theme_presets.resolve_palette() 负责"找不到就回退 classic"。
    # 这里只校验类型（字符串），避免老预设 id 被误判非法。
    "accent_mode": ("preset", "system", "custom"),
    "material_type": ("none", "blur", "frosted", "fog"),
    "picker_material_type": ("none", "blur", "frosted", "fog"),
    "input_method": ("clipboard", "direct", "type"),
}

# 数值项的取值范围（闭区间），越界即回退默认。
_CONFIG_RANGES = {
    "panel_alpha": (0.3, 1.0),
    "opacity": (0.1, 1.0),
    "max_recent": (0, 200),
    "page_size": (1, 20),
    "emotion_sensitivity": (0, 100),
    "material_strength": (0, 100),
    "material_image_opacity": (0, 100),
    "material_dim": (0, 100),
    "material_saturate": (10, 30),
    "material_brightness": (80, 130),
    # 候选条独立外观
    "picker_material_strength": (0, 100),
    "picker_image_opacity": (0, 100),
    "picker_crop_x": (0.0, 1.0),
    "picker_crop_y": (0.0, 1.0),
    "picker_crop_w": (0.0, 1.0),
    "picker_crop_h": (0.0, 1.0),
}


_SHARED_SENTINEL = object()             # 「默认表里没有这个键」的哨兵


def _check_type(key, default, value):
    """value 与默认值的类型是否兼容。

    bool 必须严格匹配——Python 里 `isinstance(True, int)` 为真，若不特判，
    `"auto_popup": 1` 会被当成合法布尔静默接受，而 `"max_recent": True`
    会被当成整数 30 之外的值（True==1），两种情况都是隐藏的类型错误。
    """
    if isinstance(default, bool):
        return isinstance(value, bool)
    if default is None:                 # 无默认值约束的键（未来新增）不校验
        return True
    # 数值项允许 int/float 互通（手写 `"opacity": 1` 很常见），但 bool 除外
    # （`"opacity": true` 是笔误——True==1 会被当成合法数值悄悄生效）。
    # 越界由 _CONFIG_RANGES 单独判定。
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return isinstance(value, type(default))


#: 嵌套结构类配置键 → 期望的顶层类型。
#:
#: `_check_type` 只比对面上的类型，看不懂"这个 dict 里面应该装什么"。
#: 这两个键的默认值是 None（见 `_NULLABLE_KEYS`），所以必须单独校验：
#: 用户把 `"theme_profile": "dark"` 这种写错的情况，不能放过去。
_NESTED_CONFIG_TYPES = {
    "theme_profile": dict,
    "surface_overrides": dict,
}


def validate_config(raw, defaults=None):
    """按 `DEFAULT_CONFIG` 的类型/枚举/范围校验，返回 (清洗后的 dict, 问题列表)。

    纯函数、无副作用，便于离屏单测。规则：
      * 未知键——保留（向前兼容，插件/未来版本可能写入）；
      * 类型不符——回退默认值；
      * 枚举/范围越界——回退默认值；
      * 缺省键——用默认值补齐（与 load_config 的合并语义一致）。
    """
    defaults = DEFAULT_CONFIG if defaults is None else defaults
    cfg = dict(defaults)
    issues = []
    if not isinstance(raw, dict):
        return cfg, ["配置文件顶层不是对象，已整体回退默认配置"]

    for key, value in raw.items():
        default = defaults.get(key, _SHARED_SENTINEL)
        if default is _SHARED_SENTINEL:
            cfg[key] = value                               # 未知键原样保留
            continue
        if not _check_type(key, default, value):
            issues.append(
                "%s 类型错误（期望 %s，实际 %r），已回退默认 %r"
                % (key, type(default).__name__, value, default))
            continue
        # 嵌套结构：默认值是 None 的键，单独校验「如果给了值，必须是对的类型」
        nested = _NESTED_CONFIG_TYPES.get(key)
        if nested is not None and value is not None \
                and not isinstance(value, nested):
            issues.append(
                "%s 类型错误（期望 %s 或 null，实际 %r），已回退默认 %r"
                % (key, nested.__name__, value, default))
            continue
        choices = _CONFIG_ENUMS.get(key)
        if choices is not None and value not in choices:
            issues.append(
                "%s 取值 %r 非法（可选：%s），已回退默认 %r"
                % (key, value, "/".join(choices), default))
            continue
        bounds = _CONFIG_RANGES.get(key)
        if bounds is not None and not (bounds[0] <= value <= bounds[1]):
            issues.append(
                "%s 取值 %r 超出范围 %s~%s，已回退默认 %r"
                % (key, value, bounds[0], bounds[1], default))
            continue
        cfg[key] = value
    return cfg, issues

_SHARED_SENTINEL = object()             # 「默认表里没有这个键」的哨兵


def migrate_theme_config(cfg):
    """把旧配置里的 `theme` 迁移到新的三键结构（就地修改，幂等）。

    ## 为什么需要

    旧版只有一个 `theme` 键，取值 light/dark/system，同时承担了
    "明暗"和"配色"两个语义。新的主题系统把两者拆开：

        theme       (旧)  → theme_mode      (明暗)
                         → theme_preset    (配色，默认 classic)
                         → accent_mode    (强调色来源，默认 preset)

    ## 幂等性

    用 `theme_mode` 是否存在来判断"是否已迁移"。已迁移过的配置
    （哪怕用户又手改了 theme_mode）不会被旧 theme 覆盖。
    这样重复调用、升级后再降级都不会丢设置。

    ## 为什么保留旧键

    `theme` 仍在 DEFAULT_CONFIG 里、仍参与校验：
      * 老版本程序读这份配置时不会因缺 theme 而回退；
      * 大量既有代码/测试仍读 `config["theme"]`。
    `resolve_theme_name()` 会优先用新结构。
    """
    if not isinstance(cfg, dict):
        return cfg
    # 已有新键 = 已迁移，不再动
    if "theme_mode" in cfg:
        return cfg

    old = cfg.get("theme", "light")
    if old in ("light", "dark", "system"):
        cfg["theme_mode"] = old
    else:
        cfg["theme_mode"] = "light"
    cfg.setdefault("theme_preset", "classic")
    cfg.setdefault("accent_mode", "preset")
    cfg.setdefault("accent_custom", "#0067c0")
    return cfg


def load_config():
    """读磁盘配置，经类型校验后与默认值合并（缺失项补默认，非法项回退默认）。

    迁移发生在**校验之前**：旧配置只有 theme，校验时 theme_mode 会被
    默认值补齐，随后迁移把 theme 的值写进 theme_mode，不会被覆盖。
    """
    try:
        with open(runtime.config_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return migrate_theme_config(dict(DEFAULT_CONFIG))
    except OSError:
        return migrate_theme_config(dict(DEFAULT_CONFIG))

    # ⚠ 迁移必须在 validate_config **之前**：校验会用 DEFAULT_CONFIG
    # 补齐所有缺省键（包括 theme_mode），那样迁移函数看到
    # "theme_mode 已存在" 就会跳过，老配置里的 "dark" 永远迁不过来。
    # 所以先在原始 dict 上迁移，再交给校验。
    if isinstance(data, dict):
        migrate_theme_config(data)

    cfg, issues = validate_config(data)
    if issues:
        # 配置层刻意不依赖 Qt，这里不能 import applog（它 import PySide6）；
        # 用标准 logging 兜底，由 install_qt_log_filter 之外的渠道也能看到。
        import logging
        for msg in issues:
            logging.getLogger("kaomoji.config").warning("配置项已回退：%s", msg)
    return cfg


def enforce_test_feature_gate(config):
    """测试模式关闭时，把未毕业的测试功能归位为默认值（就地修改）。

    仅靠隐藏设置 UI 拦不住功能——已开启的测试项其配置位仍会被功能代码读取并生效。
    放在落盘前统一执行，可覆盖设置页保存、开发者页开关测试模式等所有写入路径。

    ⚠ 现已毕业的功能**不受此门控**：UIA 提权、插件系统、三种输入方式
    都是正式功能，关闭测试模式不会把它们关掉或回退。
    """
    if config.get("use_test_features", False):
        return
    for key, default in TEST_FEATURE_DEFAULTS.items():
        config[key] = default


def save_config(config):
    """把配置写入磁盘（先过测试功能门禁）。"""
    enforce_test_feature_gate(config)
    path = runtime.config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=2)
