"""数据迁移编排：检测旧格式 → 调用外部迁移器 → 记录结果。

## 设计原则

### 1. 主线只认识当前格式

`core/` 里的业务代码不做"兼容旧格式"的判断。发现数据是旧格式时，
**在启动最早期**先把数据迁到当前格式，之后所有代码都按新格式写。

好处：兼容代码只存在于迁移器里，可以按需归档、删除，
不会随版本增长而在主线里越堆越多。

### 2. 迁移器是**外部脚本**，不 import 进主程序

    migrators/migrate_001_theme_profile.py

主程序通过**子进程**调用它，而不是 `import`。理由：

  * 迁移器可能依赖老版本的模块，那些模块现在可能已经删了；
  * 迁移器自己崩溃/语法错误，不该让主程序启动失败；
  * 迁移器可以独立测试、独立发布、独立退役。

### 3. 迁移前必须备份

迁移改的是**用户唯一的真实数据**。任何一步失败都可能让数据变成
"半新半旧"——既不是旧格式（旧版读不了），也不是新格式（新版读不了）。
所以：迁之前整目录快照，失败就整体还原。

### 4. 跳过而不是硬迁

`data_schema.txt` 记录"最后一次成功迁移到的版本"。
如果记录的版本 >= 当前支持版本，说明数据已经是最新的，**一条都不跑**。
这样正常用户永远不为迁移付成本（只读一个小文件）。

## 为什么不用"每次启动都跑一遍迁移"

迁移是**破坏性**的（就地改写文件）。每次启动都跑，意味着：

  * 每次启动都有写盘失败的风险；
  * 幂等性写错一次，数据就会被反复改写；
  * 用户降级回旧版时，数据永远回不去。

用版本号标记做门槛，迁移只在**跨版本时发生一次**。
"""
import json
import os
import shutil
import subprocess
import sys

from core import schema_version as SV

#: 迁移器脚本所在目录名（相对项目根 / 打包后的 _internal）
MIGRATORS_DIR = "migrators"

#: 单次迁移的超时（秒）。迁移应该秒级完成，卡住说明有问题。
MIGRATE_TIMEOUT = 120

#: 迁移备份目录名前缀
_BACKUP_PREFIX = "backup-before-migrate-"


def schema_file(data_dir):
    return os.path.join(data_dir, SV.SCHEMA_FILE)


