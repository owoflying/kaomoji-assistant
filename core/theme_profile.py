"""主题包：一套主配置，所有窗口自动沿用；也可单独覆盖某个窗口。

## 要解决的问题

之前每个窗口各存一份 `picker_*` 之类的配置项，加一个窗口就要加一批键，
最后变成：

    material_enabled / material_type / ...     主窗口
    picker_material_enabled / picker_...       候选条
    （日志窗口？没有）
    （插件弹窗？没有）

用户反馈的核心痛点就是这个——"一些独立窗口还是没有主题功能"、
"最好实现一个完整主题包功能，有一个主配置，其他界面自动沿用"。

## 设计

    ThemeProfile（主配置）
        记载"背景图 / 材质 / 透明度 / 主题模式"这一整套外观。

    每类窗口（surface）默认**完整沿用主配置**，
    只有在用户显式改了某个窗口的设置时才产生一条**覆盖**（overlay）。

    resolve(surface) -> 实际生效的参数
        主配置  ←  表面覆盖层  （后者只覆盖它写了的那几项）

## 表面（surface）

    "main"      主窗口
    "picker"    候选条
    "log"       日志窗口
    "plugin"    插件弹窗
    "dialog"    其它对话框（更新/欢迎/组合/提取）

新增窗口只要报一个 surface 名，**无需新增任何配置键**。

## 存储

    配置里两个键：
        "theme_profile":   { ...整套主配置... }
        "surface_overrides": { "picker": {只写差异项}, ... }

旧版本散落的 `material_*` / `picker_*` 键在迁移时并入主配置，
用户升级后不会丢设置。
"""
import copy

#: 各个表面（窗口类别）→ 显示名
#:
#: ⚠ 这里不再手工维护，而是从 `core.surface_spec.SPECS` 派生。
#: 新增界面只需在能力表里登记一条，这个字典自动跟上——
#: 两处各写一份正是"界面列表和实际能力对不上"的来源。
from core.surface_spec import all_specs as _all_specs  # noqa: E402

SURFACES = {s.key: s.title for s in _all_specs()}

#: 各表面自己的背景图槽位（供 ui/window_material 之外的地方查询）
SURFACE_IMAGE_SLOTS = {s.key: s.image_slot for s in _all_specs()}

#: 字段定义统一放在 `core/theme_fields.py`——那里不依赖任何 core 模块，
#: 所以 `surface_spec` 和本模块都能安全引用，不再形成循环导入。
from core.theme_fields import (  # noqa: E402
    ACCENT_MODES, ALL_FIELDS, DEFAULT_PROFILE, MATERIAL_TYPES, RANGES,
    THEME_MODES,
)

#: 本模块对外提供的公开名字（`ALL_FIELDS` 等是**转发**给下游用的，
#: 本模块内部不一定用到，但外部一直从 here 取，保留以免破坏调用点）
__all__ = [
    "ACCENT_MODES", "ALL_FIELDS", "DEFAULT_PROFILE", "MATERIAL_TYPES",
    "RANGES", "THEME_MODES",
    "SURFACES", "SURFACE_IMAGE_SLOTS", "clear_override",
    "effective_image_slot", "get_overrides", "get_profile",
    "has_override", "migrate_legacy", "normalize", "resolve",
    "set_override", "set_profile", "sync_flat_keys",
]

#: 兼容旧引用名（本模块内部一直用 `_RANGES` 等私有名）
_RANGES = RANGES
_MATERIAL_TYPES = MATERIAL_TYPES
_THEME_MODES = THEME_MODES
_ACCENT_MODES = ACCENT_MODES


def _clamp(name, value, default):
    """把数值字段夹到合法范围；类型不对就用默认值。"""
    lo, hi = _RANGES[name]
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:                       # NaN
        return default
    return max(lo, min(hi, v))


def normalize(profile):
    """把一份（可能不完整的）主题包补全并归一化。

    缺失字段用默认值补齐，非法值回退默认——这样调用方永远拿到
    一份字段齐全、取值合法的配置。
    """
    out = {}
    src = profile or {}
    for key, default in DEFAULT_PROFILE.items():
        v = src.get(key, default)
        if key in ("theme_mode",):
            out[key] = v if v in _THEME_MODES else default
        elif key == "accent_mode":
            out[key] = v if v in _ACCENT_MODES else default
        elif key == "material_type":
            out[key] = v if v in _MATERIAL_TYPES else default
        elif key in _RANGES:
            out[key] = _clamp(key, v, default)
        elif key in ("material_enabled",):
            out[key] = bool(v)
        else:
            out[key] = v if isinstance(v, str) else default
    return out


