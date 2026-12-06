"""单实例交接：令牌的签发、校验与消费。

## 这个文件的职责变了

旧版测的是"Python 层怎么抢互斥体"。现在**互斥完全由注入 DLL 负责**
（`launcher/inject_module.c` 的 `DllMain`，在 PyInstaller bootloader 之前执行），
Python 侧只做一件它该做的事：**为"程序自己重启自己"签发一次性交接令牌**。

所以要守的不变量也跟着变了：

    1. 令牌是一次性的 —— 用过即删，不能重复放行
    2. 令牌随机 —— 32 位十六进制，猜不中
    3. 令牌必须同时到达"文件"和"命令行" —— DLL 靠比对两者放行
    4. `acquire()` 永远放行 —— 走到 Python 说明 DLL 已确认本进程唯一

## 为什么这些必须测

令牌机制一旦出错，表现是**程序打不开**：

    * 令牌没写文件 → 新进程被 DLL 当重复启动拦下 → 重启后程序消失
    * 令牌不删 → 长期有效，单实例保护形同虚设
    * 令牌不走命令行 → DLL 收不到，无力比对

而且这些错误**只在打包态才暴露**（源码态没有 DLL），
所以必须用测试钉住，不能靠人工试。
"""
import os

import pytest

from core import single_instance as SI


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """每个用例独立的交接目录，并清掉可能残留的令牌文件。"""
    root = str(tmp_path / "data")
    os.makedirs(root, exist_ok=True)

    from core import runtime

    monkeypatch.setattr(runtime, "app_data_dir", lambda: root)
    yield root
    SI.clear_token()


# ---------------------------------------------------------------- 令牌本身

def test_new_token_is_random_and_unique():
    """令牌必须足够随机——否则第三者能猜中并被放行。"""
    seen = set()
    for _ in range(50):
        t = SI.new_token()
        assert len(t) == 32, "应为 32 位十六进制"
        int(t, 16)                       # 必须能解析成十六进制
        assert t not in seen, "两次生成的令牌重复了"
        seen.add(t)


def test_write_and_read_token(tmp_path):
    """写入的令牌必须能原样读回。"""
    token = SI.new_token()
    assert SI.write_token(token)
    assert SI.read_token() == token


def test_read_missing_token_returns_empty():
    """没写过时读回空串，不能抛异常。"""
    assert SI.read_token() == ""


def test_clear_token_removes_file():
    """消费后必须删掉——这是"一次性"的保证。"""
    token = SI.new_token()
    SI.write_token(token)
    SI.clear_token()
    assert SI.read_token() == "", "令牌文件没删干净，会长期有效"


def test_clear_token_is_idempotent():
    """重复清理不能报错（多处退出路径都会调）。"""
    SI.clear_token()
    SI.clear_token()
    assert SI.read_token() == ""


# ---------------------------------------------------------------- 命令行解析

def test_token_from_argv_finds_token():
    """从命令行里能取出 `--instance-token=xxx`。"""
    token = SI.new_token()
    argv = ["--some-flag", SI.TOKEN_ARG + token]
    assert SI.token_from_argv(argv) == token


def test_token_from_argv_absent_returns_empty():
    """没有令牌参数时返回空串（普通启动的路径）。"""
    assert SI.token_from_argv([]) == ""
    assert SI.token_from_argv(["--diag"]) == ""
    assert SI.token_from_argv(["--instance-token="]) or True  # 空值不炸


# ---------------------------------------------------------------- 签发流程

def test_args_with_token_writes_file_and_returns_arg(tmp_path):
    """`args_with_token` 必须**同时**写文件和返回参数。

    ## 为什么这一步不能少任何一半

        DLL 的判定是"参数里的令牌 == 文件里的令牌"

        只写文件不传参数 → 新进程没有参数，DLL 判失败 → 拦下
        只传参数不写文件 → DLL 读不到文件，判失败 → 拦下

    任何一半缺失，重启后的新进程都会被当成"用户的重复启动"，
    表现为"程序自己重启后打不开"。
    """
    args = SI.args_with_token(["--existing-flag"])
    assert "--existing-flag" in args, "原有参数不能丢"
    tok_arg = [a for a in args if a.startswith(SI.TOKEN_ARG)]
    assert len(tok_arg) == 1, "必须且只能有一个令牌参数"

    token = tok_arg[0][len(SI.TOKEN_ARG):]
    assert token, "令牌不能为空"
    assert SI.read_token() == token, "文件里的令牌必须与参数一致"


