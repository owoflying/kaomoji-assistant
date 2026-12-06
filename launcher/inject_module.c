// 启动即抢单实例锁 —— 以 DLL 形式被 Windows 加载器在宿主进程入口点之前加载。
//
// ## 为什么要这么早
//
// 主程序是 PyInstaller 打包的。从"进程被创建"到"执行第一行 Python"约
// **1.3 秒**（实测 bootloader 1.29s + Python 导入 0.17s）。这段时间进程
// 已经存在，却没有任何我们的代码在跑，于是连点会开出多个实例。
//
// 把锁提到 main.py 顶层只能覆盖最后 0.17 秒，剩下 1.3 秒盖不住。
//
// ## 为什么用 DLL 导入而不是改入口点
//
// 改入口点 + 手写 x64 shellcode 的方案实测崩溃：
//
//     STATUS_STACK_BUFFER_OVERRUN (0xC0000409)
//
// PyInstaller 的 exe 开了 **Control Flow Guard**。CFG 拦截所有**间接**
// 控制流转移（`jmp rax` / `call r12` / `call [mem]`），目标不在 CFG
// 位图里就直接崩。而"跳回原入口"必然要间接转移（地址运行时才知道），
// 又不可能预先登记进 CFG 位图。
//
// 改用导入表注入后完全没有这个问题：Windows 加载器的顺序是固定的——
//
//     1. 映射宿主 exe
//     2. 按导入表加载 DLL，逐个调用 DllMain(DLL_PROCESS_ATTACH)
//     3. 填充 IAT
//     4. 跳转宿主入口点（PyInstaller 的 bootloader 的 mainCRTStartup）
//
// 所以 DllMain 一定在 bootloader 之前执行，而且不需要任何跳转。
//
// ## 重复启动的处理策略
//
//     第一个进程      → 拿到锁，正常启动
//     第二个进程      → **弹窗提示"程序已在运行"**，用户确认后退出
//     第三个及以后    → 直接退出，不再弹窗
//
// 为什么只给第二个弹窗：用户连点三下时，弹三个一模一样的框是骚扰。
// "已经提示过一次了"这个事实用命名事件记录，跨进程可见。
//
// ## DllMain 里的严格限制
//
// 这段代码运行在 **loader lock** 下，**不能**：
//
//     * LoadLibrary / 加载其它 DLL（会死锁）
//     * 等待其它线程（对方可能正卡在 loader lock）
//     * 调用 CRT 的 malloc / printf / MessageBox 之外的 UI
//
// 只用 kernel32/user32 里**已加载**的 API：CreateMutexW / CreateEventW /
// OpenEventW / SetEvent / WaitForSingleObject / MessageBoxW / ExitProcess。
// 这些都是安全的。

#define WIN32_LEAN_AND_MEAN
#include <windows.h>

// ⚠ 必须与 core/single_instance.py 的常量完全一致
//    任何一边改了名字，锁就会失效（两个进程看到两把不同的锁）
static const wchar_t *MUTEX_NAME =
    L"Global\\KaomojiAssistant.SingleInstance.v1";
static const wchar_t *WAKE_EVENT =
    L"Global\\KaomojiAssistant.Wake.v1";

//: 「已经弹过提示」标记。
//:
//: 用**命名事件**而不是共享内存：命名内核对象天然跨进程、跨权限级别可见，
//: 且生命周期由系统管理（所有句柄关闭即销毁），不需要手动清理。
//:
//: 设为手动重置（TRUE）：一旦有进程弹过窗，后续所有进程都能看到。
static const wchar_t *NOTIFIED_EVENT =
    L"Global\\KaomojiAssistant.AlreadyNotified.v1";

//: 持有互斥体句柄。**故意**不释放：进程退出时系统自动回收。
static HANDLE g_mutex = NULL;

//: 避免重复初始化（有些加载路径会调用两次 ATTACH）
static LONG g_inited = 0;

// 导出给导入表"挂名"用。**从不被调用**。
// 导入表引用的是具名导出，而 DllMain 不在导出表里，所以需要一个占位符号。
__declspec(dllexport) int KaojiInit(void)
{
    return 0;
}

//: 唤醒已有实例，让它把面板弹出来。
static void wake_existing(void)
{
    HANDLE h = OpenEventW(EVENT_MODIFY_STATE, FALSE, WAKE_EVENT);
    if (h) {
        SetEvent(h);
        CloseHandle(h);
    }
}

//: 判断本次是否是"第一个来报警"的重复启动进程。
//:
//: :return: TRUE = 应该弹窗；FALSE = 已经有人弹过，静默退出
static BOOL claim_notify(void)
{
    // 手动重置事件：第一次 SetEvent 之后，所有进程都能看到
    HANDLE h = CreateEventW(NULL, TRUE, FALSE, NOTIFIED_EVENT);
    if (!h) {
        // 事件创建失败：偏保守地选择"不弹窗"，
        // 避免退化成"每次连点都弹一堆窗"
        return FALSE;
    }

    DWORD err = GetLastError();
    if (err == ERROR_ALREADY_EXISTS) {
        // 已经有进程弹过了
        CloseHandle(h);
        return FALSE;
    }

    // 我们是第一个 —— 由我们弹窗。
    // 句柄留在进程里不关，保证事件对象在弹窗期间一直存在。
    //
    // 这里**不** CloseHandle：如果关掉，而我们又是唯一持有者，
    // 事件会立刻销毁，后面的进程就又要弹一次了。
    return TRUE;
}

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
        // 创建失败：放行，交给 Python 层的锁兜底。
        // 宁可少一道保护，也不能让程序打不开。
        return TRUE;
    }

    g_mutex = h;

    if (err != ERROR_ALREADY_EXISTS) {
        // 我们是第一个实例，正常启动
        return TRUE;
    }

    // ---- 重复启动 ----
    //
    // 先叫已有实例把面板显示出来，用户能看到"程序确实已经在运行"。
    wake_existing();

    if (claim_notify()) {
        // 第一个来报警的进程：弹一次提示。
        //
        // ⚠ 这里用 MessageBoxW 而不是 Qt 的 already_running_dialog：
        //   Python 还没启动，Qt 根本不存在。只能走系统原生弹窗。
        //
        // MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND：
        //   只有确定按钮、信息图标、并强制到前台（否则可能藏在别的窗口后面，
        //   用户以为没反应）。
        MessageBoxW(NULL,
                    L"颜文字输入辅助器已经在运行了。\n\n"
                    L"已为你切换到运行中的窗口。",
                    L"程序已在运行",
                    MB_OK | MB_ICONINFORMATION | MB_SETFOREGROUND |
                    MB_TOPMOST);
    }

    // 无论是弹窗的那个还是后来的，都要退出——
    // 锁已经被第一个实例持有，本进程没有任何价值。
    ExitProcess(0);
    return FALSE;   // 不可达
}
