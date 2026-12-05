"""动画出错的统一防御：目标被销毁时不要启动 / 不要继续。

## 这个模块解决什么问题

控制台会定期刷出这条：

    QPropertyAnimation::updateState (opacity):
    Changing state of an animation without target

它的成因很具体：**动画对象活着，但它要驱动的 effect 已经被 Qt 删掉了**。

典型场景（本项目真实发生过）：

    eff = QGraphicsOpacityEffect(w)
    w.setGraphicsEffect(eff)          # 控件接管 effect
    a = QPropertyAnimation(eff, b"opacity")
    anims.append(a)                    # 调用方只 hold 住了**动画**
    QTimer.singleShot(70, a.start)     # 延迟到点才启动

    # ← 在这 70ms 内，如果窗口被关掉 / 换主题 / 切页，
    #   w.setGraphicsEffect(None) 会让 Qt delete 那个 effect，
    #   动画的 targetObject() 静默变成 None
    # ← 定时器到点，a.start() 照常执行 → 刷出警告，动画永远不会跑

后果分两层：

1. 表面：控制台噪音；若开了严格模式还可能被当异常
2. 实际：**那一块内容永远停在 opacity=0**（因为动画没跑），
   表现为"页面打开是空的 / 某块内容不见了"——
   这正是 `page_reveal` 里要写一段"2 秒后兜底摘 effect"的原因

## 做法

启动前检查 `targetObject()` 是否还活着，不活就不启。同时提供一个
`guard(anim)` 生成器式的保护，用于已经启动、但可能在运行中失去目标的动画。

## 为什么不直接用 try/except 包住 start()

`start()` 本身**不会抛异常**——Qt 只是在内部打印一条警告然后返回。
所以 try/except 完全无效，必须显式检查。

## 为什么不用 `shiboken6.isValid()`

`targetObject()` 对已删除的 C++ 对象返回 None（而不是一个悬垂包装器），
所以判 `is None` 就够了。用 shiboken 反而要处理它自己抛 RuntimeError 的情况。
"""
from PySide6.QtCore import QAbstractAnimation


def target_alive(anim):
    """动画的目标对象是否还活着。

    :return: bool。`anim` 为空、或目标已被销毁时返回 False。

    ## 判据为什么是 `is None`

    `QPropertyAnimation.targetObject()` 的返回值：

        Qt 对象还活着  → 返回 Python 包装器
        Qt 对象已删除  → 返回 **None**（Qt 自己把指针清空了）

    所以不需要 shiboken6.isValid()。实测：给控件 `setGraphicsEffect(None)`
    之后，指向那个 effect 的动画立刻 `targetObject() is None`。
    """
    if anim is None:
        return False
    try:
        return anim.targetObject() is not None
    except RuntimeError:
        # 动画自己已经被删了
        return False


def safe_start(anim):
    """启动动画；目标已失效时静默跳过。

    :return: 是否真的启动了

    ⚠ 这里的"跳过"不是吞异常——`start()` 根本不抛异常。我们是在**避免**
    那条 Qt 警告，并如实告诉调用方"这次没跑起来"，方便上层做兜底
    （比如直接把 effect 摘掉，让内容以最终态显示）。
    """
    if not target_alive(anim):
        return False
    try:
        if anim.state() != QAbstractAnimation.State.Stopped:
            return False        # 已经在跑，重复 start 会重置进度
        anim.start()
        return True
    except RuntimeError:
        return False


def stop_safely(anim):
    """停止动画；动画或目标已失效时不报错。"""
    if anim is None:
        return
    try:
        anim.stop()
    except RuntimeError:
        pass


def deferred_start(anim, delay_ms, on_skipped=None):
    """延迟启动，且到点时重新检查目标是否还活着。

    ## 为什么必须重新检查

    延迟期间是最危险的一段：调用方通常只 hold 了动画，而 effect 归控件所有。
    窗口在这几十毫秒内被销毁时，唯一还能做事的时机就是**到点那一刻**。

    :param on_skipped: 目标已失效时的回调（通常用来摘掉残留的 effect，
                       让内容以最终态显示）
    :return: `QTimer` 对象（由 Qt 持有，调用方一般不用管）。

    ## ⚠ 这里**不**返回"是否启动成功"

    延迟启动是异步的，函数返回时动画根本还没开始。
    早先的签名返回 `bool(started)`，但 `QTimer.singleShot` 本身返回 None，
    结果恒为 None——一个看起来像状态、实际毫无意义的返回值。

    要判断"到底跑没跑"，请看 `on_skipped` 是否被调用，
    或者自己 `QTimer` 之后检查 `anim.state()`。
    """
    from PySide6.QtCore import QTimer

    def _fire():
        if safe_start(anim):
            return
        if callable(on_skipped):
            try:
                on_skipped()
            except Exception:
                pass

    timer = QTimer()
    timer.setSingleShot(True)
    timer.timeout.connect(_fire)

    def _release():
        _PENDING.discard(timer)

    timer.timeout.connect(_release)
    # 触发前必须有人强引用它，否则 Python GC 会把它回收掉，
    # 定时器永远不触发（且不报错）。见 _PENDING 的说明。
    _PENDING.add(timer)
    timer.start(int(max(0, delay_ms)))
    return timer


#: 正在等待触发的延迟启动定时器。
#:
#: ⚠ 必须有这个强引用：`QTimer()` 在 Python 侧没有父对象时，
#: 局部变量一退出就被 GC，定时器**永远不会触发**——表现为
#: "动画完全没反应"，而且不报任何错。这是 PySide 的一个经典坑。
_PENDING = set()
