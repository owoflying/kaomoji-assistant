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
