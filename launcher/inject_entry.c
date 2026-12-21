// 单实例守护：编进 exe 本体的入口点前置代码。
//
// ## 为什么不再用外部 DLL
//
// 旧方案：「编译 kaoji_inject.dll → 放 exe 旁边 → 写进 exe 导入表」。
// 问题：
//
//   1. 多一个 DLL 文件随包发（用户看得见、杀软可能删）
//   2. DLL 按文件名在 exe 同目录加载 —— 可以被人替换/劫持
//   3. 导入表里挂着外部 DLL，是最容易被利用的注入面
//
// 现在把同样的单实例逻辑编进 exe 自己的新段，入口点指过来：
//
//     exe 入口 → KaojiEntry（抢单实例锁）
//                  ├─ 已有实例且无有效交接令牌 → 唤醒 + ExitProcess
//                  └─ 应该运行 → 直接 jmp 回 PyInstaller 原入口
//
// 全程**不依赖外部 DLL、不释放任何文件**。
//
// ## 约束：位置无关 + 不依赖 CRT / 导入表
//
// 这段代码会被打包工具抽成一段机器码，写进 exe 的新段。
// 所以它：
//
//   * 只做 RIP 相对访问（不写绝对地址，除非由打包工具按重定位表修正）
//   * 不调用 CRT（避免 loader lock 问题和额外依赖）
//   * 不调用导入表里的函数 —— 所有 Win32 API 都从 PEB → kernel32
//     的导出表里现找（`get_proc`）
//
// ## 为什么跳回原入口用「直接相对跳转」
//
// exe 开了 Control Flow Guard。之前实测 `jmp rax` 这类**间接**跳转会被
// CFG 拦下（0xC0000409）。直接相对跳转（E9 rel32）是直接控制流，
// 不过 CFG 检查。

typedef unsigned long DWORD;
typedef unsigned short WORD;
typedef unsigned short USHORT;
typedef unsigned char BYTE;
typedef void *HANDLE;
typedef void *LPVOID;
typedef int BOOL;
// Windows 的宽字符是 16 位。这里不用 `wchar_t`：MSVC 在 C 模式下它不是
// 内置类型（要引 <stddef.h>），而我们要保持零 CRT 头文件依赖。
typedef unsigned short WCHAR;

#define GENERIC_READ 0x80000000UL
#define FILE_SHARE_READ 0x00000001UL
#define OPEN_EXISTING 3
#define FILE_ATTRIBUTE_NORMAL 0x80
#define EVENT_MODIFY_STATE 0x0002
#define ERROR_ALREADY_EXISTS 183
#define INVALID_HANDLE_VALUE ((HANDLE)(long long)-1)
#define MAX_PATH 260

// gs:[0x60] = PEB（64 位 Windows）。这是编译器内建函数，不需要 <intrin.h>，
// 声明一下即可 —— 保持零 CRT 头文件依赖。
unsigned long long __readgsqword(unsigned long offset);

// ---------------------------------------------------------------------------
// 字符串工具（不依赖 CRT）
// ---------------------------------------------------------------------------

static int astr_eq(const char *a, const char *b)
{
    while (*a && *b) {
        if (*a != *b) return 0;
        a++;
        b++;
    }
    return *a == *b;
}

static unsigned int wstr_len(const WCHAR *s)
{
    unsigned int n = 0;
    while (s[n]) n++;
    return n;
}

static int wstr_eq(const WCHAR *a, const WCHAR *b)
{
    while (*a && *b) {
        if (*a != *b) return 0;
        a++;
        b++;
    }
    return *a == *b;
}

//: 比较宽字符模块名与 ASCII 字面量，忽略大小写。
static int wstr_eq_module(const WCHAR *w, unsigned int wlen, const char *a)
{
    unsigned int i = 0;
    for (;;) {
        WCHAR c = (i < wlen) ? w[i] : 0;
        if (c >= L'A' && c <= L'Z') c = (WCHAR)(c + 32);
        char d = a[i];
        if (d >= 'A' && d <= 'Z') d = (char)(d + 32);
        if (c != (WCHAR)(unsigned char)d) return 0;
        if (!c) return 1;
        i++;
    }
}

// ---------------------------------------------------------------------------
// PEB → 已加载模块 → 导出表解析
// ---------------------------------------------------------------------------

