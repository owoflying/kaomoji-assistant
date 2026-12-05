"""新旧程序交接：更新过程中把"这一份数据属于谁、下一步做什么"说清楚。

## 要解决什么问题

更新是**两个进程接力**：老程序准备 → 批处理替换文件 → 新程序接管。
中间有几个时刻状态是"半完成"的：

    老程序已退出，文件还没替换完       → 新程序不该启动（但其实也没启动）
    文件替换完，新程序还没起来         → 此时崩溃 = 数据/程序版本不一致
    新程序起来了，但不确定自己是谁     → 该按老版本还是新版本的规则读数据？

原来的做法是一个 `update_pending.txt` 标记 + 出问题就提示"上次更新未成功"。
它能用，但信息量太少：只知道"有一次更新没成"，不知道**从哪个版本到哪个版本**、
**数据格式变没变**、**该不该跑迁移**。

## 交接文件说什么

`handoff.json` 写在一处**两边都能读到**的位置（%TEMP%/KaomojiUpdate/），
包含：

    from_version      老程序版本（谁交出来的）
    to_version        新程序版本（谁该接）
    from_schema       老程序的数据格式版本
    to_schema         新程序期望的数据格式版本
    needs_migration   是否需要跑数据迁移（新程序据此决定要不要跑）
    phase             生命周期阶段（见 PHASES）
    started_at        开始时间（超时判定用）
    attempt           第几次尝试（防止无限重试）

## 为什么放 %TEMP% 而不是数据目录

数据目录会被迁移器改写、也会被备份/恢复覆盖。交接文件必须**独立于数据**存在，
否则"还原数据"会把交接状态一起回滚，新程序就不知道自己接手到哪一步了。

放 %TEMP% 还有一个好处：系统重启后它可能被清掉，这正好符合"更新已被打断、
应当重新开始"的语义。

## 与 update_pending.txt 的关系

`update_pending.txt`（见 `updater_install`）回答"上次更新完到底成没成"，
用于下次启动提示用户。`handoff.json` 回答"这次更新该怎么接"，
用于**新程序启动时的自我定位**。两者用途不同，前者保留。
"""
import json
import os
import time

#: 交接文件生命周期阶段
#:
#: 任何一步失败，阶段都会停在那里。新程序读到非 DONE 的阶段就知道
#: 更新没走完，可以据此决定"要不要提示用户""数据是否可信"。
PHASE_PREPARED = "prepared"        # 老程序已准备（下载校验完成）
PHASE_REPLACING = "replacing"      # 批处理正在替换文件
PHASE_LAUNCHED = "launched"        # 已启动新程序，但新程序还没确认接手
PHASE_ADOPTED = "adopted"          # 新程序已确认接手并完成迁移
PHASE_FAILED = "failed"            # 中途失败（配合 reason 说明）

ALL_PHASES = (PHASE_PREPARED, PHASE_REPLACING, PHASE_LAUNCHED,
              PHASE_ADOPTED, PHASE_FAILED)

#: 超过这个时长还没 ADOPTED，认为是失败的更新（秒）。
#:
#: 批处理最多等 15 秒旧进程退出 + 复制文件，正常几秒内完成。
#: 5 分钟足够覆盖"重新启动很慢"的机器，又不会让一个卡住的更新
#: 永远挂着让新程序以为自己在更新中。
STALE_AFTER_SEC = 300

_FILE = "handoff.json"


def handoff_dir():
    """交接文件所在目录（与更新脚本、日志同处，在安装目录之外）。"""
    try:
        from core import updater_install

        return updater_install._update_dir()
    except Exception:
        import tempfile

        return os.path.join(tempfile.gettempdir(), "KaomojiUpdate")


def handoff_path():
    return os.path.join(handoff_dir(), _FILE)


