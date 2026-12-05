"""动画目标失效的防御：不许刷 "without target"，也不许让内容消失。

## 这条警告为什么值得写测试

控制台会刷：

    QPropertyAnimation::updateState (opacity):
    Changing state of an animation without target

它不是无害噪音——背后是**两个真实问题**：

1. 噪音：用户/开发者每次开关窗口都可能看到，淹没真正的错误
2. **内容消失**：effect 初始 opacity 是 0.0，动画跑不起来就永远停在 0，
   表现为"某块内容不见了"

成因：延迟启动（`QTimer.singleShot(delay, anim.start)`）期间，
控件被打包销毁 → Qt delete 掉它的 effect → 动画的 targetObject() 变 None
→ 定时器到点 `start()` 照样执行。

本项目里欢迎页的错峰延迟最长到 440ms，窗口关得快的用户必然撞上。
"""
import pytest
from PySide6.QtCore import QPropertyAnimation
from PySide6.QtWidgets import (
    QGraphicsOpacityEffect, QLabel, QVBoxLayout, QWidget,
)


@pytest.fixture
def anim_msgs(qapp):
    """捕获 Qt 的 QPropertyAnimation 警告。

    ⚠ 必须显式 `qInstallMessageHandler` 而非 pytest 的 `caplog`：
    这是 Qt 的 C++ 侧消息，不走 Python logging。
    测试结束要还原，否则会影响后续用例的输出。
    """
    from PySide6.QtCore import qInstallMessageHandler as _install

    captured = []

    def _handler(mode, ctx, msg):
        if "QPropertyAnimation" in msg:
            captured.append(msg)

    _install(_handler)
    yield captured
    _install(None)


def _pump(app, ms):
    """跑一段事件循环。"""
    import time

    end = time.time() + ms / 1000.0
    while time.time() < end:
        app.processEvents()
        time.sleep(0.004)


class _Item:
    """一个带 opacity effect 的控件 + 指向该 effect 的动画。

    ## 为什么包成对象而不是返回裸控件

    控件的父级是内部 holder。如果 holder 随函数返回被 GC，
    控件和它的 effect 会一起被销毁——测试还没开始跑就"目标已死"了。
    包成对象并由测试函数持有，生命周期才可控。
    """

    def __init__(self, effect_opacity=0.0, duration=200):
        self.host = QWidget()
        lay = QVBoxLayout(self.host)
        self.widget = QLabel("x")
        lay.addWidget(self.widget)
        self.effect = QGraphicsOpacityEffect(self.widget)
        self.effect.setOpacity(effect_opacity)
        self.widget.setGraphicsEffect(self.effect)
        self.anim = QPropertyAnimation(self.effect, b"opacity")
        self.anim.setDuration(duration)
        self.anim.setStartValue(0.0)
        self.anim.setEndValue(1.0)

    def kill_target(self):
        """模拟窗口关闭：摘掉 effect（Qt 会 delete 它）。"""
        self.widget.setGraphicsEffect(None)


# ---------------------------------------------------------------- 判据
def test_target_alive_detects_destroyed_effect():
    """effect 被 setGraphicsEffect(None) 之后，动画目标立刻变成 None。

    这是所有问题的源头，也是 anim_guard 唯一依赖的判据。
    """
    from ui.anim_guard import target_alive

    item = _Item()
    assert target_alive(item.anim) is True

    item.kill_target()             # Qt 会 delete 那个 effect
    assert target_alive(item.anim) is False, (
        "摘掉 effect 后动画的 targetObject 应该是 None——"
        "如果不是，说明 Qt 版本行为变了，anim_guard 的判据要重新确认")


def test_safe_start_skips_dead_target():
    """目标已失效时 safe_start 返回 False，且不启动。"""
    from ui.anim_guard import safe_start

    item = _Item()
    item.kill_target()
    assert safe_start(item.anim) is False


