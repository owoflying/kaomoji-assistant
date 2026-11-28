"""调用契约：调用方与被调用方的签名必须对得上。

## 为什么单独一个测试文件

这个项目里有一类报错**反复出现、却一直没被修**：

    [warn] (app) 欢迎页展示失败：
           TypeError("maybe_show() got an unexpected keyword argument 'parent'")

日志里刷了好几次，但因为它被 `try/except` 包着、只是不弹欢迎页，
所以每次都被当成"小问题"忽略过去。实际上**欢迎页从来没弹出来过**。

这类问题的共同特征：

    * 源码里看不出来（Python 不做静态签名检查）
    * 被 try 包住 → 不崩，只留一行 warn
    * 只有真正执行到那一行才会发现

所以这里用**反射**静态检查：把跨模块调用的关键字参数和对方签名
对一遍，对不上就红。
"""
import inspect
import io
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


def _read(rel):
    with io.open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def _accepts(func, names):
    """`func` 是否能接受全部这些关键字参数。"""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return True          # 拿不到签名就不判定（内置/C 函数）
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD
           for p in params.values()):
        return True          # **kwargs 能吃下一切
    for n in names:
        if n not in params:
            return False
    return True


def test_welcome_maybe_show_accepts_parent():
    """**回归**：`WelcomeDialog.maybe_show` 必须接受 `parent`。

    `AppRuntime._maybe_show_welcome()` 一直传 `parent=self.unified`，
    而函数签名里没有这个参数 → 每次启动都抛 TypeError →
    被上层 try 吞掉，只留一行 warn → **欢迎页从未弹出**。
    """
    from ui.welcome_dialog import WelcomeDialog, maybe_show

    assert _accepts(maybe_show, ["theme_name", "config", "force", "parent"]), (
        "maybe_show 缺少参数——调用方传 parent 会抛 TypeError，"
        "而异常被 try 吞掉，表现为欢迎页永远不弹。")
    # 类上的静态转发也要能接住
    assert _accepts(WelcomeDialog.maybe_show,
                    ["theme_name", "config", "force", "parent"])


def test_app_runtime_welcome_call_matches_signature():
    """调用点传的关键字参数必须都在签名里。

    直接扫描 `app_runtime.py` 里对 `maybe_show` 的调用，把它传的
    关键字和真实签名对一遍——比只测函数本身更贴近"会不会真炸"。
    """
    import re

    from ui.welcome_dialog import maybe_show

    src = _read("app_runtime.py")
    # 抓 WelcomeDialog.maybe_show( ... ) 里的关键字参数
    for m in re.finditer(r"WelcomeDialog\.maybe_show\(([^)]*)\)", src):
        args = m.group(1)
        kws = re.findall(r"(\w+)\s*=", args)
        if not kws:
            continue
        assert _accepts(maybe_show, kws), (
            "app_runtime 里调用 WelcomeDialog.maybe_show 传了参数 %r，"
            "但它的签名是 %s——会在运行时抛 TypeError。"
            % (kws, list(inspect.signature(maybe_show).parameters)))


def test_update_dialog_maybe_show_accepts_its_call_site():
    """更新提示的调用点同样要对得上。"""
    try:
        from ui.update_dialog import UpdateDialog
    except Exception:
        return                   # 环境不具备就跳过
    src = _read("app_runtime.py")
    import re

    for m in re.finditer(r"UpdateDialog\.maybe_show\(([^)]*)\)", src):
        kws = re.findall(r"(\w+)\s*=", m.group(1))
        if not kws:
            continue
        assert _accepts(UpdateDialog.maybe_show, kws), (
            "UpdateDialog.maybe_show 不接受这些参数：%r" % (kws,))


def test_try_wrapped_warnings_are_not_silenced():
    """欢迎页/更新提示的失败必须留下**能找到**的日志。

    这类功能的失败被 try 包着，如果连日志都没有，就完全隐形了。
    """
    src = _read("app_runtime.py")
    i = src.find("def _maybe_show_welcome")
    assert i > 0
    j = src.find("\n    def ", i + 10)
    body = src[i:j]
    assert "append_log" in body, (
        "_maybe_show_welcome 失败时必须写日志——否则欢迎页不弹了"
        "也完全查不出来。")


