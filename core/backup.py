"""一键导出 / 导入全部用户数据（换机迁移用）。

## 导出什么

用户数据目录（`app_data_dir()`）里的**全部内容**，按用途分类：

    settings      config.json               所有设置（含外观主题包）
    appearance    user_theme.json           自定义配色的色板
                  background.png            主窗口背景图
                  picker_background.*       候选条背景图
    learning      emotion_model_user.json   情绪模型的自训练数据
                  rank_net.json             推荐网络的训练数据
    usage         user_state.json           使用记录 / 收藏 / 时段统计
    content       user_kaomoji.json         自定义颜文字
                  user_triggers.json        自定义快捷短语
    plugins       plugins/**                各插件的私有设置

**不导出**的东西（明确排除，避免把隐私和无用信息带过去）：

    crashes/                崩溃转储，只对当前机器有诊断价值
    last_seen_version.txt   本机版本记录
    last_update_check.txt   本机检查缓存
    update_pending.txt      本机待更新标记
    welcome_shown.txt       本机「是否看过欢迎页」
    risk_*_shown.txt        本机的一次性提示标记

## 包格式

就是一个 **zip**，里面有 `manifest.json` + 各文件（保持原始相对路径）。

选 zip 而不是自定义格式，理由：
  * 用户能直接用资源管理器打开看里面有什么（不必信任我们的界面）
  * 跨平台、无依赖
  * 出问题可以只取其中几个文件手动放回去

## 导入的安全考虑

导入会覆盖本机数据，属于**破坏性操作**，所以：

  1. 先解析并校验 manifest，包不对就整个拒绝，不做"部分导入"
  2. 导入前把现有数据**自动备份**到 `backup-before-import-<时间>/`
  3. 只写清单里出现的文件，不会把包里多出来的内容乱塞进数据目录
"""
import datetime
import json
import os
import shutil
import zipfile

#: 导出清单：(相对路径, 分类, 中文说明)
#:
#: 用显式白名单而不是"整个目录打包"——数据目录里混着崩溃转储、
#: 版本标记这类只对本机有意义的东西，全打进去既臃肿又容易泄露，
#: 换机后还可能干扰新机器（比如"欢迎页已看过"的标记被带过去）。
EXPORT_FILES = (
    ("config.json", "settings", "所有设置（含外观主题）"),
    ("user_theme.json", "appearance", "自定义配色"),
    ("background.png", "appearance", "主窗口背景图"),
    ("picker_background.jpeg", "appearance", "候选条背景图"),
    ("picker_background.png", "appearance", "候选条背景图"),
    ("emotion_model_user.json", "learning", "AI 情绪训练数据"),
    ("rank_net.json", "learning", "推荐网络训练数据"),
    ("user_state.json", "usage", "使用记录与统计"),
    ("user_kaomoji.json", "content", "自定义颜文字"),
    ("user_triggers.json", "content", "自定义快捷短语"),
)

#: 需要整目录递归导出的子目录：(包内相对路径, 分类, 说明)
#:
#: ⚠ 这里的路径**一律相对数据目录**，所以只能放真正位于 `data_dir` 下的东西。
#:
#: 插件相关的两个目录**不能**写在这里，因为它们的位置由 runtime 决定，
#: 且在两种形态下都可能不在 data_dir 内：
#:
#:     插件本体  plugins_dir()
#:     私有设置  plugin_settings_dir()   ← 源码态在 <项目>/data/ 下
#:
#: 历史上这一项写的是 `("plugins", "plugins", "插件私有设置")`，
#: 路径取 data_dir/plugins（打包态是插件**本体**，源码态不存在），
#: 标注却写"私有设置"，于是「插件设置」永远显示"无数据"。
#: 现在两者都走专门的收集函数（见 `collect` 里的两段）。
EXPORT_DIRS = ()

#: 插件私有设置目录的**包内前缀**。
#:
#: 与插件本体的 `plugin_bodies/` 分开，避免两类内容在包里混在一起。
PLUGIN_SETTINGS_PREFIX = "plugin_settings"

#: 包内路径前缀：插件本体统一放在这个虚拟目录下。
#:
#: ## 为什么不能直接沿用真实路径
#:
#: 插件本体在**数据目录之外**（源码态是 `<项目>/plugins`，
#: 打包态是 `%APPDATA%/KaomojiAssistant/plugins`）。而包里其它文件
#: 都是"相对数据目录"的路径。
#:
#: 如果直接把真实相对路径写进包里，会和「插件私有设置」撞名——
#: 后者在源码态下恰好也叫 `plugins/`（`data/plugin_settings/` 是设置，
#: 但 `EXPORT_DIRS` 当年写的是 `plugins`，扫的其实是数据目录下的
#: `plugins/`，源码态下压根不存在）。这正是插件本体从没被备份过的原因。
#:
#: 用 `plugin_bodies/<插件id>/...` 这个**独立的包内命名空间**，
#: 导入时再映射回 `plugins_dir()`，两个概念彻底分开。
PLUGIN_BODY_PREFIX = "plugin_bodies"