def read_schema(data_dir):
    """读本机数据的 schema 版本。

    :return: int；文件不存在或内容损坏时返回 **None**（表示"未知"）。

    ## 为什么缺失时返回 None 而不是 0 或 CURRENT

    缺失有三种可能，处理方式完全不同：

        全新安装        → 应该直接写成 CURRENT，不跑任何迁移
        老版本遗留      → 是 schema 1，需要迁移
        文件被删/损坏   → 保守起见应当重新探测

    返回 None 让调用方必须显式处理这三种情况，而不是用一个默认值
    把问题掩盖过去（返回 0 会触发一轮本不该跑的迁移；
    返回 CURRENT 则会让真正的旧数据永远得不到迁移）。
    """
    p = schema_file(data_dir)
    try:
        with open(p, "r", encoding="utf-8") as f:
            raw = f.read().strip()
    except FileNotFoundError:
        return None
    except Exception:
        return None
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def write_schema(data_dir, version):
    """记录 schema 版本（原子写）。"""
    p = schema_file(data_dir)
    tmp = p + ".tmp"
    try:
        os.makedirs(data_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(str(int(version)))
        os.replace(tmp, p)
        return True
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def detect_schema(data_dir):
    """推断本机数据的 schema 版本。

    :return: int。全新安装返回 `CURRENT_SCHEMA`（无需迁移）。

    ## 探测逻辑

    1. 有 `data_schema.txt` → 用它；
    2. 没有，但目录里有数据文件 → **旧版本遗留**，按 schema 1 处理。
       这是本模块存在的核心场景：老用户从没有这个文件的版本升上来；
    3. 目录全空 → 全新安装，直接是当前版本。

    第 2 步的判据必须覆盖所有已知数据文件，漏一个就会把
    "其实有数据"误判成"全新安装"，结果旧数据被当成新格式读，静默错乱。
    """
    known = read_schema(data_dir)
    if known is not None:
        return known
    if _looks_like_legacy_data(data_dir):
        return SV.MIN_SUPPORTED_SCHEMA
    return SV.CURRENT_SCHEMA


#: 判断"目录里有旧数据"时看的文件（任一存在即算有数据）
_LEGACY_MARKERS = (
    "config.json",
    "user_state.json",
    "user_kaomoji.json",
    "user_triggers.json",
    "user_theme.json",
    "emotion_model_user.json",
    "rank_net.json",
)


def _looks_like_legacy_data(data_dir):
    for name in _LEGACY_MARKERS:
        if os.path.isfile(os.path.join(data_dir, name)):
            return True
    return False


def migrators_root():
    """迁移器目录的运行时路径（源码态在项目根，打包态在 _internal）。"""
    try:
        from core import runtime

        return runtime.resource_path(MIGRATORS_DIR)
    except Exception:
        return MIGRATORS_DIR


def available_migrators():
    """列出实际可用的迁移器模块名（不含 .py）。"""
    root = migrators_root()
    if not os.path.isdir(root):
        return set()
    out = set()
    for fn in os.listdir(root):
        if fn.endswith(".py") and not fn.startswith("_"):
            out.add(fn[:-3])
    return out


def plan(data_dir, target=None):
    """算出"这台机器需要跑哪些迁移"。

    :return: dict:
        {
          "current": 本机数据版本,
          "target":  目标版本,
          "steps":   [(from, to, module, desc), ...],
          "missing": [(a, b), ...],        链上缺失的区间
          "unavailable": [module, ...],    计划里需要但找不到脚本的
          "ok":      是否可以安全执行,
          "reason":  不可执行时的说明,
        }
    """
    target = SV.CURRENT_SCHEMA if target is None else int(target)
    cur = detect_schema(data_dir)
    result = {
        "current": cur,
        "target": target,
        "steps": [],
        "missing": [],
        "unavailable": [],
        "ok": True,
        "reason": "",
    }

    if cur == target:
        result["reason"] = "已是最新格式，无需迁移"
        return result
    if cur > target:
        # 用户降级了程序。数据比程序新——不能碰，否则新版读到旧结构会崩。
        result["ok"] = False
        result["reason"] = (
            "本机数据是 v%d 格式，比当前程序支持的 v%d 更新。"
            "这通常是因为你装回了旧版本。请升级程序，或使用旧版备份恢复数据。"
            % (cur, target))
        return result
    if cur < SV.MIN_SUPPORTED_SCHEMA:
        result["ok"] = False
        result["reason"] = (
            "本机数据是 v%d 格式，当前程序最低支持 v%d，无法自动升级。"
            "请安装一个中间版本先升级，或用备份恢复。"
            % (cur, SV.MIN_SUPPORTED_SCHEMA))
        return result

    result["missing"] = SV.missing_steps(cur, target)
    if result["missing"]:
        result["ok"] = False
        result["reason"] = (
            "缺少 v%d→v%d 的迁移步骤，无法自动升级。这是程序的问题，请反馈。"
            % result["missing"][0])

    steps = SV.steps_between(cur, target)
    have = available_migrators()
    for frm, to, module, desc in steps:
        if module not in have:
            result["unavailable"].append(module)
        result["steps"].append((frm, to, module, desc))

    if result["unavailable"]:
        result["ok"] = False
        result["reason"] = (
            "缺少迁移脚本：%s（打包时漏带了 %s/ 目录？）"
            % ("、".join(result["unavailable"]), MIGRATORS_DIR))
    return result


def backup_data_dir(data_dir):
    """迁移前把整个数据目录快照一份，返回备份路径（失败返回 ""）。"""
    import datetime

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(data_dir, _BACKUP_PREFIX + stamp)
    try:
        os.makedirs(dst, exist_ok=True)
        n = 0
        for name in os.listdir(data_dir):
            src = os.path.join(data_dir, name)
            if src == dst or not os.path.isfile(src):
                continue
            # 不备份历史备份目录本身（避免套娃）
            if name.startswith("backup-before-"):
                continue
            shutil.copy2(src, os.path.join(dst, name))
            n += 1
        return dst if n else ""
    except Exception:
        shutil.rmtree(dst, ignore_errors=True)
        return ""


def restore_data_dir(backup_dir, data_dir):
    """把快照还原回去（迁移失败时用）。"""
    if not backup_dir or not os.path.isdir(backup_dir):
        return False
    try:
        for name in os.listdir(backup_dir):
            src = os.path.join(backup_dir, name)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(data_dir, name))
        return True
    except Exception:
        return False


