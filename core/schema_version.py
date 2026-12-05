"""数据 schema 版本与跨版本迁移链。

## 为什么要独立于程序版本

程序版本（`v1.2`）和数据格式版本（schema）**不是一回事**：

    v1.0 → v1.1   可能只是改了个按钮文案，数据格式完全没变
    v1.1 → v2.0   可能把 user_state.json 从一个 dict 拆成两个文件

如果把"迁移"绑在程序版本上，每个小版本都得写一条迁移，
绝大部分是空操作；而一旦跳版本（用户从 v1.2 直接升到 v2.5），
又不知道该执行哪几条。

所以这里引入**独立的单调递增整数** `SCHEMA_VERSION`：

    schema 1  最初的数据格式
    schema 2  主题包引入（theme_profile / surface_overrides）
    schema 3  备份格式 v3（插件本体入包）—— 但目前只影响备份包，不迁移磁盘数据
    ...

用户的数据目录里记录一个 `data_schema.txt`，存着**最后一次成功迁移到的版本**。
启动时比对：本机记录的 n < 程序支持的 m，就依次跑 n+1、n+2 … m 的迁移。

## 迁移链

每一步迁移是 `MIGRATION_STEPS` 里的一条：

    (from_version, to_version, func, description)

`func(data_dir)` 负责把数据从 from 改造成 to，**必须幂等**（跑两次结果一样），
因为中途崩溃后重跑是正常情况。

## 为什么不在程序里留一堆 if

历史兼容代码堆在主线里，每加一个新格式就多一个分支，永远不会删。
这里要求：

    * 主线代码只认识**当前**格式
    * 旧格式的处理全部下沉到 `migrators/` 下的独立脚本
    * 主线只在"发现数据是旧格式"时，才去调用外部迁移器

详见 `core/migration.py` 的编排逻辑与 `migrators/README.md`。

## 与备份格式的关系

备份包的 `format_version`（`core/backup.py` 里）是**另一个独立维度**：
它记录的是 zip 内部布局的版本，跟磁盘数据的 schema 无关。
两者不要混用——一个包可以在 schema 5 的机器上导出，
但包自身仍是 format v3。
"""

#: 当前程序支持的数据 schema 版本。
#:
#: ⚠ 改动数据结构（增删字段、改文件布局、改语义）时必须 +1，
#: 并在 `MIGRATION_STEPS` 里补一条对应的迁移。
#:
#: 历史演进：
#:   1  最初：config.json + user_state.json 平铺
#:   2  主题包：theme_profile / surface_overrides 嵌套结构；
#:      外观从"每个窗口一组键"改为"主配置 + 表面覆盖"
CURRENT_SCHEMA = 2

#: 记录在数据目录里的文件名（内容是纯数字）
SCHEMA_FILE = "data_schema.txt"

#: 迁移步骤表：(from, to, 模块名, 描述)
#:
#: `模块名` 指向 `migrators/` 下单文件脚本（不带 .py）。
#: 主线**不 import 它们**，只在需要时以子进程方式调用——
#: 这样迁移器的依赖、异常、甚至语法错误都不会污染主程序启动。
MIGRATION_STEPS = (
    (1, 2, "migrate_001_theme_profile",
     "把平铺的外观键（panel_alpha / material_* / picker_* / theme）"
     "收进 theme_profile + surface_overrides"),
)

#: 支持的最低 schema（低于它的数据不再兼容，直接提示用户）
MIN_SUPPORTED_SCHEMA = 1


def steps_between(from_version, to_version=None):
    """列出从 from 升到 to 需要执行的迁移步骤（有序）。

    :return: `[(from, to, module, desc), ...]`

    ## 为什么要按区间筛，而不是"当前版本跑一条"

    用户可能**跳好几个版本**更新（v1.0 直接到 v2.5）。此时要依次跑
    1→2、2→3… 每一条。只跑"最新的那一条"会让中间格式从未被转换，
    最终得到一份谁都读不懂的数据。

    这也是"跨多版本更新"能成立的前提：只要每一步都写清楚了，
    跳多少版都只是多跑几条。
    """
    target = CURRENT_SCHEMA if to_version is None else int(to_version)
    start = int(from_version)
    if start >= target:
        return []
    out = []
    for frm, to, module, desc in MIGRATION_STEPS:
        if frm >= start and to <= target:
            out.append((frm, to, module, desc))
    out.sort(key=lambda x: x[0])
    return out


def missing_steps(from_version, to_version=None):
    """校验 from → to 之间是否有**未被覆盖**的版本跳跃。

    :return: 缺失的区间列表 `[(2, 4), ...]`；完整则为空列表。

    ## 为什么需要这个

    `MIGRATION_STEPS` 少写一条，`steps_between()` 不会报错——它只是
    少返回一条。用户升级后数据就停在中间格式，而且**没有任何提示**。

    这个函数把"链断了"变成显式的、可测的事实。
    """
    target = CURRENT_SCHEMA if to_version is None else int(to_version)
    start = int(from_version)
    if start >= target:
        return []
    covered = set()
    for frm, to, _module, _desc in MIGRATION_STEPS:
        for v in range(frm, to):
            covered.add(v)
    gaps = []
    run_start = None
    for v in range(start, target):
        if v not in covered:
            if run_start is None:
                run_start = v
        else:
            if run_start is not None:
                gaps.append((run_start, v))
                run_start = None
    if run_start is not None:
        gaps.append((run_start, target))
    return gaps


def is_known_schema(version):
    """这个 schema 版本是否被当前程序理解（可直接读，或能迁移过来）。"""
    try:
        v = int(version)
    except (TypeError, ValueError):
        return False
    return MIN_SUPPORTED_SCHEMA <= v <= CURRENT_SCHEMA


def pretty(version):
    """给用户看的 schema 描述。"""
    try:
        v = int(version)
    except (TypeError, ValueError):
        return "未知格式"
    if v == CURRENT_SCHEMA:
        return "v%d（当前格式）" % v
    if v < MIN_SUPPORTED_SCHEMA:
        return "v%d（过旧，不再支持）" % v
    if v > CURRENT_SCHEMA:
        return "v%d（来自更新版本的程序）" % v
    return "v%d（旧格式，需要升级）" % v