def migrate_legacy(cfg):
    """把旧版本散落的键并入 `theme_profile` / `surface_overrides`。

    .. deprecated:: 2026-12
       这是 **schema 1 → 2 的迁移逻辑**，已由外部迁移器接管：

           migrators/migrate_001_theme_profile.py

       主线**不再调用本函数**。`get_profile()` 现在只做纯归一化，
       假设数据已经是当前格式（启动早期由 `core/migration` 保证）。

    ## 为什么还留着这个函数

    两个用途，都不是"运行时兼容"：

    1. **迁移器的一致性参照**：`tests/test_schema_migration.py` 会比对
       "外部迁移器产出的结果"与"本函数的结果"是否一致，
       保证迁移器没有走偏；
    2. **降级兜底**：如果某个环节漏跑了迁移，调用方还能手工调用它
       把数据救回来。

    ## 与 normalize 的分工

        migrate_legacy  把**旧结构**转成新结构（一次性，历史逻辑）
        normalize       把**新结构**里的非法值修正（每次都跑，纯函数）

    旧逻辑留在主线里，每加一个新格式就多一个分支，永远不会删。
    所以从这一版起，结构迁移一律走 `migrators/`，本函数只增不改。
    """
    if not cfg:
        return cfg
    _existing = cfg.get("theme_profile")
    _needs_migrate = (
        "theme_profile" not in cfg
        or not isinstance(_existing, dict)
        or not _existing
    )
    if _needs_migrate:
        legacy = {}
        # 主配置：从旧键抄一份
        for old, new in (
                ("panel_alpha", "panel_alpha"),
                ("theme_mode", "theme_mode"),
                ("theme", "theme_mode"),
                ("theme_preset", "theme_preset"),
                ("accent_mode", "accent_mode"),
                ("accent_custom", "accent_custom"),
                ("material_enabled", "material_enabled"),
                ("material_type", "material_type"),
                ("material_strength", "material_strength"),
                ("material_saturate", "material_saturate"),
                ("material_brightness", "material_brightness"),
                ("material_dim", "material_dim"),
                ("material_image_opacity", "image_opacity")):
            if old in cfg and new not in legacy:
                legacy[new] = cfg[old]
        cfg["theme_profile"] = normalize(legacy)

    if "surface_overrides" not in cfg:
        ovr = {}
        _old_defaults = {
            "picker_material_type": "none",
            "picker_material_strength": 55,
            "picker_image_opacity": 100,
            "picker_crop_x": 0.0,
            "picker_crop_y": 0.0,
            "picker_crop_w": 0.0,
            "picker_crop_h": 0.0,
        }
        picker = {}
        for old, new in (
                ("picker_material_type", "material_type"),
                ("picker_material_strength", "material_strength"),
                ("picker_image_opacity", "image_opacity"),
                ("picker_crop_x", "crop_x"),
                ("picker_crop_y", "crop_y"),
                ("picker_crop_w", "crop_w"),
                ("picker_crop_h", "crop_h")):
            if old in cfg and cfg.get(old) != _old_defaults.get(old):
                picker[new] = cfg[old]
        if cfg.get("picker_material_enabled"):
            picker["material_enabled"] = True
        if cfg.get("picker_use_own_image") or picker:
            ovr["picker"] = picker
        cfg["surface_overrides"] = ovr
    return cfg