def run_migrator(module, data_dir, log=None):
    """以**子进程**方式执行一个迁移器。

    :return: `(ok, message)`

    ## 为什么是子进程

    见模块文档"迁移器是外部脚本"。补充两点实现细节：

    1. 用 `sys.executable` 启动，保证和主程序同一个 Python——
       打包态下它是 exe 自己，PyInstaller 会把 `-m` 参数当成入口脚本处理，
       所以这里只在**源码态**用 `-m`，打包态改为按文件路径直接执行；
    2. 输出捕获后写日志。迁移器的 print 在窗口程序里看不到，
       不捕获的话出问题完全没线索。
    """
    root = migrators_root()
    script = os.path.join(root, module + ".py")
    if not os.path.isfile(script):
        return False, "找不到迁移脚本：%s" % script

    frozen = bool(getattr(sys, "frozen", False))
    if frozen:
        # 打包态：用同一个 exe + 特殊参数（main.py 里转交给 migrator）
        cmd = [sys.executable, "--run-migrator", module, data_dir]
    else:
        cmd = [sys.executable, script, data_dir]

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=MIGRATE_TIMEOUT,
            creationflags=flags,
            # ⚠ 必须显式指定 UTF-8。
            #
            # `text=True` 默认用**系统区域编码**解码子进程输出，中文 Windows 上
            # 是 GBK。而迁移器打印的是 UTF-8 中文（Python 3 默认 stdout 编码
            # 在管道下也随区域走，但 JSON 里的中文经 ensure_ascii=False
            # 输出为非 ASCII 字节）。实测直接抛：
            #
            #     UnicodeDecodeError: 'gbk' codec can't decode byte 0xa7
            #
            # 更糟的是它发生在 subprocess 内部的读线程里，
            # 异常被 pytest 记为 "unhandled thread exception"，
            # 主流程只会看到"迁移器返回 1（无输出）"——完全查不到原因。
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        return False, "迁移超时（%d 秒），已中止" % MIGRATE_TIMEOUT
    except Exception as e:
        return False, "无法启动迁移器：%r" % (e,)

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if log is not None:
        try:
            if out:
                log("info", "migrate", "[%s] %s" % (module, out[-2000:]))
            if err:
                log("warn", "migrate", "[%s stderr] %s" % (module, err[-2000:]))
        except Exception:
            pass

    if proc.returncode != 0:
        detail = (err or out or "").strip().splitlines()
        return False, "迁移器返回 %d：%s" % (
            proc.returncode, detail[-1] if detail else "（无输出）")

    # 迁移器自己也可能报"跳过"，用 JSON 结果判断更可靠
    try:
        data = json.loads(out.splitlines()[-1]) if out else {}
    except Exception:
        data = {}
    if isinstance(data, dict) and data.get("ok") is False:
        return False, str(data.get("message") or "迁移器报告失败")
    return True, (data.get("message") if isinstance(data, dict) else "") or "完成"


def migrate(data_dir, log=None, target=None):
    """执行完整迁移流程。

    :return: dict: {"ok", "message", "from", "to", "ran": [...], "backup"}
    """
    p = plan(data_dir, target)
    if not p["ok"]:
        return {"ok": False, "message": p["reason"],
                "from": p["current"], "to": p["target"],
                "ran": [], "backup": ""}
    if not p["steps"]:
        # 已经是当前版本（或 plan 认为无需动作）
        if p["current"] != p["target"]:
            write_schema(data_dir, p["target"])
        return {"ok": True, "message": "无需迁移",
                "from": p["current"], "to": p["target"],
                "ran": [], "backup": ""}

    backup = backup_data_dir(data_dir)
    if log is not None:
        try:
            log("info", "migrate",
                "开始数据迁移 v%d → v%d，共 %d 步，备份于 %s"
                % (p["current"], p["target"], len(p["steps"]), backup or "（未备份）"))
        except Exception:
            pass

    # ⚠ 开跑前先把**当前**版本落盘。
    #
    # 老版本升上来的机器根本没有 data_schema.txt（`detect_schema` 是靠
    # "目录里有数据文件"推断出 schema 1 的）。如果不先写，第一步执行时
    # 磁盘上没有版本记录，中途崩溃后重跑仍然从第 1 步开始——
    # 而"每步成功后立刻落版本号"这条保护就形同虚设。
    #
    # 写成 p["current"] 而不是 p["target"]：中途失败时数据确实还停在
    # current（已回滚），版本号必须如实反映这一点，否则下次启动
    # 会以为迁移完成了，拿旧数据当新格式读。
    write_schema(data_dir, p["current"])

    ran = []
    for frm, to, module, desc in p["steps"]:
        ok, msg = run_migrator(module, data_dir, log)
        if not ok:
            restored = restore_data_dir(backup, data_dir)
            return {"ok": False,
                    "message": "迁移失败（v%d→v%d）：%s。%s"
                               % (frm, to, msg,
                                  "已还原到迁移前的数据" if restored
                                  else "⚠ 还原失败，请用备份目录手动恢复：" + backup),
                    "from": p["current"], "to": to,
                    "ran": ran, "backup": backup}
        ran.append(module)
        # 每步成功后立刻落版本号：中途崩溃后重跑，不会重复执行已完成的步骤
        write_schema(data_dir, to)

    write_schema(data_dir, p["target"])
    return {"ok": True,
            "message": "已迁移 v%d → v%d（%d 步）"
                       % (p["current"], p["target"], len(ran)),
            "from": p["current"], "to": p["target"],
            "ran": ran, "backup": backup}
