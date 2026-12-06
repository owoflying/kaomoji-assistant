"""主题数据流守卫：防止「改动被静默丢弃」这类 bug 再次出现。

## 为什么需要它

同一个 bug 在这套主题系统里出现了**至少四次**，表现各不相同：

    * 「选择显示区域」点击无反应     —— 裁切字段没进 alias 表
    * 换主题后界面停在原主题         —— theme_mode 没进 alias 表
    * 主题编辑器改强调色点确定没反应  —— 色板已写盘，diff 恒为空
    * 深浅色下拉变了但界面不变        —— 先改 config 再拷快照，diff 恒为空

它们其实是**同一个根因的两次不同表现**：

    1. 「字段白名单」是手写的 → 新增字段必然漏
    2. 「改动判定」依赖值比对 → 值提前写入后就永远判定为"没变"

两者共同的结果都是：**用户操作了，但系统静默什么都不做**。
这才是它反复恶心人的原因——不报错、不写日志，只能靠人肉复现。

本文件把两条不变量固化成测试：

    不变量 A：外观页能发出的每个字段，都必须存在于主题包字段表
    不变量 B：_push 的字段白名单必须由字段表派生，不能手写
"""
import io
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _read(rel):
    with io.open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _appearance_pushed_keys():
    """从外观页源码里抽出所有 `_push(...)` 会被用到的键名。

    三种来源：
        * `self._push(xxx=...)` 直接写死的键
        * `lambda *_a: self._push(...)` 里的键
        * `_push_from_slider` 之流的间接调用（这里靠滑块 key 约定）
    """
    src = _read("ui/pages/appearance_page.py")
    keys = set()
    # 抓所有 _push( 之后的 xxx= 形式
    for m in re.finditer(r"_push\(([^)]*)\)", src):
        args = m.group(1)
        for km in re.finditer(r"(\w+)\s*=", args):
            keys.add(km.group(1))
    return keys


def test_appearance_push_keys_are_all_known_fields():
    """**不变量 A**：外观页发出的每个字段都必须在主题包字段表里。

    漏一个的后果不是报错，而是那个选项**静默失效**——
    用户点了没反应，日志里也什么都没有。

    如果这条测试红了：说明外观页加了一个新控件，但没把对应字段
    加进 `core.theme_profile.DEFAULT_PROFILE`。
    """
    from core.theme_profile import DEFAULT_PROFILE

    pushed = _appearance_pushed_keys()
    # 这些是控件私有参数，不是主题包字段
    allowed_extra = {
        "self", "changes", "key", "s", "cfg", "crop", "patch",
    }
    unknown = sorted(pushed - set(DEFAULT_PROFILE) - allowed_extra)
    assert not unknown, (
        "外观页会 _push 这些字段，但它们不在 DEFAULT_PROFILE 里：%r\n"
        "后果：用户改了这项会**静默不生效**（没有报错、没有日志）。\n"
        "修法：把字段加进 core/theme_profile.py 的 DEFAULT_PROFILE。"
        % (unknown,))


def test_push_whitelist_is_derived_not_handwritten():
    """**不变量 B**：`_push` 的白名单必须由字段表派生。

    历史上这里是手写的 alias 字典，每加一个主题字段都可能漏写，
    而且漏了完全没有提示。现在必须写成
    `{key: key for key in DEFAULT_PROFILE}` 这种派生形式。

    这条测试的意义：**禁止有人把派生改回手写**。
    """
    src = _read("ui/pages/appearance_page.py")
    assert "for key in DEFAULT_PROFILE" in src, (
        "_push 的字段白名单必须从 DEFAULT_PROFILE 派生，"
        "不要改回手写字典——手写必然漏，漏了就静默失效。")


def test_push_logs_when_field_dropped():
    """丢弃字段时必须写日志。

    静默丢弃是这个主题系统里最贵的 bug 类型：
    排查一次要人肉复现 + 读源码，前后发生过四次。
    留一行 warn，至少让日志里能看见。
    """
    src = _read("ui/pages/appearance_page.py")
    assert "丢弃了未登记的字段" in src, (
        "_push 在丢弃未知字段时必须写 warn 日志，"
        "否则这类问题只能靠人肉复现。")


