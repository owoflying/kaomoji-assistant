// 启动即抢单实例锁 —— 以 DLL 形式被 Windows 加载器在宿主进程入口点之前加载。
//
// ## 为什么必须这么早
//
// 主程序是 PyInstaller 打包的。从"进程被创建"到"执行第一行 Python"约
// **1.3 秒**（实测 bootloader 1.29s + Python 导入 0.17s）。这段时间进程
// 已经存在，却没有任何我们的代码在跑，写在 Python 里的锁来不及生效，
// 连点就会开出多个实例。
//
// 改入口点 + 手写 shellcode 的方案实测崩溃（CFG 拦截间接跳转，
// 0xC0000409）。改用导入表注入完全避开这个问题：Windows 加载器的
// 执行顺序是固定的——
//
//     1. 映射宿主 exe
//     2. 按导入表加载 DLL，逐个调用 DllMain(DLL_PROCESS_ATTACH)
//     3. 填充 IAT
//     4. 跳转宿主入口点（PyInstaller 的 bootloader）
//
// 所以 DllMain 一定在 bootloader 之前执行。
//
// ## 职责划分
//
//     **本 DLL**      唯一负责互斥
//     Python 层       只负责签发交接令牌，不做任何互斥判断
//
// 最初的版本两边各抢一次锁，结果 Python 创建同名互斥体时必然拿到
// `ERROR_ALREADY_EXISTS`，分辨不出"是本进程自己占的"，
// 于是把程序判定成重复启动、弹窗自杀——就是"程序自己和自己互斥"。
//
// ## 重复启动的处理
//
//     拿到锁                          → 正常启动
//     已有实例 + 持有效交接令牌        → 放行（程序自己在重启）
//     已有实例 + 无令牌，第一个来报警   → 唤醒已有实例 + 弹窗提示 + 退出
//     已有实例 + 无令牌，之后的        → 唤醒已有实例 + 直接退出
//
// ## 为什么用"令牌"而不是"时间窗"
//
// 旧实现是"重启前写时间戳，30 秒内的启动一律放行"。漏洞很明显：
// 那 30 秒里**任何人**启动都会被放行，单实例保护形同虚设。
//
// 现在改成一次性令牌：重启前生成 32 位随机十六进制串，写进交接文件、
// 同时通过命令行 `--instance-token=xxx` 传下去。DLL 比对两者：
//
//     参数 == 文件  → 确认是"自己重启自己"，放行并删除文件
//     否则          → 按普通重复启动处理
//
// 只有持正确令牌的进程能过，其他人一律拦下；令牌用过即删，
// 不存在时间窗口，也不受系统时钟跳变影响。
//
// ## DllMain 里的严格限制
//
// 这段代码运行在 **loader lock** 下，**不能**：
//
//     * LoadLibrary / 加载其它 DLL（会死锁）
//     * 等待其它线程（对方可能正卡在 loader lock）
//     * 调用 CRT 的 malloc / printf
//
// 只用 kernel32/user32 里**已加载**的 API。这不影响下面用到的
// CreateFileW/ReadFile/CreateProcess 等——它们都在 kernel32 内。

#define WIN32_LEAN_AND_MEAN
#include <windows.h>

// ⚠ 必须与 core/single_instance.py 的常量完全一致
static const wchar_t *MUTEX_NAME =
    L"Global\\KaomojiAssistant.SingleInstance.v1";
static const wchar_t *WAKE_EVENT =
    L"Global\\KaomojiAssistant.Wake.v1";

//: 「已经弹过提示」标记。用命名事件而不是共享内存：
//: 跨进程、跨权限级别可见，生命周期由系统管理，不需要清理。
static const wchar_t *NOTIFIED_EVENT =
    L"Global\\KaomojiAssistant.AlreadyNotified.v1";

//: 交接令牌文件名（在数据目录下，与 core/single_instance.py 一致）
static const wchar_t *TOKEN_FILE_NAME = L"instance_handoff.txt";

//: 命令行参数前缀（与 core/single_instance.py 的 TOKEN_ARG 一致）
static const wchar_t *TOKEN_ARG = L"--instance-token=";

//: 持有互斥体句柄。**故意**不释放：进程退出时系统自动回收。
static HANDLE g_mutex = NULL;

//: 避免重复初始化
static LONG g_inited = 0;