//: 在已加载模块链表里按 DLL 名找模块基址。
static void *find_module(const char *dllname)
{
    unsigned char *peb = (unsigned char *)__readgsqword(0x60);
    unsigned char *ldr = *(unsigned char **)(peb + 0x18);
    if (!ldr) return 0;

    unsigned char *head = ldr + 0x20;          // InMemoryOrderModuleList
    unsigned char *cur = *(unsigned char **)head;
    int guard = 0;
    while (cur != head && guard++ < 512) {
        // LDR_DATA_TABLE_ENTRY：InMemoryOrderLinks 在 +0x10
        unsigned char *entry = cur - 0x10;
        unsigned char *base = *(unsigned char **)(entry + 0x30);
        USHORT len = *(USHORT *)(entry + 0x58);
        WCHAR *name = *(WCHAR **)(entry + 0x60);
        if (base && name && len > 0 && wstr_eq_module(name, len, dllname)) {
            return (void *)base;
        }
        cur = *(unsigned char **)cur;
    }
    return 0;
}

static void *get_proc_in(void *mod, const char *name, int depth);

//: 解析模块导出表里的一个函数。处理 forwarder（如 KERNELBASE.xxx / NTDLL.xxx）。
static void *get_proc_in(void *mod, const char *name, int depth)
{
    if (!mod || depth > 6) return 0;
    unsigned char *b = (unsigned char *)mod;
    if (b[0] != 'M' || b[1] != 'Z') return 0;

    unsigned long e_lfanew = *(unsigned long *)(b + 0x3c);
    unsigned char *nt = b + e_lfanew;
    if (nt[0] != 'P' || nt[1] != 'E') return 0;

    unsigned long exp_rva = *(unsigned long *)(nt + 0x88);
    unsigned long exp_size = *(unsigned long *)(nt + 0x8c);
    if (!exp_rva || !exp_size) return 0;

    unsigned char *exp = b + exp_rva;
    unsigned long n_names = *(unsigned long *)(exp + 0x18);
    unsigned long *funcs = (unsigned long *)(b + *(unsigned long *)(exp + 0x1c));
    unsigned long *names = (unsigned long *)(b + *(unsigned long *)(exp + 0x20));
    USHORT *ords = (USHORT *)(b + *(unsigned long *)(exp + 0x24));

    for (unsigned long i = 0; i < n_names; i++) {
        const char *nm = (const char *)(b + names[i]);
        if (!astr_eq(nm, name)) continue;

        unsigned long frva = funcs[ords[i]];
        if (frva >= exp_rva && frva < exp_rva + exp_size) {
            // forwarder："KERNELBASE.CreateMutexW"
            const char *fwd = (const char *)(b + frva);
            char dll[64];
            int n = 0;
            while (fwd[n] && fwd[n] != '.' && n < 63) {
                dll[n] = fwd[n];
                n++;
            }
            if (fwd[n] != '.') return 0;
            dll[n] = 0;
            void *m2 = find_module(dll);
            if (!m2) return 0;
            return get_proc_in(m2, fwd + n + 1, depth + 1);
        }
        return (void *)(b + frva);
    }
    return 0;
}

static void *get_proc(void *mod, const char *name)
{
    return get_proc_in(mod, name, 0);
}

static void *resolve_any(void *k32, void *kb, void *ntdll, const char *name)
{
    void *p = k32 ? get_proc(k32, name) : 0;
    if (!p && kb) p = get_proc(kb, name);
    if (!p && ntdll) p = get_proc(ntdll, name);
    return p;
}

// ---------------------------------------------------------------------------
// 用到的 Win32 函数签名（全部动态取得，不经导入表）
// ---------------------------------------------------------------------------

typedef HANDLE (*fn_CreateMutexW)(LPVOID, BOOL, const WCHAR *);
typedef DWORD (*fn_GetLastError)(void);
typedef BOOL (*fn_SetLastError)(DWORD);
typedef HANDLE (*fn_OpenEventW)(DWORD, BOOL, const WCHAR *);
typedef BOOL (*fn_SetEvent)(HANDLE);
typedef void (*fn_ExitProcess)(unsigned int);
typedef const WCHAR *(*fn_GetCommandLineW)(void);
typedef DWORD (*fn_GetEnvironmentVariableW)(const WCHAR *, WCHAR *, DWORD);
typedef HANDLE (*fn_CreateFileW)(const WCHAR *, DWORD, DWORD, LPVOID, DWORD,
                                 DWORD, HANDLE);
