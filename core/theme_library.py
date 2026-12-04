"""主题库：管理用户自己拥有/导入的所有主题包。

## 从"一套"到"多套"

原来用户只能有**一套**自定义主题（`user_theme.json` 里就一个
`{name, light, dark}`）。想做"主题市场"就不够了——用户需要：

    * 保存多套自己调的主题
    * 导入别人分享的主题包
    * 在一页里看到所有主题、预览、切换、删除、再导出

所以磁盘格式扩展成**主题库**：

    {
      "version": 2,
      "themes": [
        {"id": "t-1754...-a1b2", "name": "深海", "author": "...",
         "description": "...", "light": {...8 色...}, "dark": {...}},
        ...
      ]
    }

## 向后兼容（关键）

老用户的 `user_theme.json` 是单套格式 `{name, light, dark}`。
`load_library()` 会自动识别并**迁移到内存里的库**（第一次写入时
才真正转成新格式），所以升级后用户那套自定义主题不会丢。

识别规则：有 `themes` 键 → 新格式；有 `light`/`dark` 键 → 老格式。

## 主题包（分享用）与主题库（本地存储）是两个概念

    theme package  = 单个主题的 JSON，可分享给别人
    library        = 本机所有主题的集合

导入 = 把 share 包解析校验后加进库；
导出 = 从库里取一条，写成 share 包。
"""
import copy
import json
import os
import time
import uuid

#: 库里最多存多少套（防止无限堆积）
MAX_THEMES = 200

#: 主题包格式版本
PACKAGE_VERSION = 1

#: 一个主题包里**必须有**的字段。
#:
#: ⚠ `accent`（强调色）**故意不在这里**。
#:
#: 强调色在本程序里是**独立设置**的（外观页有「强调色：预设 / 跟随系统 /
#: 自定义」），主题编辑器根本不让它编辑——`ThemeEditorDialog.result_data()`
#: 产出的就只有 7 个键。
#:
#: 之前把 accent 也算成"必需"，后果是：用户在主题市场点「新建」、
#: 什么都不改直接确定 → 提示"缺少必需的颜色项"，而且对话框已经关了，
#: 想改都没地方改。
REQUIRED_KEYS = (
    "bg", "card", "card_border", "text", "text_secondary",
    "window_tint", "content_surface",
)

#: 可选字段：有就用，没有就从预设派生
OPTIONAL_KEYS = ("accent",)

#: 允许出现在主题包里的可选元信息
META_KEYS = ("name", "author", "description", "homepage", "version")

__all__ = [
    "MAX_THEMES", "PACKAGE_VERSION", "REQUIRED_KEYS",
    "library_path", "load_library", "save_library",
    "add_theme", "remove_theme", "rename_theme", "get_theme",
    "export_package", "parse_package", "import_package",
    "read_package_file", "write_package_file",
    "make_theme_id", "normalize_package",
]


# ---------------------------------------------------------------------------
# 路径与读写
# ---------------------------------------------------------------------------

def library_path():
    """主题库文件路径（与旧的 user_theme.json 同一个文件）。"""
    try:
        from core.theme_presets import user_theme_path

        return user_theme_path()
    except Exception:
        return os.path.join(os.path.expanduser("~"), "kaomoji_user_themes.json")


def make_theme_id():
    """生成一个稳定的主题 id（时间戳 + 随机后缀，可排序且不重复）。"""
    return "t-%d-%s" % (int(time.time()), uuid.uuid4().hex[:6])


def _clean_color_map(src):
    """取出一份合法的颜色映射。

    * 必需键必须齐全，缺任何一个就判为不合法（返回空字典）
    * 可选键（强调色）有就带上，没有也没关系
    """
    if not isinstance(src, dict):
        return {}
    out = {}
    for k in REQUIRED_KEYS:
        v = src.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    if len(out) != len(REQUIRED_KEYS):
        return {}            # 必需色不全
    for k in OPTIONAL_KEYS:
        v = src.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()
    return out