def get_profile(cfg):
    """取主配置（已归一化），并把平铺键刷成同一份值。

    ## 这里**不再**做格式迁移

    上一版的实现是：

        migrate_legacy(cfg)                 # ← 旧结构 → 新结构（历史逻辑）
        prof = normalize(cfg.get("theme_profile"))
        sync_flat_keys(cfg)

    第一行意味着**每次读取都跑一遍迁移逻辑**，于是：

        * 旧格式的处理代码永远留在主线里，每加一个新格式就多一个分支
        * 迁移是破坏性写入，每次读取都有写盘失败的风险
        * 幂等性写错一次，数据就会被反复改写

    现在结构迁移由**外部迁移器**在启动早期一次性完成
    （`migrators/` + `core/migration.py`），本函数只做两件事：

        1. `normalize()`  把当前格式里的非法值修正（纯函数，每次都跑）
        2. `sync_flat_keys()`  把平铺键刷成主题包的派生值

    ## 前置条件（很重要）

    调用本函数时，**数据必须已经是当前 schema**。
    这个保证由启动流程提供：`main._run_migration_step()` 在任何
    `load_config()` 之前跑完迁移。

    如果某个调用点绕过了启动流程（比如工具脚本直接读一份老配置），
    它拿到的是"没迁移过的结构"——表现是主题包为空、全部退回默认值。
    这**不会崩溃**，但会看起来像"设置丢了"。工具脚本应当显式调用
    `migrate_legacy()` 或 `core.migration.migrate()`。

    ⚠ `sync_flat_keys` 是**有副作用的**（会写 cfg）。它改的只是派生值，
    不改变任何语义，但调用方如果传进来的是一份"只读视图"要自己注意。
    """
    _ensure_profile(cfg)
    prof = normalize(cfg.get("theme_profile"))
    cfg["theme_profile"] = prof
    sync_flat_keys(cfg)
    return prof


def _ensure_profile(cfg):
    """主题包缺失时，从平铺键补一份**最小可用的**结构。

    ## 为什么不能直接删掉 migrate_legacy 就完事

    启动流程保证了"读配置之前数据已迁移"。但有两个场景绕过了它：

        1. **测试/工具脚本**自己拼一个 dict 直接调 `get_profile()`
           （`tests/test_unified_window.py` 的 `_config()` 就是）；
        2. 主程序极早期的弹窗（欢迎页、更新提示）在迁移完成前就要取主题。

    实测后果不是崩溃，而是更糟的**静默错乱**：

        输入 {'theme': 'dark'} → get_profile() 返回 theme_mode='light'
        → 而且把 cfg['theme_mode'] 反向同步成 'light'

    用户明明设了深色，界面却是浅色，配置还被改写了。

    ## 与 migrate_legacy 的区别

        migrate_legacy     完整的 schema 1 → 2 转换（含 picker 旧键、
                           默认值判定等历史细节），只应由迁移器调用
        _ensure_profile    只做"最小引导"：主题包不存在时，把**已经存在于
                           平铺键上的当前值**搬进来，保证读到的不是默认值

    刻意**不复制 picker 旧键**——那是真正的历史包袱，交给迁移器。
    这样主线里只剩一张平铺键对照表，而不是 90 行带各种特判的迁移逻辑。

    ## 为什么必须是全字段而不是只挑几个

    `DEFAULT_CONFIG` 里 `theme_profile` 的默认值是 **None**。
    也就是说**全新安装的第一次启动**，所有外观值都只在平铺键里。
    只引导明暗/配色的话，新装用户调过的不透明度、材质参数
    在第一次读的时候会全部显示成默认值——看起来像"设置没保存"。
    """
    existing = cfg.get("theme_profile")
    if isinstance(existing, dict) and existing:
        return          # 已有主题包，不动

    seeded = {}
    for field, flat in _FLAT_KEYS.items():
        v = cfg.get(flat)
        if v is not None:
            seeded[field] = v
    # 更老的 `theme` 键：仅在 theme_mode 缺失时用它
    if "theme_mode" not in seeded and cfg.get("theme") is not None:
        seeded["theme_mode"] = cfg.get("theme")
    if seeded:
        cfg["theme_profile"] = normalize(seeded)


