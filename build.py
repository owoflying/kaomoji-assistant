"""打包脚本：把项目构建为 KaomojiAssistant 可执行程序（onedir）。

用法：
    .venv/Scripts/python.exe build.py                       # 交互模式：无参数时逐项提示输入版本/说明
    .venv/Scripts/python.exe build.py --version v1.2        # 直接编译正式版本（关于页显示 v1.2(commit)）
    .venv/Scripts/python.exe build.py --version v1.2 --notes "本次更新：xxx"
    .venv/Scripts/python.exe build.py --version v1.2 --notes-file CHANGELOG.txt

提示：传入任意命令行参数即按参数直接编译（跳过交互）；不带参数则进入交互模式。

产物：
    dist/KaomojiAssistant/KaomojiAssistant.exe  （连同依赖 DLL 与 data 资源）

版本信息（BUILD_COMMIT / BUILD_VERSION / BUILD_NOTES）由 build.py 在 PyInstaller
运行前写入 core/_build_version.py（已加入 .gitignore，自动生成），供打包态（无 git）
关于页与首次启动「欢迎更新」弹窗使用。
"""
import os
import sys
import subprocess
import argparse

import PyInstaller.__main__
from core.app_icon import save_ico

HERE = os.path.dirname(os.path.abspath(__file__))
# 应用名（PyInstaller 的 --name，也是 onedir 产物目录名与发布包内顶层目录名）
_APP_NAME = "KaomojiAssistant"
DATA = os.path.join(HERE, "data", "kaomoji.json")
#: 情绪识别小网络的权重。训练脚本 tools/train_emotion_model.py 产出。
#: ⚠ 必须随包分发，否则打包后情绪识别只能退回关键词匹配。
DATA_MODEL = os.path.join(HERE, "data", "emotion_model.json")

#: 需要随包分发的**全部**只读数据文件。
#:
#: ## 为什么改成列表 + 自动校验
#:
#: 原来是逐个写 `--add-data`。结果 `data/themes.json` 被漏了——
#: 发布版读不到预设文件，只剩代码里回落的 classic，
#: midnight / warm / contrast 全部消失，主题编辑器也失去基底色板。
#: 而本地源码运行一切正常，**这个 bug 只有打包后才暴露**。
#:
#: 所以这里改成：登记清单 + 构建时逐个断言存在，任何一项缺失直接
#: 构建失败，而不是打出一个"少了点东西"的包发出去。
#:
#: ⚠ 新增只读数据（预设、权重、内置文案…）时**必须**加到这里。
#: 用户数据（user_*.json / config.json / rank_net.json）不能加，那些在 APPDATA 里。
#:
#: ## rank_net.json 为什么**不在**清单里
#:
#: 它曾经在这里，注释还写着"推荐网络初始权重"。但那个文件是
#: `UserState.save_rank_net()` 写出来的**用户学习结果**——里面的
#: `samples` 是这台机器上真实选过多少次候选条。把它当只读资源
#: 打进发布包，等于把开发者的个人使用记录分发给每个用户，
#: 而且会让新用户一开局就背着别人的排序偏好。
#:
#: `.gitignore` 里本来就写着 `data/rank_net.json`（不该入库），
#: 两个地方互相矛盾。现在统一：**它是用户数据，不随包**。
#: `RankNet()` 的随机初始化本来就是正确的冷启动状态。
READONLY_DATA = [
    ("data/kaomoji.json", "颜文字库"),
    ("data/emotion_model.json", "情绪识别权重"),
    ("data/themes.json", "主题预设色板"),
]

#: 明确**不应该**出现在发布包里的数据（构建时检查，出现就报错）。
#:
#: 这些都是 `UserState` / 插件写的用户数据。源码态运行时它们落在
#: `data/` 下，一旦被打进 `_internal/data/`，用户改完重启就会被
#: 只读副本覆盖，或者更糟——看到别人的数据。
FORBIDDEN_DATA = [
    ("data/rank_net.json", "推荐网络学习结果（用户个人数据）"),
    ("data/user_state.json", "最近使用/收藏（用户个人数据）"),
    ("data/user_kaomoji.json", "用户自定义颜文字"),
    ("data/user_triggers.json", "用户快捷短语"),
    ("data/user_theme.json", "用户自定义主题"),
]