def normalize_package(data, *, keep_id=True):
    """把一个主题包（或库里的条目）规整成标准结构。

    :return: 规整后的 dict；不合法时返回 None

    ## 校验规则

    * `light` / `dark` 至少有一个，且**每份都要有全部必需色**
      （缺色会导致派生色算不出来，界面上出现黑块/透明）
    * 元信息只保留 `META_KEYS` 里的已知字段（防止手写文件塞奇怪键）
    * `id` 缺失时自动生成
    """
    if not isinstance(data, dict):
        return None

    out = {}
    if keep_id and isinstance(data.get("id"), str) and data["id"].strip():
        out["id"] = data["id"].strip()
    else:
        out["id"] = make_theme_id()

    # 元信息
    for k in META_KEYS:
        v = data.get(k)
        if isinstance(v, (str, int, float)) and str(v).strip():
            out[k] = str(v).strip()
    out.setdefault("name", "未命名主题")
    # name 别太长，界面上放不下
    out["name"] = out["name"][:40]
    if "description" in out:
        out["description"] = out["description"][:400]
    if "author" in out:
        out["author"] = out["author"][:40]

    # 色板
    got = False
    for mode in ("light", "dark"):
        cm = _clean_color_map(data.get(mode))
        if cm:
            out[mode] = cm
            got = True
    if not got:
        return None

    # 只有一份时，另一份复用（避免界面上"只有浅色"没法切）
    for mode, other in (("light", "dark"), ("dark", "light")):
        if mode not in out and other in out:
            out[mode] = copy.deepcopy(out[other])

    return out


# ---------------------------------------------------------------------------
# 库
# ---------------------------------------------------------------------------

def load_library():
    """读主题库，返回 `{"version": 2, "themes": [...]}`。

    **兼容老格式**：`user_theme.json` 若是单套 `{name, light, dark}`，
    会包成只含一条的库（内存迁移；下次写入时自然变成新格式）。

    损坏/不存在 → 返回空库。绝不抛异常。
    """
    empty = {"version": 2, "themes": []}
    p = library_path()
    if not os.path.isfile(p):
        return empty
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return empty
    if not isinstance(data, dict):
        return empty

    # ---- 新格式 ----
    themes = data.get("themes")
    if isinstance(themes, list):
        out = []
        for item in themes:
            norm = normalize_package(item)
            if norm is not None:
                out.append(norm)
        return {"version": 2, "themes": out[:MAX_THEMES]}

    # ---- 老格式：单套 {name, light, dark} ----
    if "light" in data or "dark" in data:
        norm = normalize_package(data)
        if norm is not None:
            return {"version": 2, "themes": [norm]}

    return empty


def save_library(lib):
    """写主题库；返回 `(成功, 消息)`。"""
    try:
        p = library_path()
        os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
        themes = []
        for t in (lib or {}).get("themes", []):
            norm = normalize_package(t)
            if norm is not None:
                themes.append(norm)
        payload = {"version": 2, "themes": themes[:MAX_THEMES]}
        # 先写临时文件再改名：避免中途失败留下半个文件把库弄坏
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        return True, "已保存"
    except Exception as e:
        return False, "保存失败：%r" % (e,)


def get_theme(lib, theme_id):
    """按 id 取一条主题；没有返回 None。"""
    for t in (lib or {}).get("themes", []):
        if t.get("id") == theme_id:
            return t
    return None


def add_theme(lib, package, *, allow_duplicate_name=True):
    """把主题包加入库。

    :return: `(成功, 消息, 新主题 dict 或 None)`

    ## 重名处理

    默认允许同名（用户可能真的有"深海 1 / 深海 2"），但 id 不同。
    如果 id 已存在，则**更新那一条**（用于"编辑已有主题"的场景）。
    """
    norm = normalize_package(package, keep_id=True)
    if norm is None:
        return False, "主题包不合法（缺少必需的颜色项）", None

    themes = (lib or {}).setdefault("themes", [])
    existing = get_theme(lib, norm["id"])
    if existing is not None:
        existing.clear()
        existing.update(norm)
        return True, "已更新「%s」" % norm.get("name", ""), norm

    if len(themes) >= MAX_THEMES:
        return False, "主题数量已达上限（%d 套）" % MAX_THEMES, None

    themes.append(norm)
    return True, "已添加「%s」" % norm.get("name", ""), norm