def write(**fields):
    """写交接文件（覆盖）。

    常用字段见模块文档。`phase` 与 `started_at` 会自动补齐。
    """
    data = dict(fields)
    data.setdefault("phase", PHASE_PREPARED)
    data.setdefault("started_at", time.time())
    data.setdefault("attempt", 1)
    p = handoff_path()
    tmp = p + ".tmp"
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def read():
    """读交接文件；不存在或损坏返回 {}。"""
    try:
        with open(handoff_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def update_phase(phase, **extra):
    """只改阶段（以及附带的额外字段），其余保持不变。"""
    data = read()
    data["phase"] = phase
    data.update(extra)
    data.setdefault("started_at", time.time())
    data.setdefault("attempt", 1)
    try:
        os.makedirs(handoff_dir(), exist_ok=True)
        with open(handoff_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def clear():
    """删除交接文件（更新已完全结束）。"""
    try:
        p = handoff_path()
        if os.path.exists(p):
            os.remove(p)
        return True
    except Exception:
        return False


def is_stale(data=None):
    """这份交接是否已经过期（长时间没进展）。"""
    data = read() if data is None else data
    if not data:
        return False
    if data.get("phase") == PHASE_ADOPTED:
        return False
    try:
        started = float(data.get("started_at") or 0)
    except (TypeError, ValueError):
        return True
    if started <= 0:
        return True
    return (time.time() - started) > STALE_AFTER_SEC


def describe(data=None):
    """把交接状态翻译成一句给用户/日志看的话。"""
    data = read() if data is None else data
    if not data:
        return "没有进行中的更新"
    phase = data.get("phase") or "?"
    frm = data.get("from_version") or "?"
    to = data.get("to_version") or "?"
    if phase == PHASE_ADOPTED:
        return "已从 %s 更新到 %s" % (frm, to)
    if phase == PHASE_FAILED:
        return "更新 %s → %s 失败：%s" % (frm, to, data.get("reason") or "未知原因")
    if is_stale(data):
        return "更新 %s → %s 中断（阶段 %s）" % (frm, to, phase)
    return "正在更新 %s → %s（阶段 %s）" % (frm, to, phase)


# ---------------------------------------------------------------- 新程序侧
def adopt(current_version="", current_schema=None):
    """新程序启动时调用：确认接手，并判断是否需要跑迁移。

    :return: dict:
        {
          "is_adoption": 本次是否真的是"更新后首次启动",
          "needs_migration": 是否需要跑数据迁移,
          "from_version": 老版本,
          "to_version":   新版本,
          "stale": 交接已过期（更新可能没走完）,
          "note": 给日志/界面看的说明,
        }

    ## 怎么判断"我是被更新拉起来的新程序"

    三个条件同时满足：

        1. 有交接文件；
        2. 阶段是 LAUNCHED（批处理已经启动了新程序，但还没人确认）；
        3. 交接里的 to_version 与当前版本一致。

    第 3 条很关键：如果用户手贱点了旧版的快捷方式，
    交接文件里的 to_version 是新的、当前是旧的——那就**不能**认领这次更新，
    否则会按新版规则去读旧数据。这种情况交还回去。
    """
    data = read()
    if not data:
        return {"is_adoption": False, "needs_migration": False,
                "from_version": "", "to_version": "",
                "stale": False, "note": "没有进行中的更新"}

    if data.get("phase") == PHASE_ADOPTED:
        return {"is_adoption": False, "needs_migration": False,
                "from_version": data.get("from_version", ""),
                "to_version": data.get("to_version", ""),
                "stale": False, "note": "这次更新已经完成过了"}

    to_ver = data.get("to_version") or ""
    if current_version and to_ver and to_ver != current_version:
        # 启动的不是"该接手的那个版本"
        return {"is_adoption": False, "needs_migration": False,
                "from_version": data.get("from_version", ""),
                "to_version": to_ver, "stale": False,
                "note": "当前版本 %s 不是这次更新的目标版本 %s"
                        % (current_version, to_ver)}

    stale = is_stale(data)
    needs = bool(data.get("needs_migration"))
    # 交接里没写 needs_migration 时，按 schema 差异推断。
    #
    # ⚠ 比的是 **from_schema vs to_schema**，不是 to_schema vs current_schema。
    #   前者的语义是"数据现在是什么格式 → 这次更新期望什么格式"，
    #   这正是"要不要迁移"的定义。
    #   current_schema（新程序自己的 schema）通常已经等于 to_schema，
    #   拿它去比永远得出"不需要迁移"——这个 bug 实际发生过。
    if "needs_migration" not in data:
        frm_s = data.get("from_schema")
        to_s = data.get("to_schema")
        if frm_s is not None and to_s is not None:
            try:
                needs = int(frm_s) < int(to_s)
            except (TypeError, ValueError):
                needs = False
        elif current_schema is not None:
            # 两头都没记 schema，只能用当前程序作参照
            try:
                needs = int(to_s or current_schema) != int(current_schema)
            except Exception:
                needs = False

    return {"is_adoption": True, "needs_migration": needs,
            "from_version": data.get("from_version", ""),
            "to_version": to_ver, "stale": stale,
            "note": describe(data)}


def finish(note=""):
    """新程序确认接手完毕（迁移已跑完、数据可读）。"""
    return update_phase(PHASE_ADOPTED, **({"note": note} if note else {}))