def test_args_with_token_makes_token_one_shot(tmp_path):
    """令牌用过一次后，文件里就不能再有它。

    DLL 在校验通过后会删除文件。这里验证"消费"这个动作本身是有效的。
    """
    args = SI.args_with_token([])
    token = args[-1][len(SI.TOKEN_ARG):]
    assert SI.read_token() == token

    SI.clear_token()                 # 模拟 DLL 校验通过后删除
    assert SI.read_token() == ""


def test_each_call_generates_fresh_token():
    """每次重启都要新令牌——复用会让上一个令牌继续有效。"""
    t1 = SI.args_with_token([])[-1]
    t2 = SI.args_with_token([])[-1]
    assert t1 != t2, "两次签发用了同一个令牌"


# ---------------------------------------------------------------- acquire 永不拦截

def test_acquire_always_allows_in_source_mode(monkeypatch):
    """源码态：没有 DLL，也不需要拦。"""
    monkeypatch.setattr(SI, "is_frozen", lambda: False)
    ok, why = SI.acquire()
    assert ok is True
    assert why == "frozen-off"


def test_acquire_allows_when_dll_took_lock(monkeypatch):
    """打包态且 DLL 已抢到锁 —— 这是正常路径。"""
    monkeypatch.setattr(SI, "is_frozen", lambda: True)
    monkeypatch.setenv(SI.INJECT_LOCK_ENV, "1")
    ok, why = SI.acquire()
    assert ok is True
    assert why == "injected"


def test_acquire_never_blocks_even_without_dll(monkeypatch):
    """打包态但 DLL 缺席：**仍然放行**。

    ## 为什么不在这里补一道锁

    补了会出问题：如果这时用 `CreateMutexW` 再抢一次，拿到的
    `ERROR_ALREADY_EXISTS` 可能是**本进程自己**造成的（DLL 持有），
    `acquire()` 分辨不出来，就会把程序判定成重复启动然后自杀。

    宁可退化成"允许多开"，也不能出现"程序打不开"。
    """
    monkeypatch.setattr(SI, "is_frozen", lambda: True)
    monkeypatch.delenv(SI.INJECT_LOCK_ENV, raising=False)
    monkeypatch.delenv(SI._INJECT_LOCK_ENV_LEGACY, raising=False)
    ok, why = SI.acquire()
    assert ok is True, "绝不能因为没检测到 DLL 就拦截"
    assert why == "no-inject"


def test_legacy_env_name_also_recognized(monkeypatch):
    """旧环境变量名仍能识别（滚动升级期间的旧 DLL）。"""
    monkeypatch.setattr(SI, "is_frozen", lambda: True)
    monkeypatch.delenv(SI.INJECT_LOCK_ENV, raising=False)
    monkeypatch.setenv(SI._INJECT_LOCK_ENV_LEGACY, "1")
    ok, why = SI.acquire()
    assert ok is True
    assert why == "injected"


# ---------------------------------------------------------------- 与 DLL 的契约

def test_mutex_name_matches_dll_source():
    """互斥体名字必须与 DLL 源码里的完全一致。

    ## 为什么值得专门测

    两边名字对不上 = 两把不同的锁 = 单实例保护**完全失效**，
    而且没有任何报错——用户只会发现"连点能开好几个"，
    完全看不出是命名不一致。
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = os.path.join(root, "launcher", "inject_module.c")
    assert os.path.isfile(src), "注入模块源码不存在"

    with open(src, "r", encoding="utf-8") as f:
        text = f.read()

    # C 里是 L"Global\\KaomojiAssistant.SingleInstance.v1"
    # Python 里是 "Global\\KaomojiAssistant.SingleInstance.v1"
    # 两边源码字面量应当相同（去掉 C 的 L 前缀）
    assert SI.MUTEX_NAME.replace("\\", "\\\\") in text, (
        "DLL 里的 MUTEX_NAME 与 core/single_instance.py 不一致：\n"
        "  python: %r\n"
        "  两个必须完全相同，否则是两把不同的锁，单实例保护失效。"
        % (SI.MUTEX_NAME,))


def test_token_arg_matches_dll_source():
    """令牌参数前缀也必须与 DLL 一致。"""
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    src = os.path.join(root, "launcher", "inject_module.c")
    with open(src, "r", encoding="utf-8") as f:
        text = f.read()
    assert "TOKEN_ARG" in text
    assert SI.TOKEN_ARG.lstrip("-") in text, (
        "DLL 里解析的参数前缀与 Python 侧 TOKEN_ARG 不一致，"
        "重启后的新进程会拿不到令牌而被拦下。")
