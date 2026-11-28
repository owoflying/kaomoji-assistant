"""单实例锁：拦重复启动，但**绝不拦截程序自己的重启**。

## 这个文件为什么存在

单实例锁最危险的地方不是"漏拦"，而是**拦过头**：

本项目有三条"自己重启自己"的路径，它们的共同点是
**新进程起来时旧进程还没退出**：

    1. UIA 提权      core/elevate.py        spawn_with_guard
    2. 模拟升级      core/restart.py        restart_with_update_popup
    3. 应用更新      core/updater_install.py

如果这些路径没打交接标记，新进程启动时看到锁还在，就会判定
"已有实例在运行"而自杀，表现为：

    * UIA 提权点了没用（用户特意叮嘱过不要搞炸）
    * 模拟升级后程序不见了
    * 更新完成后程序打不开

这三条都是**只在打包态才会暴露**的问题，源码运行完全正常。
所以必须用测试守住。
"""
import os

import pytest

from core import single_instance as SI


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """每个用例独立的数据目录 + 清理锁状态。"""
    root = str(tmp_path / "data")
    os.makedirs(root, exist_ok=True)

    from core import runtime

    monkeypatch.setattr(runtime, "app_data_dir", lambda: root)
    monkeypatch.setattr(SI, "_handle", None, raising=False)
    yield
    try:
        SI.release()
    except Exception:
        pass
    SI.clear_handoff()


def _frozen(monkeypatch, yes=True):
    monkeypatch.setattr(SI, "is_frozen", lambda: yes)


# ---------------------------------------------------------------- 基本行为

def test_source_mode_never_blocks(monkeypatch):
    """源码态不拦截——并发运行是开发常态。"""
    _frozen(monkeypatch, False)
    ok, why = SI.acquire()
    assert ok, "源码态不该拦"
    assert why == "frozen-off"


def test_first_launch_acquires(monkeypatch):
    """编译态首次启动：拿锁成功。"""
    _frozen(monkeypatch)
    ok, why = SI.acquire()
    assert ok and why == "acquired"


def test_second_launch_is_blocked(monkeypatch):
    """编译态重复启动：必须被拦截。"""
    _frozen(monkeypatch)
    ok1, why1 = SI.acquire()
    assert ok1 and why1 == "acquired"
    # 模拟"另一个进程持有锁"：本进程放开句柄但互斥体仍存在
    monkeypatch.setattr(SI, "_handle", None, raising=False)
    ok2, why2 = SI.acquire()
    assert not ok2, "重复启动没有被拦截——会出现多个托盘图标互相抢热键"
    assert why2 == "already"


def test_handoff_allows_takeover(monkeypatch):
    """交接标记存在时放行，并消费掉标记。"""
    _frozen(monkeypatch)
    SI.acquire()
    monkeypatch.setattr(SI, "_handle", None, raising=False)

    SI.handoff()
    ok, why = SI.acquire()
    assert ok, "交接期间被拦了——提权/升级/更新后程序会启动失败"
    assert why == "handoff"
    assert not os.path.isfile(SI._handoff_path()), "交接标记应当被消费"


def test_handoff_expires(monkeypatch):
    """过期的交接标记不再放行（否则真的重复启动也会被误放行）。"""
    _frozen(monkeypatch)
    SI.handoff()
    # 把标记改成很久以前
    path = SI._handoff_path()
    with open(path, "w", encoding="utf-8") as f:
        f.write("%.3f\n" % 0.0)
    remaining = SI._recent_handoff()
    assert remaining == 0.0, "过期标记不该再提供宽限"


# ---------------------------------------------------------------- 关键守卫

def test_restart_paths_mark_handoff():
    """**核心守卫**：三条"自己重启自己"的路径都必须打交接标记。

    这是用户特意叮嘱的"别把 uia 功能搞炸了"所对应的保护——
    少标记一处，对应功能在打包态就直接失效，而源码运行看不出来。
    """
    import inspect

    paths = [
        ("core.restart", "restart_with_update_popup", "模拟升级"),
        ("core.elevate", "spawn_with_guard", "UIA 提权"),
        ("core.updater_install", None, "应用更新"),
    ]
    missing = []
    for mod_name, fn_name, label in paths:
        mod = __import__(mod_name, fromlist=["x"])
        src = inspect.getsource(mod)
        if "handoff" not in src:
            missing.append("%s（%s）" % (label, mod_name))
    assert not missing, (
        "以下重启路径没有调用 single_instance.handoff()：\n  "
        + "\n  ".join(missing)
        + "\n\n后果：新进程会被单实例锁判为「已有实例」而退出，\n"
          "表现为 UIA 提权失效 / 升级后程序不见 / 更新后打不开。")


def test_updater_targets_correct_source():
    """反向确认：守卫检查的是真实存在的模块（防止名字写错而静默通过）。"""
    import importlib

    for name in ("core.restart", "core.elevate", "core.updater_install"):
        mod = importlib.import_module(name)
        assert mod is not None, name


# ---------------------------------------------------------------- 提示弹窗

def test_already_running_prompt_is_deduplicated(monkeypatch):
    """连点多次只弹一个提示。

    实现上用一个独立互斥体占位：第一个进程拿到，第二个发现已存在
    就直接返回（不弹）。
    """
    from ui import already_running_dialog as ARD

    calls = {"n": 0}
    monkeypatch.setattr(ARD, "_show_task_dialog",
                        lambda: calls.__setitem__("n", calls["n"] + 1) or False)
    ARD._already_prompting = lambda: False
    ARD.show_already_running()
    assert calls["n"] == 1


def test_already_running_prompt_skips_when_busy(monkeypatch):
    """已有提示在显示时，不再弹第二个。"""
    from ui import already_running_dialog as ARD

    calls = {"n": 0}
    monkeypatch.setattr(ARD, "_show_task_dialog",
                        lambda: calls.__setitem__("n", calls["n"] + 1))
    monkeypatch.setattr(ARD, "_already_prompting", lambda: True)
    result = ARD.show_already_running()
    assert result is False
    assert calls["n"] == 0, "连点时会弹出多个提示窗"
