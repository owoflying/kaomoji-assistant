"""单实例交接：为"程序自己重启自己"签发一次性令牌。

## 职责边界（这一版重新划过）

    注入的入口点前置代码（launcher/inject_entry.c）  **唯一**负责互斥
    本模块（Python）                        **只**负责签发/校验交接令牌

本模块**不做任何互斥动作**——不创建互斥体、不判断"是否已有实例"。
那些全部由入口点前置代码在进程初始化阶段完成（早于 PyInstaller bootloader）。

## 为什么原来那套不行

旧实现用"交接标记文件 + 30 秒宽限期"：

    重启前写 <时间戳>
    新进程启动时若时间戳在 30 秒内 → 放行

漏洞很明显：**30 秒内任何人启动都会被放行**。用户连点、别人双击，
全被当成"自己重启"，单实例保护在这 30 秒里等于不存在。

而且旧实现里 Python 层**也**自己抢一次互斥体，与前置代码的那把冲突：

    前置代码用 CreateMutexW(..., TRUE) 拿到锁并持有
    Python 再创建同名互斥体 → 必然 ERROR_ALREADY_EXISTS
    → 分不清是"别的进程占着"还是"本进程自己占着"
    → 把程序判定成重复启动 → 弹窗 → 自杀

就是"程序自己和自己互斥"。

## 现在的做法：一次性令牌

    重启前：生成随机 token
            → 写进交接文件（DLL 可读）
            → 通过命令行参数传给新进程
    新进程：DLL 在 DllMain 里比对
            参数里的 token == 文件里的 token  → 放行（并删除文件）
            否则                              → 按普通重复启动处理

关键性质：

    * **只有持正确 token 的进程能过**，其他人一律拦截
    * token 一次性，用过立即删除，不存在时间窗口
    * 不依赖时钟，机器时间跳变也不会误放行
    * token 是 32 位随机十六进制，猜不中

## 为什么令牌放文件而不是环境变量

环境变量会被**子进程继承**——重启链上任何一环再 spawn 一个进程，
它都会白拿这个令牌。放文件则要求显式携带命令行参数，精确得多。
"""
import os
import secrets
import sys

#: 交接令牌文件名（放在数据目录）
_TOKEN_FILE = "instance_handoff.txt"

#: 命令行参数前缀
#:
#: 新进程靠它拿到令牌。DLL 直接读 `GetCommandLineW()` 就能找到，
#: 不需要 Python 参与——那是"在 bootloader 之前判断"的前提。
TOKEN_ARG = "--instance-token="

#: 互斥体名字（DLL 用同一把）。
#:
#: ⚠ 这里的值与 launcher/inject_entry.c 的 MUTEX_NAME **必须完全一致**。
#:   不一致 = 两把不同的锁 = 单实例保护完全失效，而且没有任何报错。
#:   tests/test_single_instance.py 里有一条测试盯着两边的一致性。
MUTEX_NAME = "Global\\KaomojiAssistant.SingleInstance.v1"

#: 环境变量：注入模块已替本进程抢到锁。
INJECT_LOCK_ENV = "KAOMOJI_LOCK_HELD"

#: 旧名（兼容滚动升级期间的旧 DLL）
_INJECT_LOCK_ENV_LEGACY = "KAOMOJI_INJECT_LOCKED"


def is_frozen():
    """当前是否运行在打包后的 exe 里。"""
    return bool(getattr(sys, "frozen", False))


def injected_lock_held():
    """注入模块是否已替本进程拿到锁。"""
    return (os.environ.get(INJECT_LOCK_ENV) == "1"
            or os.environ.get(_INJECT_LOCK_ENV_LEGACY) == "1")


