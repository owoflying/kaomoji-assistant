"""把单实例守护代码（无 CRT、无导入表的机器码）打进 exe 本体。

## 目标

用户要求：**不靠外部 DLL、不释放文件**，单实例逻辑要长在 exe 里。

## 做法

1. 用 MSVC 把 `launcher/inject_entry.c` 编译、链接成一个**最小 stub exe**
   （`/NODEFAULTLIB`，无导入表、无重定位，全部 RIP 相对寻址）。
2. 从 stub 里取 `.text`（代码）和 `.rdata`（字符串常量）。
3. 在目标 exe 末尾追加新段 `.kentry`：
       [入口桩 31 字节][.text][.rdata]
4. 把 PE 的 `AddressOfEntryPoint` 指向新段开头的**入口桩**。
5. 入口桩做三件事：
       - 调 `KaojiDecide()` —— 抢单实例锁
       - 返回 1（可以启动）→ 恢复 RSP → `jmp` 原入口
       - 返回 0 → `int3`（防御；正常路径 KaojiDecide 直接 ExitProcess）

## 为什么用入口桩而不是直接让 KaojiDecide 当入口

`KaojiDecide` 自己有栈帧（push 非易失寄存器 + sub rsp）。如果让它当入口、
在函数中间 `jmp` 到原入口，**RSP 还带着它的栈帧**，原入口的 `ret` 会取到
错误地址而崩溃。入口桩在调完 `KaojiDecide` 后把 RSP 复原成 loader 进入时的
值再跳转，原入口看到的栈状态与正常启动完全一致。

## 约束

* **不修改 PyInstaller bootloader 本身**，只改入口点 RVA + 追加段。
* 追加段必须**可执行**（DEP）。
* 不改原段，只在文件末尾追加；节头表若没空间则失败（不硬来）。
* 幂等：已存在 `.kentry` 段就跳过。
"""
import struct

SECTION_NAME = ".kentry"
SECTION_CHARS = 0x60000020   # CODE | EXECUTE | READ

#: 入口桩占位长度（下面 _entry_stub 实际生成 31 字节）
_ENTRY_STUB_LEN = 32


def _align_up(v, a):
    return (v + a - 1) // a * a


def _calc_checksum(data, checksum_off):
    s = 0
    n = len(data)
    for i in range(0, n - 1, 2):
        if i == checksum_off or i == checksum_off + 2:
            continue
        s += struct.unpack_from("<H", data, i)[0]
    if n % 2:
        s += data[-1]
    s = (s & 0xFFFF) + (s >> 16)
    s = (s & 0xFFFF) + (s >> 16)
    return (s + n) & 0xFFFFFFFF


class _PE:
    def __init__(self, data):
        self.data = data
        if data[:2] != b"MZ":
            raise ValueError("不是 PE 文件")
        self.e = struct.unpack_from("<I", data, 0x3C)[0]
        if data[self.e:self.e + 4] != b"PE\0\0":
            raise ValueError("PE 签名错误")
        self.machine, self.nsec = struct.unpack_from("<HH", data, self.e + 4)
        self.optsize = struct.unpack_from("<H", data, self.e + 20)[0]
        self.opt = self.e + 24
        self.magic = struct.unpack_from("<H", data, self.opt)[0]
        if self.magic != 0x20B:
            raise ValueError("只支持 PE32+（64 位）")
        self.is64 = True
        self.sec_off = self.opt + self.optsize
        self.imagebase = struct.unpack_from("<Q", data, self.opt + 24)[0]
        self.sect_align = struct.unpack_from("<I", data, self.opt + 32)[0]
        self.file_align = struct.unpack_from("<I", data, self.opt + 36)[0]
        self.size_of_image = struct.unpack_from("<I", data, self.opt + 56)[0]
        self.size_of_headers = struct.unpack_from("<I", data, self.opt + 60)[0]
        self.dd_off = self.opt + 112
        self.entry = struct.unpack_from("<I", data, self.opt + 16)[0]

    def sections(self):
        out = []
        for i in range(self.nsec):
            o = self.sec_off + i * 40
            name = self.data[o:o + 8].rstrip(b"\0").decode("latin1")
            vsize, vaddr = struct.unpack_from("<II", self.data, o + 8)
            rawsize, rawptr = struct.unpack_from("<II", self.data, o + 16)
            chars = struct.unpack_from("<I", self.data, o + 36)[0]
            out.append((name, vaddr, vsize, rawptr, rawsize, o, chars))
        return out

    def rva_to_off(self, rva):
        for _n, va, vs, rp, rs, _o, _c in self.sections():
            if va <= rva < va + max(vs, rs):
                return rp + (rva - va)
        return None