# ---------------------------------------------------------------- 核心回归
def test_deferred_start_does_not_warn_when_target_dies(qapp, anim_msgs):
    """**核心回归**：延迟启动期间目标被销毁，到点不许刷警告。

    这就是用户实际遇到的那条报错的复现路径。
    """
    from ui.anim_guard import deferred_start

    item = _Item()
    skipped = []
    deferred_start(item.anim, 50, on_skipped=lambda: skipped.append(1))

    # 在定时器到点之前销毁目标（模拟用户关窗口）
    item.kill_target()
    _pump(qapp, 300)

    assert anim_msgs == [], (
        "到点启动了一个没有 target 的动画：\n  " + "\n  ".join(anim_msgs))
    assert skipped, "目标失效时必须调用 on_skipped 做兜底"


def test_deferred_start_runs_normally(qapp, anim_msgs):
    """正常情况（目标还活着）要照常启动，不被误伤。"""
    from ui.anim_guard import deferred_start

    item = _Item()
    skipped = []
    deferred_start(item.anim, 10, on_skipped=lambda: skipped.append(1))
    _pump(qapp, 400)

    assert anim_msgs == []
    assert skipped == [], "目标健在时不该走 on_skipped 分支"
    # 动画跑完后 opacity 应该到 1.0
    assert item.effect.opacity() == pytest.approx(1.0, abs=0.05), (
        "动画没跑起来。deferred_start 里的 QTimer 必须有强引用，"
        "否则会被 GC 回收、永远不触发（PySide 经典坑）")


# ---------------------------------------------------------------- 业务层
def test_stagger_reveal_no_warning_when_widgets_vanish(qapp, anim_msgs):
    """stagger_reveal 在控件提前消失时不刷警告。"""
    from ui.reveal_anim import stagger_reveal

    host = QWidget()
    lay = QVBoxLayout(host)
    labels = [QLabel("z%d" % i) for i in range(4)]
    for lb in labels:
        lay.addWidget(lb)

    stagger_reveal(labels, delay_step=40, duration=150)
    _pump(qapp, 20)
    for lb in labels:
        lb.setGraphicsEffect(None)     # 模拟窗口关闭
    _pump(qapp, 500)

    assert anim_msgs == [], "\n".join(anim_msgs)


def test_stagger_reveal_reaches_full_opacity(qapp, anim_msgs):
    """正常路径下每块最终必须是**完全不透明**的。

    ## 为什么专门测"最终不透明"

    effect 的初始值就是 0.0。任何一条路径（动画没启动 / 中途被打断）
    只要没把 opacity 拉回 1，那块内容就是**看不见的**。
    用户在欢迎页看到的会是"有个空洞"，比报错还难查。
    """
    from ui.reveal_anim import stagger_reveal

    host = QWidget()
    lay = QVBoxLayout(host)
    labels = [QLabel("n%d" % i) for i in range(3)]
    for lb in labels:
        lay.addWidget(lb)

    stagger_reveal(labels, delay_step=20, duration=120)
    _pump(qapp, 600)

    for i, lb in enumerate(labels):
        eff = lb.graphicsEffect()
        assert eff is not None, "第 %d 块的 effect 被意外摘掉了" % i
        assert eff.opacity() == pytest.approx(1.0, abs=0.05), (
            "第 %d 块最终 opacity = %r，内容会看不见"
            % (i, eff.opacity()))


def test_welcome_reveal_uses_guard():
    """欢迎页的延迟浮现必须走 anim_guard，不能再用裸 singleShot。

    这条是**结构守卫**：只看源码里是否还残留
    `QTimer.singleShot(..., a.start)` 这种写法。
    没有它的话，以后有人"顺手简化"回去，那批警告会静悄悄地回来
    ——而且只在窗口关得快时才出现，很难复现。
    """
    import io
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "ui", "welcome_dialog.py")
    with io.open(path, encoding="utf-8") as f:
        src = f.read()

    assert "deferred_start" in src, (
        "欢迎页的错峰浮现没走 anim_guard.deferred_start，"
        "延迟启动期间目标失效会刷 without target 警告")