def test_theme_editor_forces_reload():
    """自定义主题保存后必须**强制重载**，不能依赖 diff。

    自定义主题保存时色板已经写到磁盘，但配置里的 `theme_preset`
    可能本来就是 `custom`——这时 `apply_settings` 的 diff 为空，
    强调色改了也看不见（实测 apply_settings 被调用 0 次）。

    ## 搬到主题市场之后

    主题编辑器的入口从"外观页的「编辑…」"挪到了"主题市场的「新建」"，
    所以强制重载的注入点也跟着走：外观页仍然保留 `_force_reload_cb`
    （市场那边改完色板后由外观页兜底刷新），而市场通过
    `_apply_market_theme()` → `set_profile()` 写入主题包 + 走配置通道。

    所以这里检查的是"重载能力**仍然存在**"，不再限定它在哪个控件里。
    """
    win = _read("ui/unified_window.py")
    assert "_force_reload_theme" in win, (
        "UnifiedSettingsWindow 必须保留强制重载入口，"
        "否则改了强调色但 preset 没变时界面不会刷新。")
    assert "_force_reload_cb" in win, (
        "强制重载入口必须注入给外观页。")

    # 注：外观页自身不再有 `_force_reload_cb` 的**使用点**——
    # 配色编辑已经搬到主题市场，那个回调在外观页里没人调了。
    # 但注入仍然保留在宿主侧（页面属性一直在，插件/未来扩展可用），
    # 所以只检查宿主。这里显式写下原因，免得后人以为漏了检查。


def test_theme_market_writes_profile_not_flat_key():
    """**回归**：应用主题必须写进主题包，不能只写顶层键。

    `get_profile()` 以 `theme_profile` 为唯一真相，忽略顶层的
    `config["theme_preset"]`。只写顶层键的结果是：

        config["theme_preset"] == "midnight"      ← 看着改了
        get_profile(cfg)["theme_preset"] == 旧值   ← 实际没改
        → 界面纹丝不动（实测踩过）

    必须用 `set_profile()` 写入主题包。
    """
    win = _read("ui/unified_window.py")
    i = win.find("def _appearance_set_preset")
    assert i > 0
    j = win.find("\n    def ", i + 10)
    body = win[i:j]
    assert "set_profile" in body, (
        "应用主题必须用 set_profile() 写进主题包——"
        "只写 config['theme_preset'] 不会生效。")


def _strip_comments(text):
    """去掉 `#` 开头的注释行，避免注释里举例的代码造成误报。"""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("#"):
            continue
        out.append(line)
    return "\n".join(out)


def test_snapshot_taken_before_mutating_config():
    """`_push` 必须先拷快照再改配置。

    宿主的 `apply_settings(new_cfg)` 靠 `old` / `new` 比对来判断变化。
    如果先改宿主 config（`cfg` 与宿主是同一个 dict 对象）再拷快照，
    那 `old` 拿到的已经是新值，diff 恒为空 → 换肤分支永不执行。

    实测症状：`config["theme_mode"]` 已经是 dark，但
    `theme_ctrl.current()` 仍是 light，界面完全不变。
    """
    src = _read("ui/pages/appearance_page.py")
    # 找到 _push 函数体
    i = src.find("def _push(self")
    j = src.find("\n    def ", i + 10)
    body = _strip_comments(src[i:j])
    pos_snapshot = body.find("target = dict(cfg)")
    pos_mutate = body.find("set_profile(target")
    assert pos_snapshot > 0, "_push 里必须有 target = dict(cfg) 拷快照"
    assert pos_mutate > 0, "_push 里必须把改动应用到快照上"
    assert pos_snapshot < pos_mutate, (
        "必须先 `target = dict(cfg)` 再改 target——\n"
        "若先改宿主 config 再拷快照，宿主 diff 恒为空，换肤不会生效。")
    # 不能出现直接改宿主 cfg 的调用
    assert "set_profile(cfg," not in body, (
        "不能直接 set_profile(cfg, ...) 改宿主配置，"
        "必须改 target 快照，让宿主自己去落盘+广播。")