# ---------------------------------------------------------------------------
# 欢迎页的外观：`theme_name` 参数必须真的生效
# ---------------------------------------------------------------------------

import pytest  # noqa: E402


@pytest.fixture
def safe_dialog(qapp):
    """创建欢迎页并在用例结束后**干净地关闭**。

    ## 为什么需要

    欢迎页里有一堆 `QPropertyAnimation`。如果用例结束时它们还在跑，
    后续测试（尤其涉及 pynput 键盘钩子的）可能在回调里碰到半销毁的
    Qt 对象，**access violation 直接崩掉整个 pytest 进程**。

    ## 为什么不用 setParent(None) + deleteLater

    第一版那样写了，结果反而崩得更早：`setParent(None)` 会让窗口
    短暂成为**无父顶层窗口**，而 deleteLater 是异步的——在它真正
    执行前，这个窗口会被 `topLevelWidgets()` 看到，其它测试
    （尤其 `test_stray_windows`）就会把它算成"游离窗口"。

    现在只做最基本的三件事：stop 动画、hide、close。
    对象交给 Qt 自己的父子关系回收，不强行剥离。
    """
    made = []

    def _make(**kwargs):
        from ui.welcome_dialog import WelcomeDialog

        d = WelcomeDialog(**kwargs)
        made.append(d)
        return d

    yield _make

    for d in made:
        try:
            for a in getattr(d, "_anims", []) or []:
                try:
                    a.stop()
                except Exception:
                    pass
            d.hide()
            d.close()
        except Exception:
            pass
    for _ in range(2):
        qapp.processEvents()


def test_welcome_theme_name_is_used(safe_dialog):
    """**回归**：传 `theme_name="light"` 时窗口必须真的是浅色。

    ## 实测踩到的现象

    用户报"欢迎页里的深浅色切换无效"。截图里连**初始**状态都是
    整窗纯黑、文字也黑——什么都看不见。

    根因：`WelcomeDialog.__init__` 收了 `theme_name` 参数却**从未使用**，
    永远走 `surface_theme("dialog")`（读配置）。于是：

        配置是 dark + 传 theme_name="light"
        → 实际按 dark 渲染（白字）
        → 但窗口背景没跟着贴（黑底）
        → 白字黑底勉强能看，浅色模式下则是黑底黑字，完全不可读
    """
    dlg = safe_dialog(theme_name="light", version="1.0", config={})
    win_color = dlg.palette().window().color()
    # 浅色主题的窗口底色应当偏亮
    assert win_color.lightness() > 128, (
        "传 theme_name='light' 但窗口底色是暗的（%s）——"
        "说明 theme_name 没有被真正使用。" % win_color.name())


def test_welcome_theme_switch_changes_stylesheet(qapp):
    """切换外观下拉框，样式表必须真的变化。"""
    src = _read("ui/welcome_dialog.py")
    # 静态检查：下拉框必须连了换肤回调
    assert "currentIndexChanged.connect" in src, (
        "外观下拉框没有连接任何回调——选了也不会换肤。")
    assert "_apply_theme_preview" in src, (
        "缺少即时换肤的实现（_apply_theme_preview）。")


def test_welcome_has_loading_guard_before_theme_apply(safe_dialog):
    """`_loading` 必须在 `_apply_theme_preview()` 之前初始化。

    `_apply_theme_preview()` 一上来就读 `self._loading`；如果它
    早于该属性创建时被调用，会 AttributeError（构造直接失败）。
    """
    src = _read("ui/welcome_dialog.py")
    i = src.find("def __init__")
    j = src.find("\n    def ", i + 10)
    body = src[i:j]
    # 用行为验证而不是源码位置——源码里 docstring 也提到这两个名字，
    # 按字符串位置比较会被注释带偏。
    dlg = safe_dialog(theme_name="light", version="1.0", config={})
    # 能构造成功 = `_loading` 在需要它之前已经就位
    assert getattr(dlg, "_loading", None) is False, (
        "构造完成后 `_loading` 应当为 False（回填期已结束）。")
    assert "self._loading = False" in body, (
        "__init__ 里应当显式初始化 `self._loading = False`。")