#: 收集插件本体时跳过的文件/目录（不该进备份的东西）
_PLUGIN_SKIP_DIRS = frozenset({"__pycache__", ".git", ".idea", ".vscode",
                               "node_modules", ".pytest_cache"})
_PLUGIN_SKIP_EXT = frozenset({".pyc", ".pyo", ".pyd"})
_PLUGIN_SKIP_NAMES = frozenset({".DS_Store", "Thumbs.db"})

#: 包里清单文件的名字
MANIFEST = "manifest.json"

#: 包的格式版本（将来结构变了靠它判断兼容性）
#:
#: v1：全量导出，manifest 只有 files 列表
#: v2：支持**按分类导出**，manifest 增加 `categories`（本次包含的分类 id）
#:     和 `available`（本机实际有哪些分类可选）。v2 包依然能被只认 v1 的
#:     读法消化（files 结构没变），所以是向后兼容的加法。
#: v3：新增 `plugin_bodies` 分类——插件本体（代码 + 清单）现在会被导出，
#:     包内路径为 `plugin_bodies/<插件id>/...`。v2 包没有这个分类，
#:     导入时它会自然缺席（`normalize_categories` 会丢弃包里不存在的项）。
FORMAT_VERSION = 3

#: 分类 id -> 中文名（界面与摘要共用，**唯一来源**）
CATEGORY_LABELS = {
    "settings": "设置",
    "appearance": "外观",
    "learning": "AI 训练数据",
    "usage": "使用记录",
    "content": "自定义内容",
    "plugins": "插件设置",
    "plugin_bodies": "插件本体",
}

#: 分类的展示顺序
CATEGORY_ORDER = ("settings", "appearance", "learning", "usage",
                  "content", "plugins", "plugin_bodies")

#: 每个分类**导的是什么、导过去会怎样**（给界面上的说明文字用）。
#:
#: ## 为什么这张表要写得这么细
#:
#: 用户勾选「AI 训练数据」时，他其实不知道那是"模型被你的用词习惯带偏之后
#: 学到的权重"。不写清楚，他会以为那是"我的表情包"。同理，「使用记录」
#: 被勾上时应该知道：导入后会把别人的常用排序带过来。
#:
#: 这比"技术性准确性"更重要——**说清后果，用户才能做对选择**。
CATEGORY_INFO = {
    "settings": {
        "title": "设置",
        "detail": "热键、输入方式、候选条条数、自动更新开关等全部偏好。",
        "effect": "导入后这些偏好会被整体替换。",
    },
    "appearance": {
        "title": "外观",
        "detail": "深浅色、配色预设、透明度、材质参数、自定义配色，"
                  "以及主窗口和候选条的背景图文件。",
        "effect": "导入后界面外观会立刻变成备份里的样子。",
    },
    "learning": {
        "title": "AI 训练数据",
        "detail": "情绪模型在你这台机器上「学着学着」积累的权重，"
                  "以及候选条排序网络的训练结果。",
        "effect": "导入后 AI 会按备份主人的用词习惯做判断——"
                  "换人用可能反而不准。",
    },
    "usage": {
        "title": "使用记录",
        "detail": "最近使用、收藏夹、使用次数统计、时段偏好。",
        "effect": "导入后候选条的排序会变成备份里的习惯顺序。",
    },
    "content": {
        "title": "自定义内容",
        "detail": "你自己添加的颜文字（含分组与标签）和快捷短语。",
        "effect": "导入会覆盖同名的现有自定义内容。",
    },
    "plugins": {
        "title": "插件设置",
        "detail": "各插件的私有配置（哪些插件启用、插件自己的选项）。",
        "effect": "导入后插件的开关状态会跟备份一致；"
                  "备份里有、本机没装的插件不受影响。",
    },
    "plugin_bodies": {
        "title": "插件本体",
        "detail": "插件自己的代码与清单（每个插件目录下的 plugin.json 和"
                  "入口脚本等全部文件）。",
        "effect": "导入后这些插件会被**安装到本机**；同名插件会被整个覆盖。"
                  "请注意：插件是能执行任意代码的程序，只应从可信来源导入。",
    },
}

#: 全部可导出的分类（按展示顺序）
ALL_CATEGORIES = CATEGORY_ORDER