def acquire():
    """确认本进程可以继续启动。**永远放行。**

    ## 为什么这里什么都不做

    互斥完全由注入 DLL 在进程初始化阶段完成（早于 PyInstaller bootloader）：

        拿到锁    → 继续启动，本进程就是唯一实例
        已被持有  → DLL 自己弹窗 + ExitProcess，Python 根本不会启动

    所以：**能执行到本函数的进程，必然是那个唯一实例。**
    再抢一次锁不但多余，而且有害——

    DLL 已在本进程内持有互斥体，再 CreateMutexW 必然拿到
    ERROR_ALREADY_EXISTS；本函数只能看到"已存在"，
    分辨不出是**本进程自己**占的，就会把程序判定成重复启动、弹窗自杀。
    这就是"程序自己和自己互斥"。

    保留这个函数（而不是删掉）是为了：给调用点一个稳定的接口、
    把 reason 写进日志方便排查、以及将来若要加别的启动前检查有个落点。
    """
    if not is_frozen():
        return True, "frozen-off"      # 源码态：没有 DLL，也不需要拦
    if injected_lock_held():
        return True, "injected"        # 正常路径：DLL 已抢到锁
    # DLL 缺席（构建机没装 MSVC / 注入失败）→ 仍然放行。
    # 补一道锁反而会因为"判断不出归属"而误杀自己。
    return True, "no-inject"



def _token_path():
    try:
        from core.runtime import app_data_dir

        return os.path.join(app_data_dir(), _TOKEN_FILE)
    except Exception:
        return os.path.join(os.path.expanduser("~"),
                            ".kaomoji_handoff.txt")


def new_token():
    """生成一个一次性交接令牌。"""
    return secrets.token_hex(16)


def write_token(token):
    """把令牌写进交接文件（供 DLL 比对）。

    :return: 成功返回 True
    """
    try:
        path = _token_path()
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(token)
        return True
    except Exception:
        return False


def read_token():
    """读交接文件里的令牌；不存在或损坏返回空串。"""
    try:
        with open(_token_path(), "r", encoding="utf-8") as f:
            return (f.read() or "").strip()
    except Exception:
        return ""


def clear_token():
    """消费掉令牌（用过即删，保证一次性）。"""
    try:
        os.remove(_token_path())
    except Exception:
        pass


def token_from_argv(argv=None):
    """从命令行里取出交接令牌；没有返回空串。

    DLL 也做同样的解析（C 侧），这里给 Python 层做调试与自检用。
    """
    for a in (sys.argv[1:] if argv is None else argv):
        if a.startswith(TOKEN_ARG):
            return a[len(TOKEN_ARG):].strip()
    return ""


def handoff_and_spawn(fn, *args, **kwargs):
    """签发令牌 → 写文件 → 带上参数启动新进程。

    ## 为什么把三件事绑在一起

    少做任何一步都会出问题：

        只写文件不传参数   → 新进程没令牌，被 DLL 当重复启动拦下
        只传参数不写文件   → DLL 无从比对，同样拦下
        写了不删           → 令牌长期有效，等于回到"宽限期"漏洞

    绑在一起，调用方不可能漏。

    ## 调用方要注意

    `fn` 收到的参数里**必须**包含 `TOKEN_ARG + token`。
    本函数会自动往 `args` 里追加，但如果调用方用的是
    `ShellExecuteW` 那种"只给一个命令行字符串"的形式，
    就会走另一条路（见 `args_with_token`）。

    :return: `fn` 的返回值
    """
    token = new_token()
    write_token(token)
    args = list(args)
    args.append(TOKEN_ARG + token)
    return fn(*args, **kwargs)


def args_with_token(extra_args=None):
    """给"自己重启"准备命令行参数（含交接令牌）。

    用于 `ShellExecuteW` 这类需要**一个完整命令行字符串**的路径。

    :return: 参数列表（末尾是 `--instance-token=xxx`）
    """
    token = new_token()
    write_token(token)
    out = list(sys.argv[1:]) if extra_args is None else list(extra_args)
    out.append(TOKEN_ARG + token)
    return out