def test_animation_switches_are_all_wired():
    """每个动画开关都必须有实际生效的检查点。

    ## 为什么需要这条

    四个动画开关（页面切换 / 按钮悬停 / 候选条 / 开关控件 / 换肤）
    分散在不同文件里，各自检查一处。漏掉任何一处，用户关掉开关后
    那个动画照样播——而**不会报错**，只能靠人肉发现。

    实测踩到过：`page_switch` 只挡住了整体淡入，
    `reveal_page()` 的页内逐块浮现没挡，用户看到的仍然是
    "元素一个个冒出来"，于是反馈"界面切换开关无效"。
    """
    from core.anim_settings import ANIMATIONS

    sources = {
        "page_switch": "ui/unified_nav.py",
        "hover": "ui/hover_feedback.py",
        "picker": "ui/picker_window.py",
        "theme": "ui/theme_fade.py",
        "toggle": "ui/toggle_switch.py",
    }
    missing = []
    for name, _key, label, _desc in ANIMATIONS:
        rel = sources.get(name)
        if rel is None:
            missing.append("%s（没有登记检查点文件）" % label)
            continue
        src = _read(rel)
        if ('_anim_on("%s")' % name) not in src and \
                ("_anim_on('%s')" % name) not in src:
            missing.append("%s（%s 里找不到 enabled(%r) 检查）"
                           % (label, rel, name))
    assert not missing, "动画开关没有生效检查点：\n  " + "\n  ".join(missing)


def test_page_switch_also_gates_intro_reveal():
    """「页面切换」开关必须同时管住页内逐块浮现。

    这是实测踩过的坑：只关整体淡入、没关 `reveal_page()`，
    用户会觉得开关完全无效。

    实现上要保证 `reveal_page(...)` 出现在一个 `if animate:` 分支里
    （`animate` 在 set_page 开头已按开关算好）。
    """
    src = _read("ui/unified_nav.py")
    i = src.find("def set_page")
    j = src.find("\n    def ", i + 10)
    body = src[i:j]

    assert "_anim_on(\"page_switch\")" in body or \
        "_anim_on('page_switch')" in body, (
        "set_page 必须检查 anim_settings.enabled('page_switch')——\n"
        "否则关掉开关后仍有动画。")

    lines = body.splitlines()
    reveal_at = None
    for idx, line in enumerate(lines):
        if "reveal_page(" in line:
            reveal_at = idx
            break
    assert reveal_at is not None, "set_page 里应该调用 reveal_page 做页内浮现"

    # 往上找最近的 if 语句，必须是以 animate 为条件的
    guard = ""
    for k in range(reveal_at, max(-1, reveal_at - 12), -1):
        s = lines[k].strip()
        if s.startswith("if "):
            guard = s
            break
    assert "animate" in guard, (
        "reveal_page 必须包在 `if animate:` 里，当前最近的 if 是：%r\n"
        "否则用户关掉「页面切换」后，页内元素仍会逐个浮现。" % (guard,))


def test_theme_controller_reads_profile_not_flat_key():
    """ThemeController 必须从**主题包**取明暗，不能只读平铺键。

    ## 实测踩到的现象

    用户 config.json 里同时有：

        theme_mode    = light
        theme_profile = {theme_mode: dark, ...}

    主题包是唯一真相，所以 `resolve()` 和外观页下拉框都是 dark，
    但 `ThemeController` 还在读平铺的 `theme_mode`（light）——
    结果**主窗口和托盘停在浅色，必须重启才恢复**。

    重启能好，是因为重启后走的是另一条初始化路径。
    """
    src = _read("ui/theme_controller.py")
    i = src.find("def rebuild")
    j = src.find("\n    def ", i + 10)
    body = src[i:j]
    assert "get_profile" in body, (
        "ThemeController.rebuild 必须用 get_profile() 取明暗/配色——\n"
        "否则会和主题包（唯一真相）不一致，表现为换肤后界面不变。")


def test_glass_menu_cache_key_includes_dark():
    """托盘菜单的玻璃缓存 key 必须包含主题明暗。

    ## 实测踩到的现象

    缓存 key 原本是 `(w, h, id(composer))`。切换深浅色时尺寸不变、
    composer 对象也不换，于是永远命中旧缓存——菜单玻璃底停在上一次的
    颜色，用户以为"换了深浅色托盘不变，必须重启"。

    重启能好，是因为重启后缓存是空的。
    """
    src = _read("ui/glass_menu.py")
    i = src.find("def _render_glass")
    j = src.find("\n    def ", i + 10)
    body = src[i:j]
    assert "dark" in body.split("key = ")[-1].split("\n")[0] or \
        "theme_key" in body, (
        "glass_menu._render_glass 的缓存 key 必须包含主题明暗，\n"
        "否则切换深浅色后菜单玻璃底不会重算（缓存命中旧颜色）。")