FONT = os.path.join(HERE, "ui", "fonts", "FluentSystemIcons-Regular.ttf")
#: 数据迁移器目录（旧格式升级脚本，随包分发但不被 import）
MIGRATORS = os.path.join(HERE, "migrators")
#: 数据 schema 版本标记文件：打包时生成，写在临时目录再随包带上。
#:
#: 为什么需要这个文件而不是只靠 `_build_version.BUILD_SCHEMA`：
#: 老程序读**新包**的 schema 时，它读不到包里那个 Python 模块
#: （那是打进去的字节码，不在源码树里）。放一个纯文本文件在
#: 包内 `data/` 下，老程序解压暂存目录后就能直接读。
SCHEMA_MARKER = os.path.join(HERE, "build", "data_schema.txt")
# 应用图标：与系统托盘同款（白底圆角 + 颜文字），构建时自动生成 .ico
ICO = os.path.join(HERE, "app.ico")


def readonly_data_args():
    """生成 `--add-data` 参数对，并校验每个文件都存在。"""
    out = []
    missing = []
    for rel, desc in READONLY_DATA:
        path = os.path.join(HERE, rel.replace("/", os.sep))
        if not os.path.isfile(path):
            missing.append("%s（%s）" % (rel, desc))
            continue
        # 目标目录固定是 data/（与 core.runtime.resource_path 对应）
        out.extend(["--add-data", "%s%sdata" % (path, os.pathsep)])
    if missing:
        raise SystemExit(
            "缺少需要随包分发的只读数据：\n  "
            + "\n  ".join(missing)
            + "\n\n这些文件缺失会导致发布版功能不完整"
              "（例如没有主题预设色板）。\n"
              "请先补齐，或确认 READONLY_DATA 清单是否写错。")
    return out


def assert_no_user_data():
    """确认没有任何**用户数据**混进了待打包的 data 目录。

    ## 为什么构建期就要拦

    `data/` 是源码态和打包态共用的目录名：源码态下它同时存放
    「只读素材」和「用户数据」，而 `--add-data` 是按文件逐个加的，
    所以**只有被 READONLY_DATA 登记的文件才会进包**——这本身是安全的。

    但风险在别处：一旦有人图省事写了 `--add-data data;data`（整目录），
    或者把某个用户文件加进 READONLY_DATA，就会把开发者自己的
    最近使用记录、自定义颜文字、推荐网络学习结果一起发出去。

    这个检查就是拦那一下。它不是"验证功能"，是**防止发布事故**。

    :raises SystemExit: 发现禁用的数据文件被登记进 READONLY_DATA
    """
    registered = {rel.replace("/", os.sep) for rel, _ in READONLY_DATA}
    leaked = []
    for rel, desc in FORBIDDEN_DATA:
        norm = rel.replace("/", os.sep)
        if norm in registered:
            leaked.append("%s（%s）" % (rel, desc))
    if leaked:
        raise SystemExit(
            "以下文件是**用户数据**，不能随包分发：\n  "
            + "\n  ".join(leaked)
            + "\n\n它们包含使用者本人的记录（最近使用/收藏/学习结果），"
              "打进发布包等于把这些内容发给每一个用户。\n"
              "请从 READONLY_DATA 里移除。")


ARGS = [
    "main.py",
    "--name", "KaomojiAssistant",
    "--onedir",
    "--windowed",          # 无控制台窗口，作为托盘程序运行
    "--icon", ICO,         # exe 文件图标，与托盘同款
    "--noconfirm",
    "--clean",
    # 只读数据（颜文字库 / 情绪权重 / 主题预设 / 推荐网络权重）。
    # 清单见 READONLY_DATA，缺失会直接构建失败。
] + readonly_data_args() + [
    # 内置图标字体（Fluent System Icons，MIT 许可）：随包分发，Win10 也能显示
    # 目标路径需与 core.runtime.resource_path("ui","fonts",...) 完全对应。
    # 注意：--add-data 的目标必须是“目录”，文件名由源自动带入；
    # 若写成 ".../ui/fonts/FluentSystemIcons-Regular.ttf" 会建出同名子目录导致嵌套一层！
    "--add-data", "%s%sui/fonts" % (FONT, os.pathsep),
    # ---- 数据迁移器 ----
    #
    # `migrators/` 下是"把旧格式数据升到当前格式"的独立脚本。
    # 它们**不 import 进主程序**，只在需要时以子进程调用
    # （见 core/migration.py 的说明）。
    #
    # ⚠ 必须随包分发，且目标目录名要与
    #   core.migration.MIGRATORS_DIR 一致——否则升级时才报
    #   "缺少迁移脚本"，而那时用户的旧数据已经读不出来了。
    "--add-data", "%s%smigrators" % (MIGRATORS, os.pathsep),
    # ---- 数据 schema 版本（供更新交接判断是否需要迁移）----
    "--add-data", "%s%sdata" % (SCHEMA_MARKER, os.pathsep),
    # 确保 Windows 平台后端被打包（否则运行到全局键盘监听时报 ImportError）
    "--hidden-import", "pynput.keyboard._win32",
    "--hidden-import", "pynput.mouse._win32",
    "--hidden-import", "pynput._util.win32",
    # 强制收集项目自有包的全部子模块，避免 __init__.py 缺失/命名空间包导致被 PyInstaller 漏打包
    "--collect-submodules", "ui",
    "--collect-submodules", "core",
    # 把项目根加入分析路径，确保 ui/core 等顶层包被定位
    "--paths", HERE,
]