#: 主题包字段 → 平铺旧键。**单向派生表**，唯一来源就是这里。
#:
#: ## 为什么要有这张表
#:
#: 旧版把外观同时存在两处：主题包（`theme_profile`）和平铺键
#: （`theme_mode` / `theme_preset` / `material_*` / `panel_alpha`…）。
#: 两处都能写、都能读，谁先写谁后写决定了哪一处生效。
#:
#: 实测后果：`config.json` 里 `accent_custom` 出现过**三个不同的值**
#:
#:     平铺键        #9ec0b6      ← 用户在设置页刚改的
#:     theme_profile #0067c0      ← 迁移那一刻的快照
#:     DEFAULT       #0067c0
#:
#: 渲染路径全读主题包，所以用户改的强调色**重启后就丢了**，
#: 而当场看着像生效（因为当场走的是平铺键那条旧路径）。
#:
#: ## 现在的规则
#:
#:     写：只写 theme_profile，「然后」用这张表把平铺键刷成同一份值
#:     读：一律 get_profile()，不直接读平铺键
#:
#: 平铺键从此是**派生产物**，不是第二个真相源。保留它们只为两件事：
#: 旧版本降级读、以及插件/测试里既有的 `cfg["theme_mode"]` 取值。
_FLAT_KEYS = {
    "theme_mode": "theme_mode",
    "theme_preset": "theme_preset",
    "accent_mode": "accent_mode",
    "accent_custom": "accent_custom",
    "panel_alpha": "panel_alpha",
    "material_enabled": "material_enabled",
    "material_type": "material_type",
    "material_strength": "material_strength",
    "material_saturate": "material_saturate",
    "material_brightness": "material_brightness",
    "material_dim": "material_dim",
    "image_opacity": "material_image_opacity",
}

#: 主题包字段 → 平铺「候选条」旧键（降级兼容用，新代码不读）
_LEGACY_PICKER_KEYS = {
    "material_enabled": "picker_material_enabled",
    "material_type": "picker_material_type",
    "material_strength": "picker_material_strength",
    "image_opacity": "picker_image_opacity",
    "crop_x": "picker_crop_x",
    "crop_y": "picker_crop_y",
    "crop_w": "picker_crop_w",
    "crop_h": "picker_crop_h",
}


def sync_flat_keys(cfg):
    """把主题包的值**单向派生**到平铺键上（就地修改）。

    这是全项目唯一允许写平铺外观键的地方。任何想改外观的代码都应
    先 `set_profile()`，由它转调本函数，而不是自己去写 `cfg["theme_mode"]`。

    :return: 实际发生变化的键集合（供调用方判断要不要刷新）
    """
    prof = normalize(cfg.get("theme_profile"))
    cfg["theme_profile"] = prof
    changed = set()
    for field, flat in _FLAT_KEYS.items():
        value = prof.get(field)
        if cfg.get(flat) != value:
            changed.add(flat)
        cfg[flat] = value
    # `theme` 是更老的兼容键，它和 theme_mode 必须同步
    if cfg.get("theme") != prof["theme_mode"]:
        changed.add("theme")
    cfg["theme"] = prof["theme_mode"]
    return changed


def set_profile(cfg, profile):
    """写回主配置，并把平铺键**单向派生**出去。

    ## 为什么不再"各写一份"

    旧实现手工列了 11 行 `cfg["material_xxx"] = p[...]`。漏一项就分叉，
    而且每加一个字段就得记得在这里再加一行——`accent_mode` /
    `accent_custom` 当年就是这么漏掉的，于是强调色永远停在迁移快照。

    现在改成查 `_FLAT_KEYS` 表，字段增减只需改一处。
    """
    cfg["theme_profile"] = normalize(profile)
    sync_flat_keys(cfg)
    return cfg


def get_overrides(cfg):
    """取所有表面的覆盖层（已按能力表过滤掉不支持的字段）。

    ⚠ **空覆盖层也会保留**（值仍是 `{}`）。

    空覆盖层表示"这个界面已独立，但还没改过任何值"。如果这里把它
    过滤掉，`has_override()` 就会认为"没开独立"，于是开关自己弹回去、
    改动写不进去——正是"候选条改了不刷新"的成因。
    """
    raw = cfg.get("surface_overrides") or {}
    out = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            out[k] = _filter_by_capability(k, v)
    return out


def _filter_by_capability(surface, patch):
    """把覆盖项里**该界面不支持**的字段剔除。

    ## 为什么必须在数据层过滤

    外观页理论上只渲染该界面支持的能力，但覆盖层可能来自旧版本、
    来自手工编辑的 config.json、或者将来某个调用点写错了。与其
    到处假设「调用方不会写多余字段」，不如在落盘边界统一兜住：

    * 写：`set_override` 只存支持的字段
    * 读：`get_overrides` 只返回支持的字段

    这样即使上层出 bug，也不会让「候选条」突然带上裁切参数、
    或让「对话框」出现背景图，导致后续 `resolve()` 出现无法解释的值。
    """
    from core.surface_spec import spec

    allowed = spec(surface).fields
    return {k: v for k, v in patch.items() if k in allowed}