def test_override_snapshot_is_complete():
    """打开「独立配置」必须建**空覆盖层**，不能把当前值全量抄进去。

    ## 演进过程（两次都踩过坑，结论写在这里）

    **第一版**：手写 8 个字段建覆盖层，漏了 8 个（含 theme_mode/
    theme_preset）。后果：开独立后改深浅色没反应。

    **第二版**：改成 `for key in DEFAULT_PROFILE` 全量快照。
    字段是齐了，但引入了更隐蔽的问题——

        开独立 → 覆盖层里 theme_mode 已经是"当前值"
        → 用户把下拉改成同一个值 → currentIndexChanged 不触发
        → `_push` 一次都不执行 → 候选条永远不刷新

    也就是说"开独立"这个动作把后续所有改动都吞掉了。

    **现在**：开独立只建 `{}` 空覆盖层（表示"已独立、尚未改过"），
    `resolve()` 合并时用主配置的值填上；用户改哪一项，哪一项才写进
    覆盖层。两个动作彼此独立，不会互相吞掉。
    """
    src = _read("ui/pages/appearance_page.py")
    i = src.find("def _on_follow_toggled")
    assert i > 0
    j = src.find("\n    def ", i + 10)
    body = _strip_comments(src[i:j])

    compact = body.replace(" ", "").replace("\n", "")
    assert "set_override(cfg,surface,{})" in compact, (
        "开「独立配置」应当建空覆盖层（set_override(cfg, surface, {})）——\n"
        "全量快照会让后续所有改动都变成「没有变化」，改动被吞掉。")
    assert "for key in DEFAULT_PROFILE" not in body, (
        "不要在开独立时全量抄当前值：那会让用户改任何一项都被判成"
        "「值没变」，_push 不执行，界面永远不刷新。")


def test_empty_override_counts_as_enabled():
    """空覆盖层必须被认定为"已开独立"。

    如果 `has_override` 用 `bool(...)` 判断，空覆盖层会被当成没开：
    开关一打开就自己弹回去，`_push` 走 else 分支直接 return。
    """
    from core.theme_profile import has_override, set_override

    cfg = {}
    set_override(cfg, "picker", {})
    assert cfg.get("surface_overrides", {}).get("picker") == {}, \
        "set_override 传空 dict 应当保留一个空覆盖层"
    assert has_override(cfg, "picker"), (
        "空覆盖层 = 已独立但未改任何值，必须被认定为已开独立")


def test_empty_override_resolves_to_main_values():
    """空覆盖层下，解析结果应当等于主配置（还没改过任何值）。"""
    from core.theme_profile import resolve, set_override

    cfg = {"theme_profile": {"theme_mode": "dark",
                             "theme_preset": "warm"}}
    set_override(cfg, "picker", {})
    assert resolve(cfg, "picker").get("theme_mode") == "dark"
    assert resolve(cfg, "main").get("theme_mode") == "dark"


def test_every_profile_field_is_snapshotted():
    """反过来验证：DEFAULT_PROFILE 的每个键都能被 resolve 出来。

    覆盖层是按 resolve 的结果拷的，如果某个键 resolve 不出来，
    快照里就会缺它。这条防止将来加字段时 resolve 没跟上。
    """
    from core.theme_profile import DEFAULT_PROFILE, resolve

    cfg = {}
    resolved = resolve(cfg, "picker")
    missing = sorted(set(DEFAULT_PROFILE) - set(resolved))
    assert not missing, (
        "这些主题包字段 resolve() 没有返回，覆盖层快照会漏掉它们：%r"
        % (missing,))


