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

#: 需要整目录递归导出的子目录（相对数据目录）
EXPORT_DIRS = (
    ("plugins", "plugins", "插件私有设置"),
)

#: 包里清单文件的名字
MANIFEST = "manifest.json"

#: 包的格式版本（将来结构变了靠它判断兼容性）
#:
#: v1：全量导出，manifest 只有 files 列表
#: v2：支持**按分类导出**，manifest 增加 `categories`（本次包含的分类 id）
#:     和 `available`（本机实际有哪些分类可选）。v2 包依然能被只认 v1 的
#:     读法消化（files 结构没变），所以是向后兼容的加法。
FORMAT_VERSION = 2

#: 分类的中文名（界面与摘要共用，**唯一来源**）
CATEGORY_LABELS = {
    "settings": "设置",
    "appearance": "外观",
    "learning": "AI 训练数据",
    "usage": "使用记录",
    "content": "自定义内容",
    "plugins": "插件设置",
}

#: 分类的展示顺序
CATEGORY_ORDER = ("settings", "appearance", "learning", "usage",
                  "content", "plugins")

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


def collect(data_dir, categories=None):
    """扫描数据目录，返回实际存在的可导出项。

    :param categories: 只要这些分类（None = 全部）。见 `normalize_categories`。
    :return: `[(绝对路径, 相对路径, 分类, 说明), ...]`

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
    return out


def survey(data_dir):
    """**不做任何写入**地统计本机有哪些分类、各有多少文件多大。

    这是导出/导入对话框的"选项面板"数据来源——用户在勾选之前
    就该看到"外观：2 个文件（1.2 MB）"这种具体信息。

    :return: dict（按 CATEGORY_ORDER 排好）:
        {
          "settings": {"count": 1, "size": 2048, "files": ["config.json"]},
          ... 本机不存在的分类 count=0
        }
    """
    buckets = {}
    for cat in CATEGORY_ORDER:
        buckets[cat] = {"count": 0, "size": 0, "files": []}
    for full, rel, cat, _desc in collect(data_dir, None):
        b = buckets.setdefault(cat, {"count": 0, "size": 0, "files": []})
        b["count"] += 1
        b["files"].append(rel)
        try:
            b["size"] += os.path.getsize(full)
        except Exception:
            pass
    return buckets


def manifest_by_category(manifest):
    """把 manifest 的 files 按分类聚合成 `survey()` 同构的结构。

    导入对话框用它展示"这个包里有什么"——与导出侧的 `survey()`
    保持同样的形状，界面就能用同一套代码渲染两侧的清单。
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
    return buckets


def export_all(data_dir, out_path, app_version="", categories=None):
    """把用户数据打成一个 zip。

    :param categories: 只导出这些分类（None = 全部）。
                       见 `normalize_categories` 对 None 和 [] 的区别说明。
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

    items = collect(data_dir, want)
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


def import_all(package_path, data_dir, make_backup=True, categories=None):
    """把备份包还原到数据目录。

    :param make_backup: 导入前是否先备份现有数据（默认 True）
    :param categories:  只导入这些分类（None = 包里有什么就导什么）。
                        见 `normalize_categories`。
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
            # 按分类白名单挑要备份的现有文件（与本次导入范围一致）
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
                dst = os.path.join(data_dir, rel.replace("/", os.sep))
                os.makedirs(os.path.dirname(dst) or data_dir, exist_ok=True)
                with zf.open(info, "r") as src:
                    with open(dst, "wb") as out:
                        shutil.copyfileobj(src, out)
                written.append(rel)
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
    return (True, "已还原 %d 个文件" % len(written), detail)


def _category_of(rel):
    """规范化后的相对路径属于哪个分类；不属于任何分类返回 None。"""
    rel = str(rel or "").replace("\\", "/")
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
