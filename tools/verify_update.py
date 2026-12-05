"""更新验证：把两个版本的构建结果装到隔离目录，模拟真实升级。

## 为什么需要一个独立脚本

真实更新流程是：

    v1.0 运行 → 检查到 v1.1 → 下载解压 → 写交接 → 启安装器
    → 替换文件 → 起 v1.1 → v1.1 认领交接 → 数据迁移 → 完成

其中"下载"要联网，不好在本地测。但这个脚本可以**跳过下载**，
直接拿两个构建产物模拟后半段——那才是真正容易出错的地方
（替换、回滚、交接、迁移）。

## 用法

    python _verify_update.py <v1目录> <v2目录>

它会：

    1. 把 v1 复制到隔离的"安装目录"
    2. 造一份 schema 1 的老数据（模拟老用户）
    3. 用 v1 的代码逻辑准备更新（解压 v2、写交接、生成安装脚本）
    4. 执行安装脚本（真实批处理）
    5. 用 v2 的逻辑认领交接 + 跑迁移
    6. 逐项断言
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

# 脚本在 tools/ 下，项目根是上一级
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

PASS = []
FAIL = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    mark = "OK  " if cond else "FAIL"
    print("  %s %s%s" % (mark, name, ("  <- " + detail) if detail and not cond else ""))


def make_legacy_data(data_dir):
    """造一份 schema 1 的老用户数据。"""
    os.makedirs(data_dir, exist_ok=True)
    legacy_cfg = {
        # 平铺外观键（schema 1 的形态）
        "theme": "dark",
        "theme_mode": "dark",
        "theme_preset": "midnight",
        "panel_alpha": 0.66,
        "material_enabled": True,
        "material_type": "frosted",
        "material_strength": 71,
        "accent_mode": "custom",
        "accent_custom": "#abcdef",
        "picker_use_own_image": True,
        "picker_material_type": "fog",
        # 非外观键
        "hotkey": "<ctrl>+<alt>+j",
        "max_recent": 55,
        "page_size": 5,
    }
    with open(os.path.join(data_dir, "config.json"), "w",
              encoding="utf-8") as f:
        json.dump(legacy_cfg, f, ensure_ascii=False, indent=2)
    with open(os.path.join(data_dir, "user_kaomoji.json"), "w",
              encoding="utf-8") as f:
        json.dump({"groups": [{"name": "我的", "items": ["(^_^)"]}]}, f)
    with open(os.path.join(data_dir, "user_state.json"), "w",
              encoding="utf-8") as f:
        json.dump({"recent": ["(A)", "(B)"], "favorites": ["(A)"]}, f)
    # 故意**不写** data_schema.txt —— 模拟从没有这个文件的旧版本升上来
    return legacy_cfg


def main():
    if len(sys.argv) < 3:
        print("用法: python _verify_update.py <v1目录> <v2目录>")
        return 2
    v1_dir = os.path.abspath(sys.argv[1])
    v2_dir = os.path.abspath(sys.argv[2])

    from core import handoff, migration, schema_version as SV, updater_install

    work = tempfile.mkdtemp(prefix="updverify_")
    print("工作目录:", work)

    # ⚠ 用**唯一文件名**，必须在复制之前定义。
    #
    # 安装脚本里有一句 `tasklist /FI "IMAGENAME eq %EXE%"` 用来等旧进程退出。
    # 如果本机恰好有同名的 KaomojiAssistant.exe 在跑（比如用户开着正式版），
    # 这一句会一直匹配到，于是白等满 15 秒超时才继续——
    # 不致命，但会让人以为"安装器卡住了"。
    #
    # 更糟的是脚本随后会 `start` 这个名字，结果启动的是
    # **正在运行的正式版**而不是测试副本，验证就失真了。
    exe = "KaoUpdVerify.exe"

    # ---- 1. 装 v1 ----
    print("\n[1] 安装 v1.0 到隔离目录")
    install = os.path.join(work, "app")
    shutil.copytree(v1_dir, install)
    # 把 exe 改名成测试专用名字
    _src_exe = os.path.join(install, "KaomojiAssistant.exe")
    if os.path.isfile(_src_exe):
        os.rename(_src_exe, os.path.join(install, exe))
    check("v1 有 exe", os.path.isfile(os.path.join(install, exe)))
    check("v1 有 _internal", os.path.isdir(os.path.join(install, "_internal")))
    check("v1 包内没有安装器（老包）",
          not os.path.isfile(os.path.join(install, "_installer.bat")))

    # ---- 2. 造老数据 ----
    print("\n[2] 造 schema 1 的老用户数据")
    data = os.path.join(work, "data")
    make_legacy_data(data)
    check("没有 data_schema.txt（模拟旧版）",
          not os.path.isfile(os.path.join(data, "data_schema.txt")))
    check("检测为 schema 1", migration.detect_schema(data) == 1,
          "实际 %r" % migration.detect_schema(data))

    # ---- 3. 模拟 v1 准备更新 ----
    print("\n[3] v1 准备更新（解压 v2 + 写交接 + 生成安装脚本）")
    # 把 v2 打成 zip，模拟"下载到的更新包"
    pkg = os.path.join(work, "update.zip")
    import zipfile
    with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(v2_dir):
            for fn in files:
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, v2_dir)
                zf.write(full, arcname="KaomojiAssistant/" + rel.replace("\\", "/"))
    check("更新包已生成", os.path.isfile(pkg))

    # 解压到暂存目录（模拟 prepare）
    staging = os.path.join(work, "staging")
    os.makedirs(staging)
    with zipfile.ZipFile(pkg) as zf:
        zf.extractall(staging)
        root_prefix = "KaomojiAssistant"
    stage_root = os.path.join(staging, root_prefix)
    # 暂存目录里的 exe 也要改成同一个测试名（安装脚本按 %EXE% 找它）
    _stage_exe = os.path.join(stage_root, "KaomojiAssistant.exe")
    if os.path.isfile(_stage_exe):
        os.rename(_stage_exe, os.path.join(stage_root, exe))
    check("暂存目录有 exe", os.path.isfile(os.path.join(stage_root, exe)))
    check("暂存目录带包内安装器",
          os.path.isfile(os.path.join(stage_root, "_installer.bat")))

    # 写交接（模拟 updater._write_handoff）
    handoff.write(
        from_version="1.0", to_version="1.1",
        from_schema=1, to_schema=SV.CURRENT_SCHEMA,
        needs_migration=True, phase=handoff.PHASE_PREPARED)
    check("交接文件已写", bool(handoff.read()))
    handoff.update_phase(handoff.PHASE_REPLACING)

    # ---- 4. 执行安装脚本 ----
    print("\n[4] 执行包内安装器（真实批处理）")
    script = updater_install.find_packaged_installer(stage_root)
    check("找到包内安装器", bool(script))
    if not script:
        return 1

    # 把安装脚本复制到安装目录之外（真实流程就是这样）
    script_copy = os.path.join(work, "_installer.bat")
    shutil.copy2(script, script_copy)

    # ⚠ 让批处理和 Python 侧看到**同一个**临时目录。
    #
    # 脚本里写的是 %TEMP%\KaomojiUpdate\update_log.txt；
    # 而 updater_install.log_path() 用的是 tempfile.gettempdir()。
    # 正常情况下两者相同，但在这个沙箱里 gettempdir() 被解析到了项目根
    # （系统 TEMP 对 Python 只读，tempfile 回退到工作区）。
    # 不显式对齐的话，验证脚本会去读一个**永远不会被写入**的路径，
    # 得出"安装器没写日志"的错误结论。
    _shared_temp = tempfile.gettempdir()
    env = dict(os.environ,
               TEMP=_shared_temp,
               TMP=_shared_temp,
               KAOMOJI_INSTALL_DIR=install,
               KAOMOJI_STAGING_DIR=stage_root,
               KAOMOJI_EXE_NAME=exe)
    # 清掉旧日志，便于判断本次结果
    log = updater_install.log_path()
    try:
        os.remove(log)
    except Exception:
        pass

    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # ⚠ **绝不能用 capture_output=True**。
    #
    # 安装脚本最后一句是 `start "" "%INS%\%EXE%"` 启动新程序。
    # `start` 起的子进程会**继承批处理的 stdout/stderr 句柄**；
    # 而 GUI 程序会一直运行不退出，于是管道永远不会 EOF，
    # `communicate()` 就一直等到超时（实测 180 秒后被强杀）。
    #
    # 更迷惑的是：此时脚本其实**已经跑完了**（staging 被清理、
    # 文件已替换、新程序已启动），看起来却像"安装器卡住了"。
    #
    # 真实流程里 `updater_install.launch_installer` 用的是
    # `stdout=DEVNULL, stderr=DEVNULL` —— 这里必须对齐，
    # 否则验证的是"调用方式"，不是产品行为。
    #
    # 结果改从**日志文件**读（那才是脚本留下的可靠产物）。
    proc = subprocess.run(["cmd.exe", "/c", script_copy], env=env,
                          stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL,
                          timeout=180,
                          creationflags=flags)
    print("  安装器退出码:", proc.returncode)

    # 脚本会 start 新程序——立刻杀掉，避免真的跑起来
    time.sleep(2)
    subprocess.run(["taskkill", "/F", "/IM", exe], capture_output=True,
                   creationflags=flags)
    time.sleep(1)

    # ---- 5. 检查替换结果 ----
    print("\n[5] 检查文件替换结果")
    log_text = ""
    try:
        with open(log, "r", encoding="utf-8", errors="replace") as f:
            log_text = f.read()
    except Exception:
        pass
    # 日志是**追加**的，历史记录会一直在。只看本次执行之后的部分。
    if "packaged installer start" in log_text:
        log_text = log_text.rsplit("packaged installer start", 1)[-1]
    print("  --- 安装日志 ---")
    for line in log_text.strip().splitlines()[-12:]:
        print("   ", line)

    check("安装日志包含 update done", "update done" in log_text,
          "日志尾部: %r" % log_text[-300:])
    check("没有回滚", "ROLLBACK FAILED" not in log_text)
    check("exe 仍在", os.path.isfile(os.path.join(install, exe)))
    check("_internal 仍在", os.path.isdir(os.path.join(install, "_internal")))
    check("没有残留 .old",
          not os.path.exists(os.path.join(install, exe + ".old"))
          and not os.path.isdir(os.path.join(install, "_internal.old")))
    # 版本号被打进 pyz，没有独立文件可读——改用两个可靠判据：
    #   1. exe 大小与 v2 一致（说明文件确实被换掉了）
    #   2. 包内安装器出现（v1.0 没有，v1.1 才有）
    new_exe_size = os.path.getsize(os.path.join(install, exe))
    v2_exe_size = os.path.getsize(os.path.join(v2_dir, "KaomojiAssistant.exe"))
    check("exe 已替换为 v1.1（大小与 v2 一致）",
          new_exe_size == v2_exe_size,
          "install=%d v2=%d" % (new_exe_size, v2_exe_size))
    check("新包带安装器已就位",
          os.path.isfile(os.path.join(install, "_installer.bat")))

    # ---- 6. 新程序认领 + 迁移 ----
    print("\n[6] v1.1 认领交接并迁移数据")
    handoff.update_phase(handoff.PHASE_LAUNCHED)
    adopt = handoff.adopt(current_version="1.1", current_schema=SV.CURRENT_SCHEMA)
    check("认领成功", adopt["is_adoption"] is True, adopt.get("note", ""))
    check("判定需要迁移", adopt["needs_migration"] is True)

    result = migration.migrate(data)
    print("  迁移结果:", result.get("message"))
    check("迁移成功", result["ok"] is True, result.get("message", ""))
    check("跑过 1 步", len(result["ran"]) == 1, str(result["ran"]))
    check("生成备份", bool(result["backup"]))

    # ---- 7. 数据正确性 ----
    print("\n[7] 检查迁移后的数据")
    with open(os.path.join(data, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    prof = cfg.get("theme_profile") or {}
    check("theme_mode 保留", prof.get("theme_mode") == "dark",
          repr(prof.get("theme_mode")))
    check("theme_preset 保留", prof.get("theme_preset") == "midnight",
          repr(prof.get("theme_preset")))
    check("panel_alpha 保留", abs(float(prof.get("panel_alpha", 0)) - 0.66) < 1e-6,
          repr(prof.get("panel_alpha")))
    check("material_type 保留", prof.get("material_type") == "frosted",
          repr(prof.get("material_type")))
    check("material_strength 保留", int(prof.get("material_strength", 0)) == 71,
          repr(prof.get("material_strength")))
    check("accent_custom 保留", prof.get("accent_custom") == "#abcdef",
          repr(prof.get("accent_custom")))
    ovr = (cfg.get("surface_overrides") or {}).get("picker") or {}
    check("候选条覆盖层生成", ovr.get("material_type") == "fog", repr(ovr))
    # picker_use_own_image=True 会触发覆盖层生成，但 material_enabled
    # 只在 picker_material_enabled 为真时写入（样例数据没设它）。
    # 这里只断言"覆盖层确实来自 picker 旧键"。
    check("候选条覆盖层来自 picker 旧键", bool(ovr), repr(ovr))
    check("无关键 hotkey 未变", cfg.get("hotkey") == "<ctrl>+<alt>+j",
          repr(cfg.get("hotkey")))
    check("无关键 max_recent 未变", cfg.get("max_recent") == 55,
          repr(cfg.get("max_recent")))
    check("schema 已写为 %d" % SV.CURRENT_SCHEMA,
          migration.read_schema(data) == SV.CURRENT_SCHEMA,
          repr(migration.read_schema(data)))

    # 其他文件没被动
    check("user_kaomoji 还在",
          os.path.isfile(os.path.join(data, "user_kaomoji.json")))
    check("user_state 还在",
          os.path.isfile(os.path.join(data, "user_state.json")))

    # ---- 8. 第二次启动不应再迁移 ----
    print("\n[8] 二次启动（不应重复迁移）")
    again = migration.migrate(data)
    check("二次启动无需迁移", again["ran"] == [], str(again["ran"]))
    check("二次启动仍然成功", again["ok"] is True)

    handoff.finish("验证完成")
    check("交接已标记完成",
          handoff.read().get("phase") == handoff.PHASE_ADOPTED)

    # ---- 汇总 ----
    print("\n" + "=" * 66)
    print("通过 %d / %d" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
    print("=" * 66)
    print("工作目录保留在:", work)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