def _stub_symbols(stub_path):
    """读 stub exe 的导出表，返回 {符号名: RVA}。"""
    d = open(stub_path, "rb").read()
    pe = _PE(d)
    exp_rva = struct.unpack_from("<I", d, pe.dd_off)[0]
    off = pe.rva_to_off(exp_rva)
    n_names = struct.unpack_from("<I", d, off + 0x18)[0]
    funcs_rva = struct.unpack_from("<I", d, off + 0x1C)[0]
    names_rva = struct.unpack_from("<I", d, off + 0x20)[0]
    ords_rva = struct.unpack_from("<I", d, off + 0x24)[0]
    fno = pe.rva_to_off(funcs_rva)
    nno = pe.rva_to_off(names_rva)
    ono = pe.rva_to_off(ords_rva)
    syms = {}
    for i in range(n_names):
        nr = struct.unpack_from("<I", d, nno + 4 * i)[0]
        no = pe.rva_to_off(nr)
        nm = d[no:d.find(b"\0", no)].decode("latin1")
        oi = struct.unpack_from("<H", d, ono + 2 * i)[0]
        fr = struct.unpack_from("<I", d, fno + 4 * oi)[0]
        syms[nm] = fr
    return pe, syms, d


def _entry_stub(call_target_rva, jmp_target_rva, stub_rva):
    """生成 31 字节入口桩。

    :param call_target_rva: 要调用的 KaojiDecide 的 RVA
    :param jmp_target_rva: 放行时跳去的原入口 RVA
    :param stub_rva: 入口桩自身的 RVA（算相对位移用）

    汇编（Intel 语法）::

        push rbx                 ; 53
        mov  rbx, rsp            ; 48 89 E3
        and  rsp, -16            ; 48 83 E4 F0
        sub  rsp, 0x20           ; 48 83 EC 20
        call KaojiDecide         ; E8 rel32
        mov  rsp, rbx            ; 48 89 DC
        pop  rbx                 ; 5B
        test eax, eax            ; 85 C0
        jz   abort               ; 74 05  (跳过 jmp，落到 int3)
        jmp  orig_entry          ; E9 rel32
    abort:
        int3                     ; CC
    """
    # 字节偏移（逐条数出来，别凭感觉）：
    #   0  push rbx          (1)
    #   1  mov rbx, rsp      (3)  → 4
    #   4  and rsp, -16      (4)  → 8
    #   8  sub rsp, 0x20     (4)  → 12
    #  12  call KaojiDecide  (5)  → 下一条在 17
    #  17  mov rsp, rbx      (3)  → 20
    #  20  pop rbx           (1)  → 21
    #  21  test eax, eax     (2)  → 23
    #  23  jz +5             (2)  → 25，跳去 30 的 int3
    #  25  jmp orig_entry    (5)  → 下一条在 30
    #  30  int3              (1)  → 31
    rel_call = call_target_rva - (stub_rva + 17)
    rel_jmp = jmp_target_rva - (stub_rva + 30)
    b = bytearray()
    b += b"\x53"                                   # push rbx
    b += b"\x48\x89\xE3"                           # mov rbx, rsp
    b += b"\x48\x83\xE4\xF0"                       # and rsp, -16
    b += b"\x48\x83\xEC\x20"                       # sub rsp, 0x20
    b += b"\xE8" + struct.pack("<i", rel_call)      # call KaojiDecide
    b += b"\x48\x89\xDC"                           # mov rsp, rbx
    b += b"\x5B"                                   # pop rbx
    b += b"\x85\xC0"                               # test eax, eax
    b += b"\x74\x05"                               # jz +5 → int3
    b += b"\xE9" + struct.pack("<i", rel_jmp)      # jmp orig_entry
    b += b"\xCC"                                   # int3
    assert len(b) == 31, len(b)
    return bytes(b)