def assert_migrators_present():
    """确认迁移器目录存在，且链上每一步都有对应脚本。

    ## 为什么构建期就校验

    迁移器缺失的后果是**灾难性的**：老用户升级后，程序发现数据是旧格式，
    却找不到能转换它的脚本，于是拒绝启动——用户从"能用"变成"打不开"。

    而且这个错误只在"真的有人从旧版本升级"时才暴露，本地开发永远测不到。
    """
    if not os.path.isdir(MIGRATORS):
        raise SystemExit(
            "缺少 migrators/ 目录。\n"
            "数据迁移器必须随包分发，否则旧版本用户升级时会打不开程序。")

    try:
        import sys as _sys
        if HERE not in _sys.path:
            _sys.path.insert(0, HERE)
        from core import schema_version as SV
    except Exception as e:
        raise SystemExit("无法读取迁移步骤表（core/schema_version）：%r" % (e,))

    missing = []
    for frm, to, module, desc in SV.MIGRATION_STEPS:
        p = os.path.join(MIGRATORS, module + ".py")
        if not os.path.isfile(p):
            missing.append("v%d→v%d：%s.py（%s）" % (frm, to, module, desc))
    if missing:
        raise SystemExit(
            "迁移链上有步骤缺少脚本：\n  " + "\n  ".join(missing)
            + "\n\n缺任何一步，跳版本升级都会失败。")


def write_schema_marker():
    """生成包内 `data/data_schema.txt`（老程序读新包的 schema 时用）。

    ## 为什么还要一个纯文本文件

    老程序用 `--run-migrator` 读不到**包里那个 exe** 的
    `_build_version.BUILD_SCHEMA`（那是打进去的字节码）。
    但它解压暂存目录后可以直接读这个文本文件，从而知道
    "这个包里期望的数据格式是哪一代"，写进交接文件给新程序看。
    """
    try:
        import sys as _sys
        if HERE not in _sys.path:
            _sys.path.insert(0, HERE)
        from core.schema_version import CURRENT_SCHEMA
    except Exception:
        CURRENT_SCHEMA = 0
    os.makedirs(os.path.dirname(SCHEMA_MARKER), exist_ok=True)
    with open(SCHEMA_MARKER, "w", encoding="utf-8") as f:
        f.write(str(int(CURRENT_SCHEMA)))
    print("[build] 写入数据格式标记 data_schema.txt = %d" % CURRENT_SCHEMA)
    return SCHEMA_MARKER


def stage_packaged_installer():
    """构建后把包内安装器放到产物根目录。

    ## 为什么放在 onedir 的**根**（exe 旁边）而不是 _internal 里

    `launch_installer` 是在**解压好的暂存目录**里找这个文件，
    而暂存目录的根就是 onedir 产物目录的根（exe 与 _internal 同级）。
    放对了位置，老程序一解压就能看到它。

    ## 为什么需要它

    替换逻辑原本由老程序现场生成，等于冻结在用户当前版本里。
    带上这个文件后，新包可以定义自己的替换方式——这是"更新器自身大改"
    能成立的前提。详见 core/updater_install.PACKAGED_INSTALLER。
    """
    src = os.path.join(HERE, "installer", "_installer.bat")
    if not os.path.isfile(src):
        print("[build] 警告：缺少 installer/_installer.bat，"
              "本次产物将使用老程序内置的替换脚本")
        return None
    dist_dir = os.path.join(HERE, "dist", _APP_NAME)
    if not os.path.isdir(dist_dir):
        print("[build] 未找到产物目录，跳过安装器复制")
        return None
    dst = os.path.join(dist_dir, "_installer.bat")
    try:
        with open(src, "rb") as f:
            data = f.read()
        # 批处理必须是 CRLF，否则 cmd.exe 解析会出怪问题
        data = data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        with open(dst, "wb") as f:
            f.write(data)
        print("[build] 已放入包内安装器：%s" % dst)
        return dst
    except Exception as e:
        print("[build] 复制安装器失败：%s" % e)
        return None