def category_label(cat):
    """分类 id → 中文名（未知分类原样返回）。"""
    return CATEGORY_LABELS.get(cat, cat or "其它")


def normalize_categories(categories):
    """把用户给的分类集合规范化成有序 tuple；None 表示"全部"。

    ## 为什么要规范化

    界面会传回来一个可能为空的列表（用户全取消勾选）、可能无序、
    也可能带着不认识的 id。这里统一：

        None / 未传        → 全部（保持"默认全选"的既有语义）
        空列表 []          → **空**（用户明确什么都没选，不能偷偷变成全选）
        含未知 id          → 丢弃未知项
        其它               → 按 CATEGORY_ORDER 排好序

    区分 None 和 [] 是关键：前者是"没传参"，后者是"用户取消了所有勾选"。
    混成一个会导致"取消全选后反而导出了全部"。
    """
    if categories is None:
        return tuple(CATEGORY_ORDER)
    seen = []
    for c in categories:
        if c in CATEGORY_LABELS and c not in seen:
            seen.append(c)
    return tuple(c for c in CATEGORY_ORDER if c in seen)


def _now():
    return datetime.datetime.now()


def _stamp():
    return _now().strftime("%Y%m%d-%H%M%S")


def default_name():
    """默认导出文件名（带时间戳，避免覆盖）。"""
    return "kaomoji-backup-%s.zip" % _stamp()


def _plugins_root(data_dir):
    """插件本体所在目录。

    ## ⚠ 它**不在** data_dir 里（源码态）

    `core.runtime.plugins_dir()` 的语义：

        打包态  %APPDATA%/KaomojiAssistant/plugins   <- 恰好在 data_dir 下
        源码态  <项目根>/plugins                      <- 在 data_dir 之外

    所以不能像其它文件那样 `os.path.join(data_dir, "plugins")`。
    早先的做法正是如此：`EXPORT_DIRS` 里的 `"plugins"` 指向 data_dir 下，
    源码态下那是个不存在的目录，于是**插件本体从来没有被备份过**，
    而且不报错、没有任何提示。

    这里统一走 runtime，两种形态都能定位到。
    """
    try:
        from core import runtime

        return runtime.plugins_dir()
    except Exception:
        # 兜底：按"数据目录下的 plugins"猜（打包态即如此）
        return os.path.join(data_dir, "plugins")


def _walk_plugin_dir(pdir):
    """列出一个插件目录里**该进备份**的文件（相对路径列表, 总字节）。"""
    files = []
    size = 0
    for dirpath, dirnames, filenames in os.walk(pdir):
        # 就地过滤，避免 os.walk 继续进入这些目录
        dirnames[:] = [d for d in dirnames if d not in _PLUGIN_SKIP_DIRS]
        for fn in filenames:
            if fn in _PLUGIN_SKIP_NAMES:
                continue
            if os.path.splitext(fn)[1].lower() in _PLUGIN_SKIP_EXT:
                continue
            full = os.path.join(dirpath, fn)
            if not os.path.isfile(full):
                continue
            files.append(os.path.relpath(full, pdir).replace("\\", "/"))
            try:
                size += os.path.getsize(full)
            except Exception:
                pass
    return sorted(files), size


def list_plugins(data_dir):
    """列出本机的插件（供界面逐插件勾选）。

    :return: `[{id, name, version, api_version, files, size}, ...]` 按 id 排序。

    读不出清单的插件**也列出来**（name 用 id 兜底）——
    "它坏了"恰恰是用户最想排查/排除的情况，藏起来反而帮不上忙。
    """
    root = _plugins_root(data_dir)
    out = []
    if not os.path.isdir(root):
        return out
    for name in sorted(os.listdir(root)):
        pdir = os.path.join(root, name)
        if not os.path.isdir(pdir) or name in _PLUGIN_SKIP_DIRS:
            continue
        files, size = _walk_plugin_dir(pdir)
        if not files:
            continue
        meta = {"id": name, "name": name, "version": "",
                "api_version": None, "files": files, "size": size}
        try:
            mf = os.path.join(pdir, "plugin.json")
            if os.path.isfile(mf):
                with open(mf, "r", encoding="utf-8") as f:
                    m = json.load(f)
                if isinstance(m, dict):
                    meta["name"] = str(m.get("name") or name)
                    meta["version"] = str(m.get("version") or "")
                    meta["api_version"] = m.get("api_version")
        except Exception:
            pass
        out.append(meta)
    return out