def test_surface_fields_cover_all_profile_fields():
    """能力表的字段必须覆盖主题包的**全部**字段。

    ## 实测踩到的现象

    `surface_spec.ALL_FIELDS` 是手写的分组并集，漏了 `panel_alpha`。
    后果不是报错，而是**所有界面的「透明度」滑块整片消失**——
    页面按能力渲染，能力表说"不支持这个字段"，页面就不画它了。

    这和 `_push` 的 alias 手写漏字段、覆盖层快照手写漏字段是
    **同一类错误**，所以这里直接从 DEFAULT_PROFILE 双向校验。

    另有一个更隐蔽的坑：即使写成"从 DEFAULT_PROFILE 派生"，
    如果在本模块**顶层**求值，会因为循环导入（theme_profile 先
    import 本模块）拿到空值。所以字段表必须**惰性求值**。
    """
    from core.surface_spec import all_fields, spec
    from core.theme_profile import DEFAULT_PROFILE

    fields = set(all_fields())
    profile = set(DEFAULT_PROFILE)
    assert fields == profile, (
        "能力表字段与主题包字段不一致：\n"
        "  主题包有但能力表没有：%r\n"
        "  能力表有但主题包没有：%r\n"
        "缺字段的后果是界面上对应的控件**静默消失**。"
        % (sorted(profile - fields), sorted(fields - profile)))

    # 每个表面都必须支持全部字段（实测所有窗口底层都支持材质/裁切）
    for key in ("main", "picker", "log", "plugin", "menu", "dialog"):
        missing = sorted(profile - set(spec(key).fields))
        assert not missing, (
            "表面 %r 缺少字段 %r——外观页会因此不渲染对应控件。"
            % (key, missing))


def test_every_surface_has_its_own_image_slot():
    """每个表面都要有自己的背景图槽位，互不覆盖。

    ## 实测踩到的现象

    `effective_image_slot()` 原来硬编码"只有 picker 有独立槽位，
    其它一律返回 background"。于是给「托盘菜单」点「清除背景图」，
    删掉的是**主窗口那张图**。

    现在每个表面各有槽位，从数据层杜绝这种误伤。
    """
    from core.surface_spec import all_specs
    from core.theme_profile import effective_image_slot

    slots = {}
    for s in all_specs():
        assert s.image_slot, "表面 %r 没有背景图槽位" % (s.key,)
        assert s.image_slot not in slots, (
            "表面 %r 与 %r 共用了槽位 %r——清一个会误伤另一个"
            % (s.key, slots[s.image_slot], s.image_slot))
        slots[s.image_slot] = s.key

    # 开了独立配置后，必须拿到自己那个槽位（而不是主图）
    for s in all_specs():
        if s.key == "main":
            continue
        cfg = {"surface_overrides": {s.key: {"theme_mode": "dark"}}}
        got = effective_image_slot(cfg, s.key)
        assert got == s.image_slot, (
            "开了独立配置的表面 %r 拿到了槽位 %r，应该是 %r——\n"
            "拿到 background 就意味着清除操作会删掉主窗口的图。"
            % (s.key, got, s.image_slot))


def test_appearance_page_does_not_hardcode_main_slot():
    """外观页不能把背景图操作写死成主窗口槽位。"""
    import re

    src = _read("ui/pages/appearance_page.py")
    body = _strip_comments(src)

    def _scan(text):
        for m in re.finditer(r"(copy_background|clear_background)\(([^)]*)\)",
                             text):
            args = m.group(2)
            if "slot" not in args:
                return m.group(1), args.strip()
        return None

    hit = _scan(body)
    if hit is not None:
        # 命中的可能是 docstring 里的举例。逐行判断：能解析成真实调用
        # 的行里必须带 slot；只在字符串/注释里出现的不算。
        bad = []
        for line in body.splitlines():
            s = line.strip()
            if not s or "def " in s:
                continue
            if re.match(r"^[^《\"']*[\u4e00-\u9fff]", s) and "=" not in s:
                continue
            m2 = re.search(
                r"(copy_background|clear_background)\(([^)]*)\)", s)
            if m2 and "slot" not in m2.group(2) and s.startswith(("ok", "if",
                                                                 "result")):
                bad.append(s)
        assert not bad, (
            "外观页这些调用没传 slot（会用默认主窗口槽位，"
            "在别的界面点「清除」会删掉主窗口的图）：\n  "
            + "\n  ".join(bad))