//: 弹提示的线程（实现在下方，这里前置声明供 DllMain 使用）
static DWORD WINAPI notify_thread(LPVOID param);

// 导出给导入表"挂名"用。**从不被调用**——
// 导入表引用的是具名导出，而 DllMain 不在导出表里。
__declspec(dllexport) int KaojiInit(void)
{
    return 0;
}

// ---------------------------------------------------------------------------
// 交接令牌
// ---------------------------------------------------------------------------

//: 从命令行取令牌。找到返回 TRUE，结果写入 out。
//:
//: 直接扫 `GetCommandLineW()` 的整条字符串，比 OpenProcess 读别人命令行简单，
//: 而且本进程的命令行本来就在自己手里。
static BOOL token_from_cmdline(wchar_t *out, DWORD out_chars)
{
    const wchar_t *cmd = GetCommandLineW();
    if (!cmd || !out || out_chars < 2) {
        return FALSE;
    }

    size_t arglen = wcslen(TOKEN_ARG);
    const wchar_t *p = cmd;

    while ((p = wcsstr(p, TOKEN_ARG)) != NULL) {
        // 确认这是**参数开头**（前一个字符是空白或字符串起点），
        // 避免误匹配到别的参数值里恰好包含这个子串
        if (p == cmd || p[-1] == L' ' || p[-1] == L'\t' || p[-1] == L'"') {
            p += arglen;
            DWORD n = 0;
            while (*p && *p != L'"' && *p != L' ' && *p != L'\t'
                   && n < out_chars - 1) {
                out[n++] = *p++;
            }
            out[n] = L'\0';
            return n > 0 ? TRUE : FALSE;
        }
        p += arglen;
    }
    return FALSE;
}

//: 拼接交接文件的完整路径（数据目录 + 文件名）。
//:
//: 数据目录 = `%APPDATA%\\KaomojiAssistant`，与 core/runtime.py 的
//: `app_data_dir()` 一致。DLL 在 DllMain 阶段拿不到 Python，
//: 只能自己拼。用 SHGetFolderPathW 太重（会加载 shell32），
//: 直接读环境变量 APPDATA 足够。
static BOOL token_file_path(wchar_t *out, DWORD out_chars)
{
    wchar_t appdata[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"APPDATA", appdata, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) {
        return FALSE;
    }

    // ## 为什么不用 _snwprintf
    //
    // 它是 CRT 函数。本 DLL 链接时没有引入 CRT（/MT 下 DllMain 里
    // 用 CRT 有 loader lock 风险，且实测链接期报
    // `LNK2019: 无法解析的外部符号 _snwprintf`）。
    // 手工拼接既避免依赖，也没有任何额外开销。
    //
    // 目标：%APPDATA%\KaomojiAssistant\instance_handoff.txt
    const wchar_t *mid = L"\\KaomojiAssistant\\";
    const wchar_t *tail = TOKEN_FILE_NAME;

    DWORD pos = 0;
    for (DWORD i = 0; i < n && pos < out_chars - 1; i++) {
        out[pos++] = appdata[i];
    }
    for (const wchar_t *p = mid; *p && pos < out_chars - 1; p++) {
        out[pos++] = *p;
    }
    for (const wchar_t *p = tail; *p && pos < out_chars - 1; p++) {
        out[pos++] = *p;
    }
    out[pos] = L'\0';
    return pos > 0 ? TRUE : FALSE;
}

//: 读交接文件里的令牌。成功返回 TRUE。
static BOOL read_file_token(wchar_t *out, DWORD out_chars)
{
    wchar_t path[MAX_PATH];
    if (!token_file_path(path, MAX_PATH)) {
        return FALSE;
    }

    HANDLE f = CreateFileW(path, GENERIC_READ, FILE_SHARE_READ,
                           NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) {
        return FALSE;
    }

    char buf[128] = {0};
    DWORD got = 0;
    BOOL ok = ReadFile(f, buf, sizeof(buf) - 1, &got, NULL);
    CloseHandle(f);
    if (!ok || got == 0) {
        return FALSE;
    }
    buf[got] = '\0';

    // 文件是 UTF-8 写的，但令牌只含 [0-9a-f]，直接按 ASCII 转宽字符即可
    DWORD i = 0;
    while (buf[i] && i < out_chars - 1) {
        out[i] = (wchar_t)(unsigned char)buf[i];
        i++;
    }
    out[i] = L'\0';
    return i > 0 ? TRUE : FALSE;
}