def normalize_plugins(plugins):
    """规范化插件 id 筛选：None 表示全部，[] 表示空，其余去重排序。

    与 `normalize_categories` 同样区分 None 和 []——前者是"没传参"，
    后者是"用户把插件全取消勾选了"。
    """
    if plugins is None:
        return None
    seen = set()
    out = []
    for p in plugins:
        s = str(p or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return tuple(sorted(out))


def _plugin_settings_root(data_dir):
    """插件**私有设置**所在目录。

    ## ⚠ 和插件本体不是一回事，之前被混成了同一个路径

    `core.runtime` 里有两个不同的目录：

        plugins_dir()         插件本体  <id>/{plugin.json, main.py, ...}
        plugin_settings_dir() 私有设置  <id>.json

    `EXPORT_DIRS` 里原来写的是 `("plugins", "plugins", "插件私有设置")` ——
    路径取的是 `data_dir/plugins`，但标注的是"插件私有设置"。两者对不上：

        打包态  data_dir/plugins 是**插件本体**目录 → 混进了代码
        源码态  data_dir/plugins 根本不存在       → 永远是 0 条

    结果就是用户明明给插件配过东西，「插件设置」这一项永远显示"无数据"。

    现在统一走 runtime.plugin_settings_dir()，两种形态都能定位，
    并且和插件本体（走 `_plugins_root`）彻底分开。
    """
    try:
        from core import runtime

        return runtime.plugin_settings_dir()
    except Exception:
        return os.path.join(data_dir, "plugin_settings")


def collect(data_dir, categories=None, plugins=None):
    """扫描数据目录（以及插件目录），返回实际存在的可导出项。

    :param categories: 只要这些分类（None = 全部）。见 `normalize_categories`。
    :param plugins:    只要这些插件 id（None = 全部），只影响 plugin_bodies。
    :return: `[(绝对路径, 包内相对路径, 分类, 说明), ...]`

    ## 为什么要先收集再打包

    用户的数据目录里不一定每个文件都存在（比如没设过候选条背景图）。
    先收集能拿到"这次到底导出了什么"，写进 manifest 让用户看得见，
    也方便导入时精确还原。

    ## 为什么按分类过滤放在这里

    导出预览（用户勾选时实时看"这几项有多少、多大"）和真正的打包
    走的必须是**同一段过滤逻辑**，否则会出现"预览说 3 项、导出出来 5 项"。
    所以过滤只在这一处做。
    """
    want = normalize_categories(categories)
    want_plugins = normalize_plugins(plugins)
    out = []
    seen = set()
    for rel, cat, desc in EXPORT_FILES:
        if cat not in want:
            continue
        path = os.path.join(data_dir, rel)
        if rel in seen or not os.path.isfile(path):
            continue
        seen.add(rel)
        out.append((path, rel, cat, desc))

    for sub, cat, desc in EXPORT_DIRS:
        if cat not in want:
            continue
        base = os.path.join(data_dir, sub)
        if not os.path.isdir(base):
            continue
        for dp, _dns, fs in os.walk(base):
            for f in fs:
                full = os.path.join(dp, f)
                rel = os.path.relpath(full, data_dir).replace("\\", "/")
                if rel in seen or not os.path.isfile(full):
                    continue
                seen.add(rel)
                out.append((full, rel, cat, desc))

    # ---- 插件私有设置（位置由 runtime 决定，可能在数据目录之外）----
    if "plugins" in want:
        sroot = _plugin_settings_root(data_dir)
        if os.path.isdir(sroot):
            for dp, _dns, fs in os.walk(sroot):
                for f in fs:
                    full = os.path.join(dp, f)
                    if not os.path.isfile(full):
                        continue
                    if os.path.splitext(f)[1].lower() in _PLUGIN_SKIP_EXT:
                        continue
                    inner = os.path.relpath(full, sroot).replace("\\", "/")
                    arc = "%s/%s" % (PLUGIN_SETTINGS_PREFIX, inner)
                    if arc in seen:
                        continue
                    seen.add(arc)
                    out.append((full, arc, "plugins", "插件私有设置"))

    # ---- 插件本体（在数据目录之外，走独立包内命名空间）----
    if "plugin_bodies" in want:
        root = _plugins_root(data_dir)
        for meta in list_plugins(data_dir):
            pid = meta["id"]
            if want_plugins is not None and pid not in want_plugins:
                continue
            pdir = os.path.join(root, pid)
            for rel_in_plugin in meta["files"]:
                full = os.path.join(pdir, rel_in_plugin.replace("/", os.sep))
                if not os.path.isfile(full):
                    continue
                arc = "%s/%s/%s" % (PLUGIN_BODY_PREFIX, pid, rel_in_plugin)
                if arc in seen:
                    continue
                seen.add(arc)
                out.append((full, arc, "plugin_bodies",
                            "插件 %s" % (meta["name"] or pid)))
    return out


def survey(data_dir, plugins=None):
    """**不做任何写入**地统计本机有哪些分类、各有多少文件多大。

    这是导出/导入对话框的"选项面板"数据来源——用户在勾选之前
    就该看到"外观：2 个文件（1.2 MB）"这种具体信息。

    :param plugins: 只统计这些插件 id（None = 全部），仅影响 plugin_bodies
    :return: dict（按 CATEGORY_ORDER 排好），每项形如
        {"count": 1, "size": 2048, "files": ["config.json"]}
    """
    buckets = {}
    for cat in CATEGORY_ORDER:
        buckets[cat] = {"count": 0, "size": 0, "files": []}
    for full, rel, cat, _desc in collect(data_dir, None, plugins):
        b = buckets.setdefault(cat, {"count": 0, "size": 0, "files": []})
        b["count"] += 1
        b["files"].append(rel)
        try:
            b["size"] += os.path.getsize(full)
        except Exception:
            pass

    # 插件本体额外带上逐插件明细，供界面展开成"每个插件一行"的勾选清单。
    #
    # ⚠ 明细里的 count/size 是**该类合计**，不是单个插件的——
    #   单插件的数据在 files 列表里，界面按 `plugin_bodies/<id>/` 前缀拆。
    if "plugin_bodies" in buckets:
        detail = []
        for meta in list_plugins(data_dir):
            pid = meta["id"]
            if plugins is not None and pid not in normalize_plugins(plugins):
                continue
            arc_prefix = "%s/%s/" % (PLUGIN_BODY_PREFIX, pid)
            mine = [f for f in buckets["plugin_bodies"]["files"]
                    if f.startswith(arc_prefix)]
            detail.append({
                "id": pid,
                "name": meta.get("name") or pid,
                "version": meta.get("version") or "",
                "api_version": meta.get("api_version"),
                "files": mine,
                "files_count": len(mine),
                "size": int(meta.get("size") or 0),
            })
        buckets["plugin_bodies"]["plugins"] = detail
    return buckets


def manifest_by_category(manifest):
    """把 manifest 的 files 按分类聚合成 `survey()` 同构的结构。

    导入对话框用它展示"这个包里有什么"——与导出侧的 `survey()`
    保持同样的形状，界面就能用同一套代码渲染两侧的清单。

    `plugin_bodies` 这一类会额外带 `plugins` 明细（逐个插件），
    让导入侧也能展开成"每个插件一行"的勾选清单。
    """
    buckets = {}
    for cat in CATEGORY_ORDER:
        buckets[cat] = {"count": 0, "size": 0, "files": []}
    for f in (manifest or {}).get("files", []):
        cat = f.get("category") or "other"
        b = buckets.setdefault(cat, {"count": 0, "size": 0, "files": []})
        b["count"] += 1
        b["size"] += int(f.get("size", 0) or 0)
        if f.get("path"):
            b["files"].append(f["path"])

    # 从包内路径反推"包含哪些插件"（包里没有插件目录树可查，只能看清单）
    if "plugin_bodies" in buckets:
        acc = {}
        for path in buckets["plugin_bodies"]["files"]:
            p = str(path or "")
            prefix = PLUGIN_BODY_PREFIX + "/"
            if not p.startswith(prefix):
                continue
            rest = p[len(prefix):]
            if "/" not in rest:
                continue
            pid = rest.split("/", 1)[0]
            item = acc.setdefault(pid, {"id": pid, "name": pid,
                                        "version": "", "api_version": None,
                                        "files": [], "files_count": 0,
                                        "size": 0})
            item["files"].append(p)
            item["files_count"] += 1
        # 体积从清单里补（按 path 索引，避免重复累加）
        size_of = {}
        for f in (manifest or {}).get("files", []):
            if f.get("path"):
                size_of[f["path"]] = int(f.get("size", 0) or 0)
        for pid, item in acc.items():
            item["size"] = sum(size_of.get(p, 0) for p in item["files"])
        buckets["plugin_bodies"]["plugins"] = sorted(
            acc.values(), key=lambda x: x["id"])
    return buckets


def export_all(data_dir, out_path, app_version="", categories=None,
               plugins=None):
    """把用户数据打成一个 zip。

    :param categories: 只导出这些分类（None = 全部）。
                       见 `normalize_categories` 对 None 和 [] 的区别说明。
    :param plugins:    只导出这些插件的本体（None = 全部），
                       仅对 `plugin_bodies` 分类生效。
    :param out_path: 目标 zip 路径
    :return: `(ok, message, manifest_dict)`

    ## 写包过程

    先写临时文件再改名，避免中途失败留下一个**半截包**——
    用户很可能拿着那个残包去新机器导入，然后困惑为什么少了东西。
    """
    data_dir = os.path.abspath(data_dir)
    if not os.path.isdir(data_dir):
        return (False, "数据目录不存在：%s" % data_dir, None)

    want = normalize_categories(categories)
    if not want:
        return (False, "没有勾选任何要导出的内容。", None)

    items = collect(data_dir, want, plugins)
    if not items:
        return (False, "勾选的分类里没有可导出的数据（本机还没产生这些数据）。",
                None)

    manifest = {
        "format": "kaomoji-backup",
        "format_version": FORMAT_VERSION,
        "app_version": app_version or "",
        "created_at": _now().strftime("%Y-%m-%d %H:%M:%S"),
        "categories": list(want),
        "available": list(survey(data_dir)),
        "files": [],
    }
    # 记录"插件本体这一项具体带了哪几个插件"，便于事后核对与导入预览
    if "plugin_bodies" in want:
        picked = sorted({rel.split("/")[1] for _f, rel, c, _d in items
                         if c == "plugin_bodies" and rel.count("/") >= 1})
        manifest["plugins"] = picked

    tmp = out_path + ".part"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            for full, rel, cat, desc in items:
                try:
                    zf.write(full, arcname=rel)
                except Exception as e:
                    return (False, "打包 %s 失败：%s" % (rel, e), None)
                manifest["files"].append({
                    "path": rel,
                    "category": cat,
                    "desc": desc,
                    "size": os.path.getsize(full),
                })
            zf.writestr(MANIFEST,
                        json.dumps(manifest, ensure_ascii=False, indent=2))
        os.replace(tmp, out_path)
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return (False, "导出失败：%s" % e, None)

    return (True, "已导出 %d 个文件" % len(items), manifest)


def inspect(package_path):
    """只读检查一个备份包，不写任何东西。

    :return: `(ok, message, manifest_dict)`

    导入前先用它把包看清楚（多少文件、都是什么、什么时候导的），
    让用户确认后再落到磁盘上。
    """
    if not os.path.isfile(package_path):
        return (False, "文件不存在：%s" % package_path, None)
    try:
        with zipfile.ZipFile(package_path, "r") as zf:
            names = zf.namelist()
            if MANIFEST not in names:
                return (False, "这不是有效的备份包（缺少 %s）。" % MANIFEST,
                        None)
            try:
                m = json.loads(zf.read(MANIFEST).decode("utf-8"))
            except Exception as e:
                return (False, "备份包清单损坏：%s" % e, None)
            if not isinstance(m, dict) or m.get("format") != "kaomoji-backup":
                return (False, "备份包格式不正确。", None)
            ver = int(m.get("format_version", 0) or 0)
            if ver > FORMAT_VERSION:
                return (False,
                        "这个备份包来自更新的版本（格式 v%d，本程序支持到 v%d），"
                        "请先升级程序再导入。" % (ver, FORMAT_VERSION), None)
            return (True, "可以导入", m)
    except zipfile.BadZipFile:
        return (False, "文件不是有效的 zip 备份包。", None)
    except Exception as e:
        return (False, "读取备份包失败：%s" % e, None)


def _safe_relpath(rel):
    """校验包内路径，挡住 zip slip（`../` 逃逸）。

    备份包可能来自别人的机器，直接 `os.path.join` 一个含 `..` 的路径
    能把文件写到数据目录外面去——这是 zip 解压的经典漏洞。
    """
    if not rel or os.path.isabs(rel):
        return None
    norm = os.path.normpath(rel).replace("\\", "/")
    if norm.startswith("../") or norm == ".." or "/../" in norm:
        return None
    return norm


def import_all(package_path, data_dir, make_backup=True, categories=None,
               plugins=None):
    """把备份包还原到数据目录（插件本体还原到插件目录）。

    :param make_backup: 导入前是否先备份现有数据（默认 True）
    :param categories:  只导入这些分类（None = 包里有什么就导什么）。
                        见 `normalize_categories`。
    :param plugins:     只导入这些**插件本体**（None = 包里有哪些就导哪些）。
                        只对 `plugin_bodies` 分类生效。
    :return: `(ok, message, detail_dict)`

    ## 为什么必须先备份

    导入是**覆盖**操作。用户可能只是想试试某个旧备份，结果覆盖掉了
    当前所有使用记录和训练数据。自动备份能把这条路堵死。

    ## 部分导入时备份也只备份那几类

    用户明明只勾了「自定义颜文字」，却把整个数据目录（含 AI 训练权重）
    备份一遍，会白白占几十 MB。这里按同一次筛选来备份，容易对得上。
    但**范围仍是"本机现有数据"**——导入前的那一刻，被覆盖的只有那几类。
    """
    ok, msg, manifest = inspect(package_path)
    if not ok:
        return (False, msg, {})

    want = normalize_categories(categories)
    data_dir = os.path.abspath(data_dir)
    os.makedirs(data_dir, exist_ok=True)

    # ---- 1. 导入前备份 ----
    backup_dir = ""
    if make_backup:
        try:
            backup_dir = os.path.join(
                data_dir, "backup-before-import-%s" % _stamp())
            os.makedirs(backup_dir, exist_ok=True)
            n_saved = 0
            # 按分类白名单挑要备份的现有文件（与本次导入范围一致）。
            #
            # ⚠ 这里也走 collect()，所以插件本体会被一起备份——它虽然在
            #   数据目录之外，但 collect 已经用 PLUGIN_BODY_PREFIX 把
            #   包内路径统一了，落盘到 backup_dir 时同样保持这个结构。
            for full, rel, cat, _desc in collect(data_dir, want):
                dst = os.path.join(backup_dir, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(dst) or backup_dir,
                            exist_ok=True)
                shutil.copy2(full, dst)
                n_saved += 1
            if not n_saved:
                # 没有可备份的东西（本机是新装的），删掉空目录别留垃圾
                try:
                    os.rmdir(backup_dir)
                except Exception:
                    pass
                backup_dir = ""
        except Exception:
            # 备份失败不阻断导入，但要在结果里说清楚
            backup_dir = ""

    # ---- 2. 解包 ----
    written = []
    skipped = []
    skipped_category = []
    try:
        with zipfile.ZipFile(package_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if name == MANIFEST:
                    continue
                rel = _safe_relpath(name)
                if rel is None:
                    skipped.append(name)
                    continue
                # 只写白名单内的路径：包里多出来的东西不落盘
                if not _is_allowed(rel):
                    skipped.append(name)
                    continue
                # 用户只勾了部分分类 → 其它分类的文件一律不落盘。
                # 这与"包里多出来的东西"是两回事，分开统计，
                # 好让界面能说清"其中 N 个因为没勾选而跳过"。
                if _category_of(rel) not in want:
                    skipped_category.append(rel)
                    continue
                # 插件本体按 id 再筛一次（用户可能只要其中几个）
                if rel.startswith(PLUGIN_BODY_PREFIX + "/"):
                    want_plugins = normalize_plugins(plugins)
                    if want_plugins is not None:
                        pid = rel[len(PLUGIN_BODY_PREFIX) + 1:].split("/")[0]
                        if pid not in want_plugins:
                            skipped_category.append(rel)
                            continue
                target = _target_path(rel, data_dir)
                if target is None:
                    skipped.append(rel)
                    continue
                dst, shown = target
                os.makedirs(os.path.dirname(dst) or data_dir, exist_ok=True)
                with zf.open(info, "r") as src:
                    with open(dst, "wb") as out:
                        shutil.copyfileobj(src, out)
                written.append(shown)
    except Exception as e:
        return (False, "导入过程中出错：%s" % e,
                {"written": written, "skipped": skipped,
                 "skipped_category": skipped_category,
                 "backup_dir": backup_dir})

    detail = {"written": written, "skipped": skipped,
              "skipped_category": skipped_category,
              "categories": list(want), "backup_dir": backup_dir}
    if not written:
        if skipped_category:
            return (False, "选中的分类在备份包里没有对应文件。", detail)
        return (False, "备份包里没有可导入的文件。", detail)
    msg = "已还原 %d 个文件" % len(written)
    n_plugins = len([w for w in written
                     if w.startswith(PLUGIN_BODY_PREFIX + "/")])
    if n_plugins:
        # 让用户明确知道"装了几个插件的代码"，而不是笼统的"N 个文件"
        pids = sorted({w.split("/")[1] for w in written
                       if w.startswith(PLUGIN_BODY_PREFIX + "/")
                       and w.count("/") >= 2})
        msg += "（含 %d 个插件：%s）" % (len(pids), "、".join(pids))
        detail["plugins"] = pids
    return (True, msg, detail)


def _target_path(rel, data_dir):
    """包内路径 → (落盘绝对路径, 展示用路径)；不合法返回 None。

    ## 两套落点

    绝大多数文件落在 `data_dir` 下（包内路径就是相对数据目录的路径）。

    例外是**插件本体**：它们在包内用 `plugin_bodies/<id>/...` 这个
    独立命名空间（见 `PLUGIN_BODY_PREFIX`），落盘时要映射回
    `runtime.plugins_dir()`——那可能是数据目录之外的位置（源码态）。

    展示用路径也相应换成 `plugin_bodies/<id>/...` 的形式，
    让结果列表里能一眼看出"这些是装进去的插件代码"。
    """
    rel = str(rel or "").replace("\\", "/")

    # ---- 插件私有设置：落回 plugin_settings_dir() ----
    sp = PLUGIN_SETTINGS_PREFIX + "/"
    if rel.startswith(sp):
        inner = rel[len(sp):]
        parts = inner.split("/")
        if not inner or any(p in ("", ".", "..") for p in parts):
            return None
        if os.path.splitext(parts[-1])[1].lower() in _PLUGIN_SKIP_EXT:
            return None
        sroot = _plugin_settings_root(data_dir)
        dst = os.path.join(sroot, *parts)
        try:
            if os.path.commonpath([os.path.abspath(sroot),
                                   os.path.abspath(dst)]) != \
                    os.path.abspath(sroot):
                return None
        except Exception:
            return None
        return dst, rel

    prefix = PLUGIN_BODY_PREFIX + "/"
    if not rel.startswith(prefix):
        return os.path.join(data_dir, rel.replace("/", os.sep)), rel

    rest = rel[len(prefix):]
    parts = rest.split("/")
    # 至少要 `plugin_bodies/<id>/<file>`，且每段都不能是 .. 或空
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    pid = parts[0]
    if pid in (".", "..") or pid in _PLUGIN_SKIP_DIRS:
        return None
    if any(p in ("", ".", "..") for p in parts):
        return None
    if os.path.splitext(parts[-1])[1].lower() in _PLUGIN_SKIP_EXT:
        return None

    root = _plugins_root(data_dir)
    dst = os.path.join(root, pid, *parts[1:])
    # 双保险：确保没有逃出插件根目录
    try:
        if os.path.commonpath([os.path.abspath(root),
                               os.path.abspath(dst)]) != \
                os.path.abspath(root):
            return None
    except Exception:
        return None
    return dst, rel


def _category_of(rel):
    """规范化后的相对路径属于哪个分类；不属于任何分类返回 None。"""
    rel = str(rel or "").replace("\\", "/")
    if rel.startswith(PLUGIN_BODY_PREFIX + "/"):
        return "plugin_bodies"
    if rel.startswith(PLUGIN_SETTINGS_PREFIX + "/"):
        return "plugins"
    for name, cat, _desc in EXPORT_FILES:
        if rel == name:
            return cat
    for sub, cat, _desc in EXPORT_DIRS:
        if rel == sub or rel.startswith(sub + "/"):
            return cat
    return None


def _is_allowed(rel):
    """rel（已规范化）是否在白名单内。"""
    rel = rel.replace("\\", "/")
    if rel.startswith(PLUGIN_BODY_PREFIX + "/"):
        # 插件本体：只要路径结构合法就允许（具体校验在 _target_path 里，
        # 那里还会检查扩展名与目录逃逸）
        return rel.count("/") >= 2
    if rel.startswith(PLUGIN_SETTINGS_PREFIX + "/"):
        inner = rel[len(PLUGIN_SETTINGS_PREFIX) + 1:]
        return bool(inner) and not inner.endswith("/")
    for name, _cat, _desc in EXPORT_FILES:
        if rel == name:
            return True
    for sub, _cat, _desc in EXPORT_DIRS:
        if rel.startswith(sub + "/"):
            return True
    return False


def summarize(manifest):
    """把 manifest 变成「分类 → 文件数/大小」的可读摘要。

    :return: `[(分类中文名, 文件数, 总字节), ...]`

    分类名统一取 `CATEGORY_LABELS`——界面、摘要、对话框都用同一张表，
    避免"这里写 AI 训练数据、那里写学习数据"。
    """
    buckets = {}
    for f in (manifest or {}).get("files", []):
        cat = f.get("category") or "other"
        n, size = buckets.get(cat, (0, 0))
        buckets[cat] = (n + 1, size + int(f.get("size", 0) or 0))
    out = []
    for cat in CATEGORY_ORDER:
        if cat in buckets:
            n, size = buckets[cat]
            out.append((category_label(cat), n, size))
    for cat, (n, size) in buckets.items():
        if cat not in CATEGORY_ORDER:
            out.append((category_label(cat), n, size))
    return out


def human_size(n):
    """字节数 → 人类可读。"""
    try:
        n = float(n)
    except Exception:
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.0f %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024.0
    return "%.1f GB" % n


def read_text_member(package_path, member):
    """读取包内某个文本文件（调试/检查用）。"""
    try:
        with zipfile.ZipFile(package_path, "r") as zf:
            return zf.read(member).decode("utf-8", "replace")
    except Exception:
        return ""