def test_build_packages_all_readonly_data():
    """打包脚本必须带上全部只读数据。

    ## 实测踩到的现象

    `build.py` 原来逐个写 `--add-data`，漏了 `data/themes.json`。
    结果**发布版没有主题预设**——只剩代码里回落的 classic，
    midnight / warm / contrast 全消失，主题编辑器也失去基底色板。

    而本地源码运行完全正常，这个 bug **只有打包后才暴露**，
    很容易在发布前漏掉。

    这条测试直接检查清单覆盖了 data 目录下的只读文件。
    """
    import os as _os

    root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "build_mod", _os.path.join(root, "build.py"))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    except SystemExit:
        raise AssertionError(
            "build.py 的自检失败：READONLY_DATA 里登记的文件不存在。")
    except Exception as e:
        raise AssertionError("无法导入 build.py：%r" % (e,))

    listed = {rel.replace("/", _os.sep)
              for rel, _desc in getattr(mod, "READONLY_DATA", [])}
    for need in ("data" + _os.sep + "themes.json",
                 "data" + _os.sep + "kaomoji.json",
                 "data" + _os.sep + "emotion_model.json"):
        assert need in listed, (
            "build.py 的 READONLY_DATA 没登记 %r——\n"
            "打包后的 exe 会缺这个文件，而源码运行看不出问题。" % (need,))

    # 参数表现在由 uild_args() 生成，不再有模块级 ARGS 常量。
    #
    # 为什么改：ARGS 在模块**导入时**求值一次，而其中一项指向
    # uild/data_schema.txt —— 那是构建过程中才生成的文件。
    # 全新克隆（或清理过 build 目录）时，导入期算出的 ARGS 指向不存在的
    # 路径，PyInstaller 会**静默跳过**它，打出一个 _internal\data\
    # 为空的坏包：程序能启动，但颜文字库读不出来。
    # 改成函数后每次构建重新求值，且函数内部会先确保该文件存在。
    args = (mod.build_args() if hasattr(mod, "build_args")
            else getattr(mod, "ARGS", []))
    n_add = sum(1 for a in args if a == "--add-data")
    assert n_add >= len(listed), (
        "build.py 只生成了 %d 条 --add-data，但清单里有 %d 项"
        % (n_add, len(listed)))


# ---------------------------------------------------------------------------
# 配置变更通道（core/config_bus.py）
# ---------------------------------------------------------------------------

def test_config_bus_declares_scopes():
    """配置通道必须暴露明确的 scope 常量。"""
    from core import config_bus as CB

    for name in ("CONFIG", "THEME", "SURFACE", "HOTKEY", "AUTOSTART",
                 "FONTS"):
        assert hasattr(CB, name), "config_bus 缺少 scope 常量 %r" % (name,)
    assert set(CB.ALL_SCOPES) >= {"config", "theme", "surface"}


def test_config_bus_commits_config_first():
    """CONFIG（落盘）必须最先执行。

    否则重绘失败时配置还没保存——用户下次启动看到的仍是旧值，
    表现为"改了等于没改"。
    """
    from core import config_bus as CB

    order = []
    r = CB.ScopeRouter()
    r.register(CB.SURFACE, lambda e: order.append("surface"))
    r.register(CB.CONFIG, lambda e: order.append("config"))
    r.commit({}, {"a": 1}, scopes=[CB.SURFACE, CB.CONFIG])
    assert order[0] == "config", order


def test_config_bus_passes_surface():
    """SURFACE scope 必须带上具体界面，而不是"全部"。"""
    from core import config_bus as CB

    seen = []
    r = CB.ScopeRouter()
    r.register(CB.SURFACE, lambda e: seen.append(e.get("surface")))
    r.commit({}, {}, scopes=[CB.SURFACE], surface="picker")
    assert seen == ["picker"], seen


def test_config_bus_handler_error_does_not_block_others():
    """一个 handler 抛异常，不能影响其它 scope。"""
    from core import config_bus as CB

    ran = []
    r = CB.ScopeRouter()

    def boom(_e):
        raise RuntimeError("boom")

    r.register(CB.CONFIG, boom)
    r.register(CB.THEME, lambda e: ran.append("theme"))
    results = r.commit({}, {"x": 1}, scopes=[CB.CONFIG, CB.THEME])
    assert "theme" in ran, "前面的 handler 抛错导致后面没执行"
    assert any(not h.ok for _s, h in results)


