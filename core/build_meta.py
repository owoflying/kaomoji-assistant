"""构建期烘焙的元信息：版本、说明、**数据 schema 版本**。

## 为什么需要单独一层

`core/version.py` 负责"我是哪个版本"（给人看的）。这里负责"我这份程序
期望什么样的数据"（给更新流程看的）。

两者分开是因为用途完全不同：

    version.get_build_version()   → "v1.2"          关于页、更新检查
    build_meta.get_schema()       → 2               跨版本迁移判定

而且它们**来源不同**：版本标签由发布者手填，schema 版本由代码结构决定
（`core/schema_version.CURRENT_SCHEMA`）。打包时把后者一并烘焙进
`_build_version.py`，新程序就能知道自己面对的是哪个数据格式时代。

## 为什么更新时要把它写进交接文件

用户在 v1.0（schema 1）上，下载了 v2.0（schema 2）的包。
**决定"要不要迁移"的是新程序的 schema，不是老的**——但新程序还没起来。

所以老程序在写交接文件时，就把"包里那个程序期望的 schema"记下来
（怎么知道？发布包里可以带一个 `_internal/data_schema.txt`，
或者退一步用当前程序自己的 schema——见 `get_schema` 的回退链）。

这样新程序一起来就能直接读交接文件，不必自己去探测。
"""
import os


def _frozen():
    import sys

    return bool(getattr(sys, "frozen", False))


def _read_baked():
    """读构建期烘焙的值；源码态下可能不存在。"""
    try:
        from core import _build_version as bv

        return bv
    except Exception:
        return None


def get_schema():
    """这份程序期望的数据 schema 版本。

    :return: int；无法确定时返回 None。

    ## 回退顺序

        1. `_build_version.BUILD_SCHEMA`（打包时由 build.py 写入）
        2. 发布包里的 `data/data_schema.txt`（没有烘焙时的兜底）
        3. **None**——调用方必须自己处理，不要瞎猜

    ⚠ 第 3 条很重要。返回一个"看起来合理"的数字（比如当前代码的
    `CURRENT_SCHEMA`）会让调用方误以为拿到了权威值，
    而实际上它可能和**包里那个 exe** 的期望完全不同
    （比如拿老程序去判断新包的 schema）。
    """
    bv = _read_baked()
    if bv is not None:
        try:
            v = getattr(bv, "BUILD_SCHEMA", None)
            if v is not None:
                return int(v)
        except (TypeError, ValueError):
            pass

    # 兜底：包里带的 schema 文件
    try:
        from core import runtime

        p = runtime.resource_path("data", "data_schema.txt")
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return int(f.read().strip())
    except Exception:
        pass
    return None


def get_schema_or_current():
    """同 `get_schema`，但拿不到时退回**本程序**的 CURRENT_SCHEMA。

    ⚠ 只在"我知道本程序就是权威"的场景用（比如本程序自己写交接文件）。
    判断**别的包**的 schema 时不能用它——那是在用旧知识猜新东西。
    """
    v = get_schema()
    if v is not None:
        return v
    try:
        from core import schema_version

        return schema_version.CURRENT_SCHEMA
    except Exception:
        return None