//: 删除交接文件（令牌一次性，用过即失效）。
static void consume_token_file(void)
{
    wchar_t path[MAX_PATH];
    if (token_file_path(path, MAX_PATH)) {
        DeleteFileW(path);
    }
}

//: 本次启动是否持有效交接令牌（= 是程序自己在重启）。
//:
//: :return: TRUE = 放行；FALSE = 按普通重复启动处理
static BOOL has_valid_handoff(void)
{
    wchar_t argtok[128];
    if (!token_from_cmdline(argtok, 128)) {
        return FALSE;
    }

    wchar_t filetok[128];
    if (!read_file_token(filetok, 128)) {
        return FALSE;
    }

    if (wcscmp(argtok, filetok) != 0) {
        // 令牌对不上：可能是别人伪造的旧令牌，或者文件已被别的重启覆盖。
        // 保守处理——当作没有令牌。
        return FALSE;
    }

    // 确认有效后立刻消费，保证一次性
    consume_token_file();
    return TRUE;
}

// ---------------------------------------------------------------------------
// 唤醒与提示
// ---------------------------------------------------------------------------

//: 临时诊断：把 DLL 走到了哪个分支写到文件。
static void debug_mark(const wchar_t *tag)
{
    wchar_t path[MAX_PATH];
    DWORD n = GetEnvironmentVariableW(L"TEMP", path, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return;
    const wchar_t *tail = L"\\kaoji_dll_mark.txt";
    DWORD pos = n;
    for (const wchar_t *q = tail; *q && pos < MAX_PATH - 1; q++) path[pos++] = *q;
    path[pos] = L'\0';
    HANDLE f = CreateFileW(path, FILE_APPEND_DATA, FILE_SHARE_READ, NULL,
                           OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    if (f == INVALID_HANDLE_VALUE) return;
    char buf[64] = {0};
    int k = 0;
    for (const wchar_t *q = tag; *q && k < 60; q++) buf[k++] = (char)*q;
    buf[k++] = '\n';
    DWORD w = 0;
    WriteFile(f, buf, (DWORD)k, &w, NULL);
    CloseHandle(f);
}

static void wake_existing(void)
{
    HANDLE h = OpenEventW(EVENT_MODIFY_STATE, FALSE, WAKE_EVENT);
    if (h) {
        SetEvent(h);
        CloseHandle(h);
    }
}

//: 弹提示的独立线程。
//:
//: ## 为什么必须在独立线程
//:
//: `DllMain` 返回后，加载器会立刻继续它的后续步骤；如果在 DllMain 里
//: 同步弹窗，那段时间加载器照样在跑，Python 照样被拉起来。开线程 +
//: DllMain 立即退出，才能保证"提示归提示，宿主进程绝不再往下走"。
//:
//: ## 为什么要一个"已就绪"事件
//:
//: 第一次实测失败：`CreateThread` 之后主线程立刻 `ExitProcess(0)`，
//: **整个进程（含刚创建的子线程）一起被终结**，弹窗根本没出来。
//:
//: `ExitProcess` 并不等其它线程跑完——它直接终止全部线程。
//: 所以必须让主线程等"子线程已经把窗口画出来了"再退出。
//:
//: 无信号量 EXIT 的话，"创建线程 → 立刻退出"的竞态几乎每次都输。
static HANDLE g_notify_ready = NULL;

static DWORD WINAPI notify_thread(LPVOID param)
{
    (void)param;

    // 通知主线程："我起来了，你可以安心退出了"
    if (g_notify_ready) {
        SetEvent(g_notify_ready);
    }

    MessageBoxW(NULL,
                L"颜文字输入辅助器已经在运行了。\n\n"
                L"已为你切换到运行中的窗口。",
                L"程序已在运行",
                MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND | MB_TOPMOST);

    // 用户点了确定之后，进程可能还挂在加载器里，这里兜底结束它
    ExitProcess(0);
    return 0;
}

//: 判断本次是否是"第一个来报警"的重复启动进程。
static BOOL claim_notify(void)
{
    HANDLE h = CreateEventW(NULL, TRUE, FALSE, NOTIFIED_EVENT);
    if (!h) {
        // 创建失败：偏保守地选择"不弹窗"，避免退化成每次连点都弹一堆窗
        return FALSE;
    }
    if (GetLastError() == ERROR_ALREADY_EXISTS) {
        CloseHandle(h);
        return FALSE;
    }
    // 我们是第一个。**故意不关句柄**——关掉且自己又是唯一持有者时，
    // 事件会立刻销毁，后面的进程就又要弹一次。
    return TRUE;
}

// ---------------------------------------------------------------------------
// DllMain
// ---------------------------------------------------------------------------

BOOL WINAPI DllMain(HINSTANCE hinst, DWORD reason, LPVOID reserved)
{
    (void)hinst;
    (void)reserved;

    if (reason != DLL_PROCESS_ATTACH) {
        return TRUE;
    }
    if (InterlockedExchange(&g_inited, 1) != 0) {
        return TRUE;
    }

    SetLastError(0);
    HANDLE h = CreateMutexW(NULL, TRUE, MUTEX_NAME);
    DWORD err = GetLastError();

    if (h == NULL) {
        // 创建失败：放行。宁可少一道保护，也不能让程序打不开。
        return TRUE;
    }

    g_mutex = h;

    if (err != ERROR_ALREADY_EXISTS) {
        // 我们是第一个实例
        debug_mark(L"first");
        return TRUE;
    }
    debug_mark(L"dup");

    // ---- 已有实例在跑 ----

    // 先看是不是"程序自己重启自己"（持有效交接令牌）
    if (has_valid_handoff()) {
        // 是本程序的重启链。放行——**不去抢锁**，
        // 因为旧进程还没完全退出，锁仍然在它手里；
        // 等它退出后系统会自动释放。
        //
        // 这里不能 ExitProcess：新进程要接着跑下去。
        return TRUE;
    }

    // 真正的重复启动：叫已有实例把面板显示出来
    wake_existing();

    if (claim_notify()) {
        // 第一个来报警的进程弹一次提示。
        //
        // ## ⚠ 必须"先退出、后弹窗"，不能先弹窗再 ExitProcess
        //
        // `MessageBoxW` 是**模态阻塞**的：它只挡住调用它的那个线程，
        // 而加载器的工作线程会继续往下走——
        //
        //     我们的 DllMain 卡在 MessageBoxW
        //     → 加载器继续填充 IAT、跳转宿主入口点
        //     → **Python 被完整加载并执行起来**
        //     → 用户点了"确定"，我们才 ExitProcess
        //
        // 结果就是：用户看到"程序已在运行"的提示，可背后另一个完整的
        // Python 实例已经启动并占着资源，直到他点掉弹窗才消失。
        //
        // 正确做法：开一个**独立线程**负责弹窗和退出，`DllMain` 立刻
        // 返回 FALSE 让加载失败。这样宿主进程根本走不到入口点。
        //
        // ## 为什么返回 FALSE 还不够
        //
        // 返回 FALSE 只表示"本 DLL 初始化失败"，宿主会以 NTSTATUS
        // 错误继续走它的错误处理路径（可能弹系统错误框）。
        // 所以线程里弹完窗还要 ExitProcess(0)，干净地结束整个进程。
        HANDLE t = NULL;
        g_notify_ready = CreateEventW(NULL, TRUE, FALSE, NULL);
        t = CreateThread(NULL, 0, notify_thread, NULL, 0, NULL);
        if (t) {
            CloseHandle(t);
            // ⚠ 必须等子线程起来再走 ExitProcess。
            //    ExitProcess 会**立刻终止所有线程**（包括刚创建的那个），
            //    不等的话弹窗根本出不来——实测就是这样：进程干净退出，
            //    但用户什么提示都没看到。
            if (g_notify_ready) {
                WaitForSingleObject(g_notify_ready, 5000);
                CloseHandle(g_notify_ready);
                g_notify_ready = NULL;
            }
        } else {
            // 线程创建失败（极端情况）：退回同步弹窗，至少给用户提示
            MessageBoxW(NULL,
                        L"颜文字输入辅助器已经在运行了。\n\n"
                        L"已为你切换到运行中的窗口。",
                        L"程序已在运行",
                        MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND |
                        MB_TOPMOST);
        }
    }

    // 让加载器**立刻放弃**本进程：绝不进入宿主入口点。
    ExitProcess(0);
    return FALSE;   // 不可达
}