def test_edit_preset_button_always_enabled():
    """「编辑…」按钮**始终可用**，不该只在「自定义」时可点。

    ## 实测踩到的现象

    用户在高对比度（contrast）预设下发现编辑按钮能点，但点完取消后
    按钮变灰了——而它本来就应该能点。

    根因是 `_sync_preset_btn()` 写的是：

        setEnabled(currentData() == "custom")

    只有选中「自定义」才可点。但任何预设都可以作为**编辑的起点**
    （编辑器会用当前预设的色板预填），改完保存才转成「自定义」。

    这个按钮的可用性应当只受"当前界面能不能改外观"约束
    （由 `_sync_enabled()` 按独立配置状态决定）。
    """
    src = _read("ui/pages/appearance_page.py")
    i = src.find("def _sync_preset_btn")
    assert i > 0
    j = src.find("\n    def ", i + 10)
    body = _strip_comments(src[i:j])
    assert 'currentData() == "custom"' not in body.replace(" ", ""), (
        "编辑按钮不该用「当前是否 custom」来决定可用性——\n"
        "那会让高对比度等预设下按钮变灰，而它本该可点。")


def test_appearance_page_does_not_edit_colors():
    """外观页不再直接开主题编辑器 —— 配色编辑统一在主题市场。

    ## 为什么要分开

    原来外观页有「编辑…」直接开编辑器，主题市场里又有「新建」。
    两处都能改颜色，用户不知道改哪个才生效，直接问
    "这不和原来外观界面重复了吗"。

    现在的分工：

        外观页    选**当前用哪套** + 透明度/材质/动画
        主题市场  管理**收藏**有哪些：新建、导入、导出、删除

    这条测试盯住"外观页里不要再冒出直接改颜色的入口"。
    """
    src = _read("ui/pages/appearance_page.py")
    i = src.find("def _open_theme_editor")
    assert i > 0
    j = src.find("\n    def ", i + 10)
    body = _strip_comments(src[i:j])

    assert "ThemeEditorDialog" not in body, (
        "外观页不该直接打开主题编辑器——配色编辑统一在主题市场，"
        "两处都能改颜色会让用户不知道哪个生效。")
    assert "_go_theme_market" in body, (
        "外观页的编辑入口应当跳转到主题市场。")


def test_appearance_preset_combo_lists_library_themes():
    """外观页的主题下拉要能选到**主题市场里收藏的主题**。

    否则用户在市场里导入了主题，回到外观页却选不到它，
    等于那个主题只存在于市场页。
    """
    src = _read("ui/pages/appearance_page.py")
    assert "_library_entries" in src, (
        "外观页的主题下拉必须读取主题库。")
    assert "_resolve_market_preset" in src, (
        "收藏主题的 id 不能直接当 theme_preset 用"
        "（resolve_palette 不认识它，会回退到经典）。"
        "必须有解析步骤把它转成 custom。")


def test_nested_override_change_is_detected():
    """**核心回归**：改嵌套的 `surface_overrides` 必须能被识别。

    这是"改了候选条却完全不刷新"的根因：`apply_settings` 靠
    `old.get(k) != v` 比对，而 `surface_overrides` 是同一个字典对象，
    内容变了引用没变 → 判不出来。

    新通道不靠比对：调用方直接声明 scope + surface。
    """
    from core import config_bus as CB
    from core.theme_profile import get_overrides, set_override

    cfg = {}
    set_override(cfg, "picker", {"theme_mode": "light"})
    before_ref = cfg["surface_overrides"]

    dispatched = []
    r = CB.ScopeRouter()
    r.register(CB.SURFACE, lambda e: dispatched.append(e.get("surface")))

    set_override(cfg, "picker", {"theme_mode": "dark"})
    assert cfg["surface_overrides"] is before_ref, (
        "这是复现前提：dict 对象身份没变，diff 才判不出来")

    r.commit(cfg, {}, scopes=[CB.SURFACE], surface="picker")
    assert dispatched == ["picker"], dispatched
    assert get_overrides(cfg)["picker"]["theme_mode"] == "dark"


# ---------------------------------------------------------------------------
# 候选条的全局键鼠钩子（"没显示却吞数字键"）
# ---------------------------------------------------------------------------

def _make_picker(tmp_path):
    from core.config_store import load_config
    from core.kaomoji_data import KaomojiData
    from core.user_state import UserState
    from ui.picker_window import PickerWindow

    d = str(tmp_path / "d")
    os.makedirs(d, exist_ok=True)
    return PickerWindow(KaomojiData(), load_config(),
                        UserState(path=os.path.join(d, "s.json")))