def build_patch_bytes(stub_path, target_entry, target_imagebase,
                      new_rva_hint=0):
    """构造要写进目标 exe 的 `.kentry` 段内容。

    布局::

        [0 .. 32)          入口桩
        [32 .. 32+len(text))     .text
        [对齐 16]           .rdata

    :return: `(blob, entry_off)`，`entry_off` 恒为 0（入口点在段首）
    """
    pe, syms, d = _stub_symbols(stub_path)
    if "KaojiDecide" not in syms:
        raise ValueError("stub 缺少导出符号 KaojiDecide")

    secs = {s[0]: s for s in pe.sections()}
    if ".text" not in secs or ".rdata" not in secs:
        raise ValueError("stub 缺少 .text/.rdata 段")
    _tn, t_va, t_vs, t_rp, t_rs, _to, _tc = secs[".text"]
    _rn, r_va, r_vs, r_rp, r_rs, _ro, _rc = secs[".rdata"]

    text = d[t_rp:t_rp + t_rs]
    rdata = d[r_rp:r_rp + r_rs]

    # ⚠ 必须保持 stub 里 `.text` 与 `.rdata` 的**相对距离**不变。
    #
    # `.text` 里对 `.rdata`（字符串常量等）的引用是 RIP 相对寻址：
    #
    #     lea rcx, [rip + disp]      ; disp = 目标 - 下一条指令
    #
    # 编译器按 stub 内的地址算出 disp。如果搬进新段后两段的相对距离变了，
    # 这些 disp 全部指偏 —— 取到的是错误字符串，甚至越界访问。
    #
    # 所以新段里的布局照抄 stub 的段地址布局：
    #
    #     blob 偏移 = 入口桩长度 + (stub RVA - .text 起始 RVA)
    #
    # 这样任何一段里的 RIP 相对引用都保持原值。
    off_text = _ENTRY_STUB_LEN
    rdata_delta = r_va - t_va
    off_rdata = off_text + rdata_delta
    if off_rdata < off_text + len(text):
        raise ValueError(
            "stub 的 .rdata 紧贴 .text（差 0x%X < .text 长度 0x%X），"
            "无法在保持相对距离的前提下摆放" % (rdata_delta, len(text)))
    total = off_rdata + len(rdata)
    blob = bytearray(total)
    blob[off_text:off_text + len(text)] = text
    blob[off_rdata:off_rdata + len(rdata)] = rdata

    def conv(rva):
        # stub 内任何落在 .text/.rdata 的 RVA → blob 内偏移
        return off_text + (rva - t_va)

    decide_off = conv(syms["KaojiDecide"])
    if decide_off is None:
        raise ValueError("KaojiDecide 不在可搬运段里")

    stub = _entry_stub(
        call_target_rva=new_rva_hint + decide_off,
        jmp_target_rva=target_entry,
        stub_rva=new_rva_hint)
    blob[0:len(stub)] = stub
    return bytes(blob), 0