typedef BOOL (*fn_ReadFile)(HANDLE, LPVOID, DWORD, DWORD *, LPVOID);
typedef BOOL (*fn_CloseHandle)(HANDLE);
typedef BOOL (*fn_DeleteFileW)(const WCHAR *);

typedef struct {
    fn_CreateMutexW CreateMutexW;
    fn_GetLastError GetLastError;
    fn_SetLastError SetLastError;
    fn_OpenEventW OpenEventW;
    fn_SetEvent SetEvent;
    fn_ExitProcess ExitProcess;
    fn_GetCommandLineW GetCommandLineW;
    fn_GetEnvironmentVariableW GetEnvironmentVariableW;
    fn_CreateFileW CreateFileW;
    fn_ReadFile ReadFile;
    fn_CloseHandle CloseHandle;
    fn_DeleteFileW DeleteFileW;
} Api;

// ⚠ 必须与 core/single_instance.py 的常量完全一致
static const WCHAR MUTEX_NAME[] = L"Global\\KaomojiAssistant.SingleInstance.v1";
static const WCHAR WAKE_EVENT[] = L"Global\\KaomojiAssistant.Wake.v1";
static const WCHAR TOKEN_FILE_NAME[] = L"instance_handoff.txt";
static const WCHAR TOKEN_ARG[] = L"--instance-token=";

// ---------------------------------------------------------------------------
// 交接令牌
// ---------------------------------------------------------------------------

//: 从命令行取令牌。找到返回 1，结果写入 out。
static int token_from_cmdline(const WCHAR *cmd, WCHAR *out, unsigned int cap)
{
    if (!cmd || !out || cap < 2) return 0;
    unsigned int arglen = wstr_len(TOKEN_ARG);
    const WCHAR *p = cmd;

    while (*p) {
        // 尝试在 p 处匹配 TOKEN_ARG
        unsigned int k = 0;
        while (k < arglen && p[k] && p[k] == TOKEN_ARG[k]) k++;
        if (k == arglen) {
            // 确认是参数开头（前一个字符是空白或字符串起点）
            if (p == cmd || p[-1] == L' ' || p[-1] == L'\t' || p[-1] == L'"') {
                const WCHAR *q = p + arglen;
                unsigned int n = 0;
                while (*q && *q != L'"' && *q != L' ' && *q != L'\t'
                       && n < cap - 1) {
                    out[n++] = *q++;
                }
                out[n] = 0;
                return n > 0 ? 1 : 0;
            }
        }
        p++;
    }
    return 0;
}

//: 构造 %APPDATA%\KaomojiAssistant\<file> 全路径。
static int build_data_path(Api *a, const WCHAR *file, WCHAR *out,
                           unsigned int cap)
{
    WCHAR appdata[MAX_PATH];
    DWORD n = a->GetEnvironmentVariableW(L"APPDATA", appdata, MAX_PATH);
    if (n == 0 || n >= MAX_PATH) return 0;

    const WCHAR *mid = L"\\KaomojiAssistant\\";
    unsigned int pos = 0;
    for (unsigned int i = 0; i < n && pos < cap - 1; i++) out[pos++] = appdata[i];
    for (const WCHAR *p = mid; *p && pos < cap - 1; p++) out[pos++] = *p;
    for (const WCHAR *p = file; *p && pos < cap - 1; p++) out[pos++] = *p;
    out[pos] = 0;
    return pos > 0 ? 1 : 0;
}

//: 读交接文件里的令牌（ASCII 十六进制）。
static int read_file_token(Api *a, WCHAR *out, unsigned int cap)
{
    WCHAR path[MAX_PATH];
    if (!build_data_path(a, TOKEN_FILE_NAME, path, MAX_PATH)) return 0;

    HANDLE f = a->CreateFileW(path, GENERIC_READ, FILE_SHARE_READ, 0,
                              OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, 0);
    if (f == INVALID_HANDLE_VALUE) return 0;

    char buf[128];
    DWORD got = 0;
    BOOL ok = a->ReadFile(f, buf, sizeof(buf) - 1, &got, 0);
    a->CloseHandle(f);
    if (!ok || got == 0) return 0;
    buf[got] = 0;

    DWORD i = 0;
    while (buf[i] && i < cap - 1) {
        out[i] = (WCHAR)(unsigned char)buf[i];
        i++;
    }
    out[i] = 0;
    return i > 0 ? 1 : 0;
}

