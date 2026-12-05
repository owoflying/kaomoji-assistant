"""模拟：从「自动更新首次可用的版本」升级到当前版本。

## 这条路径的特殊性

自动更新是 2026-11-10（b718568）上线的。那个版本的 config.json
**只有平铺键**：

    theme / panel_alpha / opacity / input_method / max_recent ...

完全没有 `theme_profile` / `surface_overrides` —— 主题包系统
（f5c749a，2026-11-26）是之后才引入的。

所以"从自动更新首次加入的版本升到现在"意味着：
**它要跨越主题包引入这个结构性变更**。

这条路径必须验证：
    1. 老配置能被识别为 schema 1
    2. 迁移能把平铺键全部搬进主题包
    3. 用户改过的外观值不丢
    4. 不认识的键（opacity 等）不被破坏
"""
import json
import os
import sys
import tempfile

# 脚本在 tools/ 下，项目根是上一级
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import migration as MG  # noqa: E402
from core import schema_version as SV  # noqa: E402
from core import theme_profile as TP  # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    mark = "OK  " if cond else "FAIL"
    print("  %s %s%s" % (mark, name, ("  <- " + detail) if detail and not cond else ""))


#: 完全按 b718568 时代的 DEFAULT_CONFIG + 用户改动构造
LEGACY_V1_CFG = {
    # 非外观键（那时候就有）
    "hotkey": "<ctrl>+<alt>+p",
    "opacity": 0.85,
    "input_method": "clipboard",
    "max_recent": 40,
    "auto_popup": False,
    "page_size": 2,
    "autostart": True,
    "auto_hide_on_blur": False,
    "developer_mode": False,
    "use_uia_elevation": False,
    "use_test_features": False,
    "auto_update": True,
    "plugins_enabled": {"example_kaomoji": True},
    # 外观键（那时候只有这些，且是平铺的）
    "theme": "dark",
    "panel_alpha": 0.71,
}


def main():
    work = tempfile.mkdtemp(prefix="legacycheck_")
    data = os.path.join(work, "KaomojiAssistant")
    os.makedirs(data)

    print("=" * 70)
    print("模拟：自动更新首个版本(b718568) → 当前版本")
    print("=" * 70)

    # ---- 1. 造老数据 ----
    print("\n[1] 写入 b718568 时代的 config.json（无 theme_profile）")
    with open(os.path.join(data, "config.json"), "w", encoding="utf-8") as f:
        json.dump(LEGACY_V1_CFG, f, ensure_ascii=False, indent=2)
    with open(os.path.join(data, "user_state.json"), "w", encoding="utf-8") as f:
        json.dump({"recent": ["(｡･ω･｡)"], "favorites": []}, f)
    with open(os.path.join(data, "user_kaomoji.json"), "w", encoding="utf-8") as f:
        json.dump({"groups": []}, f)

    check("没有 theme_profile", "theme_profile" not in LEGACY_V1_CFG)
    check("没有 data_schema.txt",
          not os.path.isfile(os.path.join(data, "data_schema.txt")))

    # ---- 2. 识别 ----
    print("\n[2] 当前程序能否识别它是旧格式")
    detected = MG.detect_schema(data)
    check("识别为 schema 1", detected == 1, "实际 %r" % detected)
    p = MG.plan(data)
    check("迁移计划可执行", p["ok"] is True, p.get("reason", ""))
    check("计划里有一步骤", len(p["steps"]) == 1, str(p["steps"]))
    check("没有链路缺口", p["missing"] == [], str(p["missing"]))
    check("迁移脚本都在", p["unavailable"] == [], str(p["unavailable"]))

    # ---- 3. 迁移 ----
    print("\n[3] 执行迁移")
    r = MG.migrate(data)
    print("  结果:", r.get("message"))
    check("迁移成功", r["ok"] is True, r.get("message", ""))
    check("有备份", bool(r["backup"]))

    # ---- 4. 数据正确性 ----
    print("\n[4] 检查迁移后的 config.json")
    with open(os.path.join(data, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    prof = cfg.get("theme_profile") or {}

    check("主题包已生成", bool(prof))
    check("明暗保留（dark）", prof.get("theme_mode") == "dark",
          repr(prof.get("theme_mode")))
    check("不透明度保留（0.71）",
          abs(float(prof.get("panel_alpha", 0)) - 0.71) < 1e-6,
          repr(prof.get("panel_alpha")))

    # 非外观键必须原样
    for key, want in (
            ("hotkey", "<ctrl>+<alt>+p"),
            ("input_method", "clipboard"),
            ("max_recent", 40),
            ("page_size", 2),
            ("auto_popup", False),
            ("autostart", True),
            ("auto_hide_on_blur", False),
            ("auto_update", True),
            ("opacity", 0.85)):
        got = cfg.get(key)
        ok = (got == want) or (
            isinstance(want, (int, float)) and not isinstance(want, bool)
            and isinstance(got, (int, float)) and abs(float(got) - float(want)) < 1e-9)
        check("无关键 %-16s 保持 %r" % (key, want), ok, "实际 %r" % (got,))

    check("插件启用状态保留",
          (cfg.get("plugins_enabled") or {}).get("example_kaomoji") is True,
          repr(cfg.get("plugins_enabled")))

    # ---- 5. 程序能否正确读出来 ----
    print("\n[5] 用当前代码读取（模拟真实启动）")
    resolved = TP.get_profile(cfg)
    check("读到 dark", resolved.get("theme_mode") == "dark",
          repr(resolved.get("theme_mode")))
    check("读到 0.71",
          abs(float(resolved.get("panel_alpha", 0)) - 0.71) < 1e-6,
          repr(resolved.get("panel_alpha")))
    main_p = TP.resolve(cfg, "main")
    check("主窗口生效参数正确", main_p.get("theme_mode") == "dark",
          repr(main_p.get("theme_mode")))

    # ---- 6. 二次启动 ----
    print("\n[6] 二次启动不应重复迁移")
    again = MG.migrate(data)
    check("无重复迁移", again["ran"] == [], str(again["ran"]))
    check("schema 稳定", MG.read_schema(data) == SV.CURRENT_SCHEMA,
          repr(MG.read_schema(data)))

    # ---- 7. 极端：连 theme 都没有的空配置 ----
    print("\n[7] 极端情况：只有 default 的老配置（无外观改动）")
    data2 = os.path.join(work, "empty_legacy")
    os.makedirs(data2)
    with open(os.path.join(data2, "config.json"), "w", encoding="utf-8") as f:
        json.dump({"hotkey": "<ctrl>+<shift>+k"}, f)
    r2 = MG.migrate(data2)
    check("空配置也能迁移", r2["ok"] is True, r2.get("message", ""))
    with open(os.path.join(data2, "config.json"), encoding="utf-8") as f:
        cfg2 = json.load(f)
    check("得到默认主题包", bool(cfg2.get("theme_profile")))
    check("默认 light",
          (cfg2.get("theme_profile") or {}).get("theme_mode") == "light",
          repr((cfg2.get("theme_profile") or {}).get("theme_mode")))

    print("\n" + "=" * 70)
    print("通过 %d / %d" % (len(PASS), len(PASS) + len(FAIL)))
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
    print("工作目录:", work)
    print("=" * 70)
    return 0 if not FAIL else 1


if __name__ == "__main__":
    sys.exit(main())