def has_override(cfg, surface):
    """某个表面是否**开着**独立配置。

    ## 语义：看"键在不在"，不看"里面有没有东西"

    覆盖层可以是空的 `{}` —— 那表示"这个界面已独立，但还没改过任何值"，
    此时 `resolve()` 会把主配置的值原样给它（因为合并时覆盖层没有键）。

    如果这里用 `bool(ovr.get(surface))` 判断，空覆盖层会被当成
    "没开独立"，于是：

        * 界面上「独立配置」开关一打开就自己弹回去
        * `_push` 走 else 分支直接 return —— 改了任何东西都不生效

    实测症状：给候选条开独立后改主题，下拉框看着变了，
    候选条却永远不刷新（因为 `_push` 一次都没执行）。
    """
    raw = cfg.get("surface_overrides") or {}
    return isinstance(raw.get(surface), dict)


def set_override(cfg, surface, patch):
    """给某个表面写覆盖项（只写差异，且只写该界面支持的字段）。

    :param patch: dict

        * 非空 → 把这些字段写进覆盖层（该界面不支持的会被过滤掉）
        * 空 dict → **保留空的覆盖层**（表示"已独立、尚未改任何值"）

    想彻底取消独立配置请用 `clear_override()`。
    """
    ovr = cfg.setdefault("surface_overrides", {})
    cleaned = _filter_by_capability(surface, patch or {})
    ovr.setdefault(surface, {}).update(cleaned)
    return cfg


def clear_override(cfg, surface):
    """恢复某个表面为"沿用主配置"。"""
    (cfg.get("surface_overrides") or {}).pop(surface, None)
    return cfg


def resolve(cfg, surface="main"):
    """算出某个表面**实际生效**的完整参数。

        主配置  ←  该表面的覆盖层

    :return: dict，字段与 DEFAULT_PROFILE 一致且已归一化
    """
    profile = get_profile(cfg)
    if surface == "main":
        # 主窗口永远用主配置本身
        return profile
    patch = get_overrides(cfg).get(surface) or {}
    if not patch:
        return profile
    merged = copy.copy(profile)
    merged.update({k: v for k, v in patch.items() if k in DEFAULT_PROFILE})
    return normalize(merged)


def effective_image_slot(cfg, surface):
    """某个表面该用哪张背景图。

    :return: 背景图命名空间名（见 ui/window_material.SLOT_*）；None 表示
             "这个界面不支持独立背景图，必须沿用主窗口那张"

    ## 旧实现的严重缺陷

    原来是硬编码的：

        if surface == "picker" and has_override(cfg, "picker"):
            return "picker_background"
        return "background"

    只有 picker 有独立槽位，其它表面**一律返回 "background"**。
    于是给「托盘菜单」点「清除背景图」，清掉的是**主窗口的图**——
    用户明确反馈过这个问题。

    ## 现在

    槽位由能力表（`core.surface_spec`）声明，每个支持独立图的界面
    有自己互不覆盖的槽位。新增界面只要在表里登记 `image_slot` 即可。
    """
    from core.surface_spec import spec

    sp = spec(surface)
    if surface == "main":
        return "background"
    if not sp.own_image or not sp.image_slot:
        # 没有自己的槽位 → 返回 None。
        #
        # **取图**和**删图**是两回事：
        #   * 删图：拿到 None 就知道"这个界面没有独立图可删"，
        #     从数据层堵死"给菜单点清除却删了主图"（用户反馈过）
        #   * 取图：调用方（material_composer）必须把 None 回落成
        #     SLOT_MAIN，否则菜单/对话框会突然没有背景图
        return None
    if not has_override(cfg, surface):
        # 还没打开「独立配置」→ 沿用主窗口那张
        return "background"
    # 开了独立配置 → **完全用自己的槽位**
    #
    # 这里刻意不判断"自己的图存不存在"：
    # 开了独立配置就意味着这个界面不再继承主窗口的外观，
    # 没设图时它就该显示纯色面板，而不是"偷偷用回主窗口那张"。
    #
    # （曾经加过"没图就回落主窗口"的兜底，结果是：用户明明开了独立、
    #  还没设图，界面却突然出现主窗口的背景图，和预期完全相反。）
    return sp.image_slot
