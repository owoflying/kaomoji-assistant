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

//: 交接令牌文件名（在数据目录下，与 core/single_instance.py 一致）
static const wchar_t *TOKEN_FILE_NAME = L"instance_handoff.txt";

//: 命令行参数前缀（与 core/single_instance.py 的 TOKEN_ARG 一致）
static const wchar_t *TOKEN_ARG = L"--instance-token=";

//: 持有互斥体句柄。**故意**不释放：进程退出时系统自动回收。
static HANDLE g_mutex = NULL;

//: 避免重复初始化
static LONG g_inited = 0;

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

    // 真正的重复启动：唤醒已有实例，然后**静默退出**。
    //
    // ## 为什么不弹窗
    //
    // 试过三种弹窗方案，全都有硬伤：
    //
    // ### 1. 同步 `MessageBoxW`
    //
    // 它跑在 `DllMain` 里，而 `DllMain` 持有 **loader lock**。
    // `MessageBox` 要加载 UI 组件、建窗口，这些都得过加载器——
    // 而加载器正被我们卡着。实测弹窗**根本不出现**，进程直接退出。
    //
    // ### 2. `CreateThread` 弹窗 + 主线程等事件
    //
    // 新线程同样要以 `DLL_PROCESS_ATTACH` 走一遍加载器，一样卡死。
    // 实测只等到 5 秒超时，提示仍然没出来。
    //
    // ### 3. 起一个独立进程弹窗
    //
    // 能绕开 loader lock，但要拼命令行（中文/引号/换行转义）、
    // 多一个进程、对话框样式和系统不一致。为一句提示引入这些
    // 不确定性不值。
    //
    // ## 现在的做法：不提示，但不等于"没反应"
    //
    // 重复启动时**已经调用了 `wake_existing()`**——它通知已有实例
    // 把面板/候选条显示出来。用户双击后看到的是"程序自己的界面弹出来了"，
    // 这本身就是最直接的反馈，比一句"程序已在运行"更明确。
    //
    // 收益：这个新进程连 Python 都不加载就退出，开销接近零，
    // 也不会出现"弹窗闪一下就没"（那正是在 loader lock 里调 UI 的症状）。
    wake_existing();

    // ⚠ 用 ExitProcess 而不是 return FALSE：
    //   返回 FALSE 只表示"本 DLL 初始化失败"，宿主会以 NTSTATUS
    //   错误继续走它的错误处理路径，可能弹一个系统级错误框。
    //   ExitProcess(0) 语义明确——本进程正常结束，什么都不留下。
    ExitProcess(0);
    return FALSE;   // 不可达
}
