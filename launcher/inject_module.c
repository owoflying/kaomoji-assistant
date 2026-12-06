// 启动即抢单实例锁 —— 以 DLL 形式被 Windows 加载器在宿主进程入口点之前加载。
//
// ## 为什么要绕这么远
//
// 主程序是 PyInstaller 打包的。从"进程被创建"到"执行第一行 Python"约
// **1.3 秒**（实测 bootloader 1.29s + Python 导入 0.17s）。这段时间进程
// 已经存在，却没有任何我们的代码在跑，于是连点会开出多个实例。
//
// 把锁提到 main.py 顶层只能覆盖最后 0.17 秒，剩下 1.3 秒盖不住。
//
// ## 为什么不用"改入口点 + shellcode"
//
// 最初方案是往 PE 入口点注入手写 x64 机器码，末尾 `jmp rax` 跳回原入口。
// 实测崩溃：
//
//     STATUS_STACK_BUFFER_OVERRUN (0xC0000409)
//
// PyInstaller 的 exe 开了 **Control Flow Guard**。CFG 拦截所有**间接**
// 控制流转移（`jmp rax` / `call r12` / `call [mem]`），目标不在 CFG
// 位图里就直接崩。而"跳回原入口"必然要间接转移（地址运行时才知道）。
//
// ## 为什么改用 DLL 导入
//
// Windows 加载器在进程初始化阶段的顺序是固定的：
//
//     1. 加载宿主进程
//     2. 加载导入表里列出的所有 DLL，并逐个调用它们的 DllMain(ATTACH)
//     3. 把导入函数地址填进宿主的 IAT
//     4. 跳转到宿主的入口点
//
// 所以**只要我们的 DLL 出现在导入表里，DllMain 就一定在入口点之前执行**——
// 比 PyInstaller 的 bootloader 还早，而且：
//
//     * 没有手写机器码，编译器生成，天然满足 CFG
//     * 不需要"跳回原入口"，加载器自己会继续执行宿主
//     * 用的是操作系统原生机制，稳定
//
// ## 为什么还要一个具名导出 `KaojiInit`
//
// 导入表引用的是 DLL 的**具名导出**或序号，`DllMain` 不在导出表里
// （它是系统按约定调用的回调，不是导出符号）。
//
// 所以导出一个空函数 `KaojiInit` 供导入表"挂名"用——
// 加载器填 IAT 时会拿到它的地址，但**我们从不调用它**。
// 真正的初始化发生在 DllMain。这个函数的存在只是为了让导入项合法。

#define WIN32_LEAN_AND_MEAN
#include <windows.h>

// ⚠ 必须与 core/single_instance.py 的 MUTEX_NAME / _WAKE_EVENT 完全一致
//    任何一边改了名字，锁就会失效（两个进程看到两把不同的锁）
static const wchar_t *MUTEX_NAME =
    L"Global\\KaomojiAssistant.SingleInstance.v1";
static const wchar_t *WAKE_EVENT =
    L"Global\\KaomojiAssistant.Wake.v1";

//: 持有互斥体句柄。**故意**不释放：进程退出时系统自动回收。
static HANDLE g_mutex = NULL;

//: 避免重复初始化（有些加载路径会调用两次 ATTACH）
static LONG g_inited = 0;

// 导出给导入表"挂名"用。**从不被调用**，见文件头说明。
__declspec(dllexport) int KaojiInit(void)
{
    return 0;
}

static void wake_existing(void)
{
    // 只调 OpenEvent/SetEvent —— 这两个不加载额外 DLL，
    // 在 DllMain 里调用是安全的（loader lock 下不能做的事见下方注释）。
    HANDLE h = OpenEventW(EVENT_MODIFY_STATE, FALSE, WAKE_EVENT);
    if (h) {
        SetEvent(h);
        CloseHandle(h);
    }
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

    // ## DllMain 里的限制
    //
    // 这段代码运行在 loader lock 下，**不能**：
    //     * LoadLibrary / 加载其它 DLL（会死锁）
    //     * 等待其它线程（对方可能正卡在 loader lock）
    //     * 调用 CRT 的 malloc/printf 等
    //
    // 只用了 CreateMutexW / GetLastError / OpenEventW / SetEvent /
    // ExitProcess —— 全是 kernel32 里已加载的部分，安全。

    SetLastError(0);
    HANDLE h = CreateMutexW(NULL, TRUE, MUTEX_NAME);
    DWORD err = GetLastError();

    if (h == NULL) {
        // 创建失败：放行，交给 Python 层的锁兜底。
        // 宁可少一道保护，也不能让程序打不开。
        return TRUE;
    }

    g_mutex = h;

    if (err == ERROR_ALREADY_EXISTS) {
        // 已有实例在跑：叫它显示面板，本进程直接退出。
        //
        // 用 ExitProcess 而不是 return FALSE：返回 FALSE 只会让"加载 DLL 失败"，
        // 宿主仍会以 NTSTATUS 继续走错误路径，行为不可控。
        // ExitProcess 是"干净地结束本进程"，语义明确。
        wake_existing();
        ExitProcess(0);
        return FALSE;   // 不可达
    }

    return TRUE;
}