def test_hook_inactive_when_picker_hidden(tmp_path, qapp):
    """**核心回归**：候选条不可见时，全局钩子必须不响应。

    ## 实测踩到的现象（丢字级）

    用户开着输入法打字，程序检测到"输入法活跃"就**不弹**候选条。
    但按数字键时，程序却仍把 1~9 当成"选第 N 个候选"吞掉了——
    打出来的不是他输入的拼音，而是一张颜文字。

    根因：`_hk_active` 是普通字段，只在显示/隐藏时赋值。
    "检测到输入法 → return"这条路径**从不复位**它，于是上一次弹窗
    留下的 True 一直生效。

    现在 `_hk_active` 是属性，硬性要求窗口可见。
    """
    w = _make_picker(tmp_path)
    try:
        # 残留的 True + 不可见 → 必须判为 False
        w._set_hk_active(True)
        assert w._hk_active is False, (
            "候选条不可见时钩子仍判定为激活——会吞掉用户的数字键，"
            "把正在输入的文字替换成颜文字。")

        w.show()
        qapp.processEvents()
        assert w._hk_active is True, "可见时钩子必须生效，否则选不了候选"

        w.hide()
        qapp.processEvents()
        assert w._hk_active is False
    finally:
        w.close()


def test_hook_guard_survives_ime_early_return(tmp_path, qapp, monkeypatch):
    """检测到输入法活跃而拒绝弹出时，钩子必须保持关闭。"""
    import core.ime_guard as IG

    w = _make_picker(tmp_path)
    try:
        # 先让它"显示过"，留下 True
        w._set_hk_active(True)
        w.show()
        qapp.processEvents()

        # 下一次弹出遇到输入法活跃 → 提前 return
        monkeypatch.setattr(IG, "other_ime_active",
                            lambda *a, **kw: (True, "测试输入法"))
        w._present([("(^_^)",)], emotion=None, caret=False)
        qapp.processEvents()

        assert w._hk_active is False, (
            "拒绝弹出后钩子仍然生效——用户按数字键会被吞掉，"
            "输入的文字变成颜文字。")
    finally:
        w.close()

# ---------------------------------------------------------------------------
# 崩溃弹窗：一次崩溃只弹一个窗、日志里只留崩溃本身
# ---------------------------------------------------------------------------

def test_crash_alert_does_not_write_log(qapp):
    """崩溃弹窗本身不能往日志里写"已弹出崩溃提示"。

    ## 实测踩到的现象

    用户反馈"触发崩溃时还是会弹出 2 个弹窗，并且会在日志里重复写
    已弹窗、合并弹窗"。

    根因：`_on_crash_alert` 里调了 `append_log("error", ...,
    "已弹出崩溃提示：...")`。这条日志会触发日志订阅者
    `_on_log_for_dev` → `_dev_error_alert` → **又弹一个窗**。
    于是：一次崩溃 = 两个弹窗 + 两条回显日志。

    崩溃本身已经被 `crash_guard._handle()` 记进日志了，弹窗动作的
    回显是纯噪音，还制造了回路。
    """
    src = _read("app_runtime.py")
    i = src.find("def _on_crash_alert")
    assert i > 0
    j = src.find("\n    def ", i + 10)
    body = _strip_comments(src[i:j])
    # 去掉 docstring（说明文字里会引用这两句做反面举例）
    import re as _re

    code = _re.sub(r'""".*?"""', "", body, flags=_re.S)

    assert "已弹出崩溃提示" not in code, (
        '崩溃回调里仍在写「已弹出崩溃提示」日志——这条日志会触发'
        '日志订阅者再弹一个窗（一次崩溃弹两个弹窗）。')
    assert "已合并崩溃提示" not in code, (
        '崩溃回调里仍在写「已合并崩溃提示」日志——同上，纯噪音。')


def test_dev_log_listener_skips_exception_level(qapp):
    """日志订阅者必须跳过 exception 级（崩溃已由崩溃弹窗告知）。"""
    src = _read("app_runtime.py")
    i = src.find("def _on_log_for_dev")
    assert i > 0
    j = src.find("\n    def ", i + 10)
    body = _strip_comments(src[i:j])

    assert 'if level == "exception"' in body, (
        '日志订阅者没有跳过 exception 级——'
        '崩溃会同时弹「崩溃提示」和「运行时错误」两个窗。')