def inject_entry(exe_path, stub_path, log=None):
    """给 exe 追加 `.kentry` 段并把入口点指向入口桩。

    做三件事：

        1. 追加 `.kentry` 段（入口桩 + stub 代码/数据 + 新 CFG 表）
        2. AddressOfEntryPoint → 入口桩
        3. 把入口桩登记进 CFG 函数表（否则 0xC0000409）

    :return: `(ok, message)`
    """
    d = bytearray(open(exe_path, "rb").read())
    pe = _PE(bytes(d))
    if any(s[0] == SECTION_NAME for s in pe.sections()):
        return False, "exe 已有 .kentry 段（已注入）"

    orig_entry = pe.entry
    secs = pe.sections()
    last = secs[-1]
    new_rva = _align_up(last[1] + max(last[2], last[4]), pe.sect_align)

    blob, entry_off = build_patch_bytes(
        stub_path, orig_entry, pe.imagebase, new_rva)

    # ---- CFG：复制旧函数表 + 追加新入口 ----
    lc_off = pe.rva_to_off(struct.unpack_from("<I", d, pe.dd_off + 8 * 10)[0])
    tbl_va = struct.unpack_from("<Q", d, lc_off + 0x80)[0]
    cnt = struct.unpack_from("<Q", d, lc_off + 0x88)[0]
    gf = struct.unpack_from("<I", d, lc_off + 0x90)[0]
    esz = 4 + ((gf >> 28) & 0xF)
    if not tbl_va or cnt == 0 or esz < 4:
        return False, "这个 exe 没有可用的 CFG 函数表"
    old_off = pe.rva_to_off(tbl_va - pe.imagebase)
    if old_off is None:
        return False, "CFG 表不在文件里"
    old_rows = [bytes(d[old_off + i * esz: old_off + (i + 1) * esz])
                for i in range(cnt)]
    new_row = bytearray(esz)
    struct.pack_into("<I", new_row, 0, new_rva + entry_off)

    blob = bytearray(blob)
    cfg_off = _align_up(len(blob), 16)
    blob += b"\0" * (cfg_off - len(blob))
    blob += b"".join(old_rows) + bytes(new_row)
    cfg_rva = new_rva + cfg_off

    # 回填 LOAD_CONFIG：新表 VA / 新 count
    struct.pack_into("<Q", d, lc_off + 0x80, pe.imagebase + cfg_rva)
    struct.pack_into("<Q", d, lc_off + 0x88, cnt + 1)

    # ---- 追加段到文件末尾 ----
    new_raw = _align_up(len(d), pe.file_align)
    raw_size = _align_up(len(blob), pe.file_align)
    if new_raw > len(d):
        d += b"\0" * (new_raw - len(d))
    d += bytes(blob) + b"\0" * (raw_size - len(blob))

    # ---- 节头 ----
    new_sh = pe.sec_off + pe.nsec * 40
    if new_sh + 40 > pe.size_of_headers:
        return False, "节头表无空间（SizeOfHeaders 不足）"
    nm = SECTION_NAME.encode("latin1").ljust(8, b"\0")
    struct.pack_into("<8sIIIIIIHHI", d, new_sh, nm,
                     len(blob), new_rva, raw_size, new_raw,
                     0, 0, 0, 0, SECTION_CHARS)
    struct.pack_into("<H", d, pe.e + 6, pe.nsec + 1)
    struct.pack_into("<I", d, pe.opt + 16, new_rva + entry_off)

    new_soi = _align_up(new_rva + len(blob), pe.sect_align)
    struct.pack_into("<I", d, pe.opt + 56, new_soi)

    cks = pe.opt + 64
    struct.pack_into("<I", d, cks, 0)
    struct.pack_into("<I", d, cks, _calc_checksum(d, cks))

    open(exe_path, "wb").write(d)
    return True, ("已注入入口点前置代码：新段 %s @0x%X（%d 字节），"
                  "入口 0x%X→0x%X，CFG 表已登记（%d→%d）"
                  % (SECTION_NAME, new_rva, len(blob), orig_entry,
                     new_rva + entry_off, cnt, cnt + 1))