def remove_theme(lib, theme_id):
    """从库里删掉一条；返回是否真的删了。"""
    themes = (lib or {}).get("themes", [])
    for i, t in enumerate(themes):
        if t.get("id") == theme_id:
            themes.pop(i)
            return True
    return False


def rename_theme(lib, theme_id, new_name):
    """改名；返回是否成功。"""
    t = get_theme(lib, theme_id)
    if t is None:
        return False
    name = str(new_name or "").strip()[:40]
    if not name:
        return False
    t["name"] = name
    return True


# ---------------------------------------------------------------------------
# 分享用的主题包
# ---------------------------------------------------------------------------

def export_package(theme_id, lib=None, *, include_meta=True):
    """把库里的一条导出成**可分享的主题包**。

    :return: `(成功, 消息或数据)`

    ## 包格式（版本 1）

        {
          "format": "kaomoji-theme",
          "format_version": 1,
          "name": "深海",
          "author": "...",
          "description": "...",
          "light": { 8 个必需色 },
          "dark":  { 8 个必需色 }
        }

    故意**不带 id**：id 是本机标识，带出去没意义，导入时会重新生成。
    """
    lib = lib if lib is not None else load_library()
    t = get_theme(lib, theme_id)
    if t is None:
        return False, "找不到这个主题"

    pkg = {"format": "kaomoji-theme", "format_version": PACKAGE_VERSION}
    if include_meta:
        for k in META_KEYS:
            if t.get(k):
                pkg[k] = t[k]
    for mode in ("light", "dark"):
        if isinstance(t.get(mode), dict):
            pkg[mode] = {k: t[mode][k] for k in REQUIRED_KEYS
                         if k in t[mode]}
    return True, pkg


def parse_package(data):
    """校验并规整一个**外部导入**的主题包。

    :return: `(成功, 消息或规整后的主题 dict)`

    与 `normalize_package` 的区别：这里会检查 `format` 标记，
    并给出更具体的错误信息（"这不是主题包文件" vs "颜色不全"）。
    """
    if not isinstance(data, dict):
        return False, "文件内容不是主题包（应当是一个 JSON 对象）"

    fmt = data.get("format")
    # 允许没有 format 的文件——只要结构对（用户可能手写或从别处复制）
    if fmt is not None and fmt != "kaomoji-theme":
        return False, "这不是主题包文件（format=%r）" % (fmt,)

    ver = data.get("format_version")
    if isinstance(ver, (int, float)) and int(ver) > PACKAGE_VERSION:
        return False, ("这个主题包来自更新的版本（格式 v%d，本程序支持到 v%d），"
                       "请先升级程序。" % (int(ver), PACKAGE_VERSION))

    norm = normalize_package(data, keep_id=False)
    if norm is None:
        return False, "主题包缺少必需的颜色项（至少要有一份完整的浅色或深色）"
    return True, norm


def import_package(data, lib=None):
    """把外部主题包加入库并返回结果。

    :return: `(成功, 消息, 新主题 dict 或 None)`
    """
    ok, res = parse_package(data)
    if not ok:
        return False, res, None
    lib = lib if lib is not None else load_library()
    return add_theme(lib, res)


def read_package_file(path):
    """从磁盘读一个主题包文件；返回 `(成功, 消息或数据)`。"""
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception as e:
        return False, "读取失败：%r" % (e,)
    return True, data


def write_package_file(path, package):
    """把主题包写到磁盘；返回 `(成功, 消息)`。"""
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(package, f, ensure_ascii=False, indent=2)
        return True, "已导出"
    except Exception as e:
        return False, "写入失败：%r" % (e,)