static void consume_token_file(Api *a)
{
    WCHAR path[MAX_PATH];
    if (build_data_path(a, TOKEN_FILE_NAME, path, MAX_PATH)) {
        a->DeleteFileW(path);
    }
}

//: 本次启动是否持有效交接令牌（= 程序自己在重启）。
static int has_valid_handoff(Api *a)
{
    WCHAR argtok[128];
    if (!token_from_cmdline(a->GetCommandLineW(), argtok, 128)) return 0;

    WCHAR filetok[128];
    if (!read_file_token(a, filetok, 128)) return 0;

    if (!wstr_eq(argtok, filetok)) {
        // 令牌对不上：旧令牌或伪造，按"没有令牌"处理
        return 0;
    }
    // 一次性：用过即删
    consume_token_file(a);
    return 1;
}

// ---------------------------------------------------------------------------
// 决策：返回 = 继续启动；不返回 = 重复启动（已 ExitProcess）
// ---------------------------------------------------------------------------

//: 单实例检查。返回 1 = 可以继续启动，0 = 应终止（正常不会返回 0，
//: 重复启动路径已直接 ExitProcess）。
//:
//: 由入口桩调用（见 tools/pe_entry_patch.py 的 ENTRY_STUB），
//: 不是 PE 入口点本身 —— 这样能保证「放行」时栈帧已完全恢复。
__declspec(noinline) int KaojiDecide(void)
{
    void *k32 = find_module("kernel32.dll");
    void *kb = find_module("kernelbase.dll");
    void *ntdll = find_module("ntdll.dll");

    Api a;
    a.CreateMutexW = (fn_CreateMutexW)resolve_any(k32, kb, ntdll, "CreateMutexW");
    a.GetLastError = (fn_GetLastError)resolve_any(k32, kb, ntdll, "GetLastError");
    a.SetLastError = (fn_SetLastError)resolve_any(k32, kb, ntdll, "SetLastError");
    a.OpenEventW = (fn_OpenEventW)resolve_any(k32, kb, ntdll, "OpenEventW");
    a.SetEvent = (fn_SetEvent)resolve_any(k32, kb, ntdll, "SetEvent");
    a.ExitProcess = (fn_ExitProcess)resolve_any(k32, kb, ntdll, "ExitProcess");
    a.GetCommandLineW =
        (fn_GetCommandLineW)resolve_any(k32, kb, ntdll, "GetCommandLineW");
    a.GetEnvironmentVariableW =
        (fn_GetEnvironmentVariableW)resolve_any(k32, kb, ntdll,
                                                "GetEnvironmentVariableW");
    a.CreateFileW = (fn_CreateFileW)resolve_any(k32, kb, ntdll, "CreateFileW");
    a.ReadFile = (fn_ReadFile)resolve_any(k32, kb, ntdll, "ReadFile");
    a.CloseHandle = (fn_CloseHandle)resolve_any(k32, kb, ntdll, "CloseHandle");
    a.DeleteFileW = (fn_DeleteFileW)resolve_any(k32, kb, ntdll, "DeleteFileW");

    // 必需 API 拿不到 → 放行。宁可少一道保护，也不能让程序打不开。
    if (!a.CreateMutexW || !a.GetLastError || !a.SetLastError
        || !a.ExitProcess) {
        return 1;
    }

    // ---- 抢单实例锁 ----
    a.SetLastError(0);
    HANDLE h = a.CreateMutexW(0, 1, MUTEX_NAME);
    DWORD err = a.GetLastError();
    if (!h) {
        // 创建失败：放行
        return 1;
    }
    // 句柄故意不关：进程退出时系统自动回收。
    if (err != ERROR_ALREADY_EXISTS) {
        // 我们是第一个实例
        return 1;
    }

    // ---- 已有实例在跑 ----

    // 1) 自己重启自己（持有效交接令牌）→ 放行
    if (has_valid_handoff(&a)) {
        return 1;
    }

    // 2) 真正的重复启动：唤醒已有实例，然后**静默退出**。
    //
    // 弹窗在 loader 阶段不可行（见历史说明），而且唤醒已有实例把界面调出来
    // 本身就是最直接的反馈。
    if (a.OpenEventW && a.SetEvent && a.CloseHandle) {
        HANDLE ev = a.OpenEventW(EVENT_MODIFY_STATE, 0, WAKE_EVENT);
        if (ev) {
            a.SetEvent(ev);
            a.CloseHandle(ev);
        }
    }
    a.ExitProcess(0);
    return 0;   // 不可达
}