def write_build_version(version="", notes=""):
    """构建前把版本信息写入 core/_build_version.py，供打包态（无 git）回退显示。

    version: 人工版本标签（如 v1.2）；空串表示开发构建（关于页仅显示 commit 短哈希）。
    notes:   更新说明（changelog），将显示在首次启动的「欢迎更新」弹窗。
    该文件由本脚本自动生成，已加入 .gitignore，请勿手改。

    ## 为什么要烘焙 BUILD_SCHEMA

    更新流程需要知道"**包里这个程序**期望什么数据格式"，而不是
    "正在跑的老程序期望什么"。老程序写交接文件时要用到这个值，
    它只能从包里读——所以打包时就把它写进去。

    数据格式版本来自 `core/schema_version.CURRENT_SCHEMA`，随代码结构变化，
    不需要人手填。
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=HERE, capture_output=True, text=True, timeout=5,
        )
        commit = out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        commit = ""
    if not commit:
        commit = "unknown"

    # 数据 schema 版本（从代码里读，别手写）
    try:
        import sys as _sys
        if HERE not in _sys.path:
            _sys.path.insert(0, HERE)
        from core.schema_version import CURRENT_SCHEMA as _SCHEMA
    except Exception as e:
        print("[build] 警告：读不到 CURRENT_SCHEMA（%r），烘焙为 0" % (e,))
        _SCHEMA = 0

    path = os.path.join(HERE, "core", "_build_version.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write('# 由 build.py 自动生成，请勿手改；记录构建所用版本信息。\n')
        f.write('BUILD_COMMIT = "%s"\n' % commit)
        f.write('BUILD_VERSION = "%s"\n' % (version or ""))
        # 用 repr 安全转义多行/引号，确保生成的是合法 Python 字符串字面量
        f.write('BUILD_NOTES = %s\n' % repr(notes or ""))
        f.write('# 这次构建期望的数据 schema 版本（供更新交接判断是否需要迁移）\n')
        f.write('BUILD_SCHEMA = %d\n' % int(_SCHEMA))
    print("[build] 写入构建版本 commit=%s version=%s schema=%s -> %s"
          % (commit, version or "(dev)", _SCHEMA, path))


def _cleanup_build_version():
    """打包完成后移除源码树里的临时构建文件，避免污染源码态版本号。

    core/_build_version.py 仅用于 PyInstaller 打包期注入（随包分发到 onedir），
    构建结束后必须删掉；否则源码态程序会因读取它而显示错误的烘焙版本号。
    该文件已加入 .gitignore，删除不影响仓库。
    """
    try:
        path = os.path.join(HERE, "core", "_build_version.py")
        if os.path.exists(path):
            os.remove(path)
            print("[build] 已清理临时构建版本文件: %s" % path)
    except Exception as e:
        print("[build] 清理构建版本文件失败（可忽略）: %s" % e)


def _make_release_zip(version):
    """把 onedir 产物打成自动更新用的 zip。

    **为什么必须打 zip**：自动更新要把整份程序替换掉，而 GitHub Release 的
    资产是单个文件。onedir 是"一个文件夹"，所以必须先压缩。

    **压缩结构必须是**（auto-updater 的 `detect_layout` 依赖它）：

        KaomojiAssistant/
            KaomojiAssistant.exe
            _internal/...

    即**带一层顶层目录**。这样解压后天然是一个完整的程序目录；若把内容直接
    放在根上，用户手工解压时会散落一地。

    产物名带上版本，便于资产区分：``KaomojiAssistant-v1.2-win64.zip``。
    开发构建（无版本标签）不打 zip —— 自动更新只对正式发布版有意义。
    """
    import zipfile

    if not version:
        print("[build] 开发构建（无版本标签），跳过发布包生成。")
        return None

    dist_dir = os.path.join(HERE, "dist", _APP_NAME)
    if not os.path.isdir(dist_dir):
        print("[build] 未找到产物目录 %s，跳过发布包生成。" % dist_dir)
        return None

    tag = version if version.lower().startswith("v") else "v" + version
    out_name = "%s-%s-win64.zip" % (_APP_NAME, tag)
    out_path = os.path.join(HERE, "dist", out_name)

    print("[build] 正在生成发布包 %s ..." % out_path)
    count = 0
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED,
                         compresslevel=6) as z:
        for root, _dirs, files in os.walk(dist_dir):
            for fn in files:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, dist_dir)
                # 包内路径统一用正斜杠，且带一层顶层目录
                arc = "%s/%s" % (_APP_NAME, rel.replace("\\", "/"))
                z.write(full, arc)
                count += 1

    size_mb = os.path.getsize(out_path) / (1024.0 * 1024.0)
    print("[build] 发布包已生成：%s（%d 个文件，%.1f MB）"
          % (out_path, count, size_mb))
    print("[build] 上传到 GitHub Release 后，自动更新即可识别。")
    return out_path


def _build_with(version, notes):
    """执行实际构建：校验 → 生成 ico/schema 标记 → 烘焙版本 → PyInstaller → 打包。"""
    # 先拦发布事故：用户数据绝不能进包
    assert_no_user_data()
    # 迁移器必须在包内，否则旧用户升级后打不开
    assert_migrators_present()
    # 生成包内 schema 标记（供更新交接判断是否需要迁移）
    write_schema_marker()
    # 构建前先生成与托盘同款的 ico 图标
    save_ico(ICO)
    # 烘焙版本信息，供关于页与更新弹窗使用
    write_build_version(version=version, notes=notes)
    try:
        code = PyInstaller.__main__.run(ARGS)
    finally:
        # 无论成功失败，打包结束后清除源码树里的临时构建文件，
        # 否则源码态程序会误读它而导致版本号被覆盖。
        _cleanup_build_version()
    if code == 0:
        # 打包成功 → 把包内安装器放到产物根（必须在**打 zip 之前**，
        # 否则发布包里就没有它，更新逻辑又退回老程序内置脚本）
        try:
            stage_packaged_installer()
        except Exception as e:
            print("[build] 放入包内安装器失败：%s" % e)
        # 打包成功才生成可自动更新的发布包
        try:
            _make_release_zip(version)
        except Exception as e:
            print("[build] 生成发布包失败：%s" % e)
    sys.exit(code)


def _parse_cli_args():
    """解析命令行参数（仅在传入任意参数时调用，保留原直接编译路径）。"""
    parser = argparse.ArgumentParser(description="构建 KaomojiAssistant（onedir）")
    parser.add_argument("--version", default="",
                        help="正式版本标签，如 v1.2；省略则为开发构建（仅显示 commit 短哈希）")
    parser.add_argument("--notes", default="",
                        help="更新说明（changelog），显示在首次启动弹窗")
    parser.add_argument("--notes-file", default="",
                        help="从文件读取更新说明（优先级高于 --notes）")
    return parser.parse_args()


def _interactive_mode():
    """无任何命令行参数时的人性化交互构建模式。"""
    print("=" * 52)
    print("   KaomojiAssistant 构建脚本（交互模式）")
    print("=" * 52)
    print("说明：直接回车可跳过对应项（开发构建，关于页仅显示 commit）。\n")
    version = input("请输入版本标签（如 v1.2，留空=开发构建）：").strip()

    print()
    print("请输入更新说明（用于首次启动「欢迎更新」弹窗）：")
    print("  - 直接输入多行文本，单独一行空回车结束；")
    print("  - 或以 @ 开头输入文件路径（如 @CHANGELOG.txt）从文件读取；")
    print("  - 连续两次回车（无内容）表示无更新说明。")
    first = input("> ")
    notes = ""
    if first.startswith("@"):
        p = first[1:].strip()
        try:
            with open(p, "r", encoding="utf-8") as f:
                notes = f.read()
            print("[build] 已从 %s 读取更新说明（%d 字符）" % (p, len(notes)))
        except Exception as e:
            print("[build] 读取 %s 失败：%s，将使用空说明" % (p, e))
    elif first.strip() != "":
        lines = [first]
        while True:
            line = input("> ")
            if line == "":
                break
            lines.append(line)
        notes = "\n".join(lines)

    print()
    print("构建配置：版本=%s | 更新说明=%d 字符"
          % (version or "(开发构建)", len(notes)))
    confirm = input("确认开始构建？(Y/n)：").strip().lower()
    if confirm not in ("", "y", "yes"):
        print("[build] 已取消构建。")
        sys.exit(0)
    _build_with(version, notes)


if __name__ == "__main__":
    if len(sys.argv) > 1:
        # 传入任意命令行参数：按 argparse 直接编译（沿用原路径，跳过交互）
        args = _parse_cli_args()
        notes = args.notes
        if args.notes_file:
            try:
                with open(args.notes_file, "r", encoding="utf-8") as nf:
                    notes = nf.read()
            except Exception as e:
                print("[build] 读取 notes-file 失败：%s" % e)
        _build_with(args.version, notes)
    else:
        # 无任何参数：进入人性化交互模式
        _interactive_mode()
