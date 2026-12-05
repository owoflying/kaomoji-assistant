"""迁移器示例：schema 1 → 2（外观平铺键 → 主题包）。

## 迁移器约定

每个迁移器是一个**独立可执行脚本**，由 `core/migration.py` 以子进程调用：

    python migrators/<模块名>.py <数据目录>

要求：

    1. **必须幂等**：跑两次结果完全一样。中途崩溃后重跑是正常情况。
    2. **只改自己负责的东西**：不碰无关文件，避免一步失败连带毁掉其它数据。
    3. **最后一行输出 JSON**：`{"ok": true, "message": "..."}`，
       主程序解析它判断成功与否。前面的行可以是给人看的日志。
    4. **不 import 主程序的业务模块**：那些模块会演进、会删除。
       迁移器应该是一份**冻结的历史**，只依赖标准库。
    5. **失败要抛非零退出码**，让主程序能识别并回滚。

## 为什么这个文件长得"啰嗦"

它刻意不 import `core.theme_profile`——那是**当前版本**的模块，
将来它的字段表会变。迁移器必须只认"当时那个格式"，
所以这里把 schema 1 的键名和 schema 2 的结构**硬编码**。
这不是重复代码，而是时间胶囊。
"""
import json
import os
import sys

#: 强制 stdin/stdout 用 UTF-8。
#:
#: ⚠ 不设的话，中文 Windows 下管道里的 stdout 编码是 GBK（cp936），
#: 而 JSON 用 ensure_ascii=False 输出的是 UTF-8 中文 → 父进程解码直接崩：
#:
#:     UnicodeDecodeError: 'gbk' codec can't decode byte 0xa7
#:
#: 父进程已经显式用 utf-8 解码，这里把子进程的输出也钉死，两头一致。
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

#: schema 1 里的平铺键 → schema 2 主题包字段
#:
#: ⚠ 这张表是**历史快照**，不要跟着 core 的字段表更新。
_FLAT_TO_PROFILE = {
    "theme_mode": "theme_mode",
    "theme": "theme_mode",          # 更老的键，优先级低于 theme_mode
    "theme_preset": "theme_preset",
    "accent_mode": "accent_mode",
    "accent_custom": "accent_custom",
    "panel_alpha": "panel_alpha",
    "material_enabled": "material_enabled",
    "material_type": "material_type",
    "material_strength": "material_strength",
    "material_saturate": "material_saturate",
    "material_brightness": "material_brightness",
    "material_dim": "material_dim",
    "material_image_opacity": "image_opacity",
}

#: schema 2 主题包的默认值（历史快照，不从当前代码取）
_PROFILE_DEFAULTS = {
    "theme_mode": "light",
    "theme_preset": "classic",
    "accent_mode": "preset",
    "accent_custom": "#0067c0",
    "panel_alpha": 0.92,
    "material_enabled": False,
    "material_type": "none",
    "material_strength": 55,
    "material_saturate": 18,
    "material_brightness": 104,
    "material_dim": 0,
    "image_opacity": 100,
    "crop_x": 0.0,
    "crop_y": 0.0,
    "crop_w": 0.0,
    "crop_h": 0.0,
}

#: schema 1 的候选条平铺键 → 主题包字段（进 picker 覆盖层）
_PICKER_KEYS = {
    "picker_material_type": "material_type",
    "picker_material_strength": "material_strength",
    "picker_image_opacity": "image_opacity",
    "picker_crop_x": "crop_x",
    "picker_crop_y": "crop_y",
    "picker_crop_w": "crop_w",
    "picker_crop_h": "crop_h",
}

#: 这些平铺键在 schema 1 里**总是存在**（出厂默认就写死了），
#: 值等于它们说明用户没改过，不该据此生成覆盖层。
_PICKER_LEGACY_DEFAULTS = {
    "picker_material_type": "none",
    "picker_material_strength": 55,
    "picker_image_opacity": 100,
    "picker_crop_x": 0.0,
    "picker_crop_y": 0.0,
    "picker_crop_w": 0.0,
    "picker_crop_h": 0.0,
}


def migrate_config(path):
    """把一份 schema 1 的 config.json 就地升级到 schema 2。

    :return: 改动说明字符串
    """
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError("config.json 顶层不是对象，拒绝迁移")

    # 幂等：已经有主题包且非空 → 认为迁移过了
    existing = cfg.get("theme_profile")
    if isinstance(existing, dict) and existing:
        return "已存在主题包，跳过"

    profile = dict(_PROFILE_DEFAULTS)
    for flat, field in _FLAT_TO_PROFILE.items():
        if flat in cfg and cfg[flat] is not None:
            value = cfg[flat]
            # theme 是更老的键，只在 theme_mode 缺失时用它
            if flat == "theme" and cfg.get("theme_mode") is not None:
                continue
            profile[field] = value

    cfg["theme_profile"] = profile

    # 候选条旧键 → picker 覆盖层（只收"用户确实改过"的项）
    picker = {}
    for flat, field in _PICKER_KEYS.items():
        if flat not in cfg:
            continue
        if cfg[flat] == _PICKER_LEGACY_DEFAULTS.get(flat):
            continue
        picker[field] = cfg[flat]
    if cfg.get("picker_material_enabled"):
        picker["material_enabled"] = True
    if cfg.get("picker_use_own_image") or picker:
        cfg.setdefault("surface_overrides", {})["picker"] = picker
    elif "surface_overrides" not in cfg:
        cfg["surface_overrides"] = {}

    # 原子写回
    tmp = path + ".migrating"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return "已把平铺外观键收进 theme_profile（%d 项）" % len(_FLAT_TO_PROFILE)


def main(argv):
    if len(argv) < 2:
        print(json.dumps({"ok": False, "message": "缺少数据目录参数"}))
        return 2
    data_dir = argv[1]
    cfg_path = os.path.join(data_dir, "config.json")

    if not os.path.isfile(cfg_path):
        # 没有配置文件 = 全新安装，无需迁移
        print(json.dumps({"ok": True, "message": "无 config.json，跳过"}))
        return 0

    try:
        note = migrate_config(cfg_path)
    except Exception as e:
        print(json.dumps({"ok": False, "message": "迁移失败：%r" % (e,)}))
        return 1

    print(json.dumps({"ok": True, "message": note}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
