"""导入表注入：让目标 exe 在入口点之前加载我们的 DLL。

## 为什么用导入表而不是改入口点

改 PE 入口点 + 手写 shellcode 的方案实测失败：

    STATUS_STACK_BUFFER_OVERRUN (0xC0000409)

因为 PyInstaller 的 exe 启用了 **Control Flow Guard**，它拦截所有**间接**
控制流转移（`jmp rax` / `call [mem]`）。而"跳回原入口"必然是间接转移，
目标地址又不可能预先登记进 CFG 位图。

导入表注入完全没有这个问题：它用的是 **Windows 加载器的原生机制**。

## 加载器的执行顺序（这是本方案成立的根本）

    1. 映射宿主 exe
    2. 按导入表逐个加载 DLL，并调用每个 DLL 的 DllMain(DLL_PROCESS_ATTACH)
    3. 把导入函数的地址填进宿主的 IAT
    4. **跳转到宿主入口点**（对 PyInstaller 来说是 bootloader 的 mainCRTStartup）

所以 DllMain 一定在 bootloader 开始工作**之前**执行，
也就覆盖了那 1.3 秒的窗口。

## 具体做法

在目标 exe 里追加：

    * 一个 `.kimp` 段：放新的导入表（原有项 + 我们的 DLL）+ 名字字符串
    * 把 `DataDirectory[IMAGE_DIRECTORY_ENTRY_IMPORT]` 指向新表

原导入表保持不动（旧项在新表里复制一份），bootloader 的其它逻辑不受影响。

## 关于 CFG

DLL 本身的代码由编译器生成，链接时会写入 CFG 位图，
所以 DLL 里的任何间接调用都是安全的。我们不需要动宿主 exe 的 CFG 设置。

## 关于校验和

PE 的 CheckSum 在 `DllCharacteristics` 未设置 `FORCE_INTEGRITY` 时
不参与加载校验。PyInstaller 的产物没有设这个位（实测 `0xC160`，
只含 ASLR/DEP/CFG/TSAWARE），所以改完把 CheckSum 置 0 是安全的。
稳妥起见这里仍然重算一遍。
"""

import struct

#: 新段名
SECTION_NAME = ".kimp"

#: 我们要注入的 DLL 名（放在 exe 同目录）
INJECT_DLL = "kaoji_inject.dll"

#: 导入表里"挂名"用的导出名。
#:
#: 加载器填 IAT 时需要这个符号存在；真正的初始化在 DllMain，
#: 这个函数**从不被调用**（见 inject_module.c 的说明）。
INJECT_FUNC = "KaojiInit"

IMAGE_DIRECTORY_ENTRY_IMPORT = 1
IMAGE_DIRECTORY_ENTRY_IAT = 12

#: 段属性
#:
#: ⚠ 必须带 `MEM_WRITE`(0x80000000)。
#:
#: 加载器在填导入表时会**写入 IAT**。段没有写权限时，加载失败或
#: 写保护触发访问违规（实测 0xC0000005）。
#:
#: 原始导入表所在的 `.rdata` 是只读的——那是因为链接器把 IAT 单独放在了
#: 可写段，或利用页属性在加载后临时放开。我们自己新建的段，
#: 直接给读写最省事，也不影响安全模型（这段本来就只有导入数据）。
SECTION_CHARS = 0x80000040   # INITIALIZED_DATA | READ | WRITE


def _align_up(v, a):
    return (v + a - 1) // a * a


def _calc_checksum(data, checksum_off):
    """按 PE 规范重算校验和。"""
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
    """最小 PE 解析器（只读我们需要的那几个字段）。"""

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
        self.is64 = (self.magic == 0x20B)
        self.sec_off = self.opt + self.optsize
        self.imagebase = struct.unpack_from(
            "<Q" if self.is64 else "<I", data, self.opt + 24)[0]
        self.sect_align = struct.unpack_from("<I", data, self.opt + 32)[0]
        self.file_align = struct.unpack_from("<I", data, self.opt + 36)[0]
        self.dd_off = self.opt + (112 if self.is64 else 96)

    def sections(self):
        out = []
        for i in range(self.nsec):
            o = self.sec_off + i * 40
            name = self.data[o:o + 8].rstrip(b"\0").decode("latin1")
            vsize, vaddr = struct.unpack_from("<II", self.data, o + 8)
            rawsize, rawptr = struct.unpack_from("<II", self.data, o + 16)
            out.append((name, vaddr, vsize, rawptr, rawsize, o))
        return out

    def rva_to_off(self, rva):
        for _n, va, vs, rp, rs, _o in self.sections():
            if va <= rva < va + max(vs, rs):
                return rp + (rva - va)
        return None

    def import_dir(self):
        return struct.unpack_from("<II", self.data, self.dd_off + 8 * IMAGE_DIRECTORY_ENTRY_IMPORT)


def _read_existing_imports(pe):
    """把现有导入表读成 (dll名, [函数名或序号]) 列表。"""
    rva, size = pe.import_dir()
    if not rva or not size:
        return []
    off = pe.rva_to_off(rva)
    if off is None:
        return []
    out = []
    while True:
        desc = pe.data[off:off + 20]
        if len(desc) < 20 or desc == b"\0" * 20:
            break
        oft, _ts, _fwd, name_rva, iat_rva = struct.unpack("<IIIII", desc)
        if not name_rva:
            break
        noff = pe.rva_to_off(name_rva)
        if noff is None:
            break
        end = pe.data.find(b"\0", noff)
        dll = pe.data[noff:end].decode("latin1")
        funcs = []
        # 64 位用 8 字节 thunk，32 位用 4 字节
        step = 8 if pe.is64 else 4
        fmt = "<Q" if pe.is64 else "<I"
        toff = pe.rva_to_off(oft or iat_rva)
        if toff is not None:
            i = 0
            while True:
                th = struct.unpack_from(fmt, pe.data, toff + i * step)[0]
                if th == 0:
                    break
                if th >> (63 if pe.is64 else 31):
                    funcs.append(("ord", th & 0xFFFF))
                else:
                    ho = pe.rva_to_off(th & 0x7FFFFFFF)
                    if ho is None:
                        break
                    e2 = pe.data.find(b"\0", ho + 2)
                    funcs.append(("name", pe.data[ho + 2:e2].decode("latin1")))
                i += 1
        out.append((dll, funcs))
        off += 20
    return out


def inject_import(exe_path, dll_name=INJECT_DLL, func_name=INJECT_FUNC):
    """把 `dll_name!func_name` 追加到目标 exe 的导入表里。

    :return: `(ok, message)`

    ## 关键设计：**原表项不动，只追加一项**

    第一版是"把原有三项复制到新段、整体搬到新段"。结构上完全正确
    （ILT/IAT/DLL 名都能解析），但实测崩溃：

        BEX64 / 0xC0000005，偏移固定落在 .rdata 的字符串表处

    根源在于**原 IAT 的位置有别的代码依赖**：加载器按
    `DataDirectory[IAT]` 处理页保护，原 IAT 在 `.rdata` 里，
    一旦搬走这套地址映射就断了。这类隐式依赖从 PE 头看不出来。

    所以改成**最小改动**：

        * 原三项描述符原样照抄（OFT/IAT 仍指向老地址，等于"引用"）
        * 只为自己的 DLL 新建 ILT / IAT / 名字
        * 导入表本身搬进新段（原表只有 4 槽，后面紧邻其它数据，没有空位）

    原有的一切地址都不变，只是表里多了第四项。
    """
    try:
        with open(exe_path, "rb") as f:
            data = bytearray(f.read())
    except OSError as e:
        return False, "读取失败：%r" % (e,)

    try:
        pe = _PE(bytes(data))
    except ValueError as e:
        return False, str(e)

    if not pe.is64:
        return False, "只支持 x64（当前 PE32）"

    # ---- 读原始描述符（保留原始 OFT/IAT 指针）----
    imp_rva, imp_size = pe.import_dir()
    if not imp_rva or not imp_size:
        return False, "目标没有导入表，无法追加"

    raw_off = pe.rva_to_off(imp_rva)
    if raw_off is None:
        return False, "导入表不在任何段内"

    raw_descs = []
    p = raw_off
    while True:
        d = pe.data[p:p + 20]
        if len(d) < 20 or d == b"\0" * 20:
            break
        oft, ts, fwd, name_rva, iat_rva = struct.unpack("<IIIII", d)
        if not name_rva:
            break
        noff = pe.rva_to_off(name_rva)
        dll = (pe.data[noff:pe.data.find(b"\0", noff)].decode("latin1")
               if noff else "")
        if dll.lower() == dll_name.lower():
            return True, "已注入过，跳过"
        raw_descs.append((oft, ts, fwd, name_rva, iat_rva))
        p += 20

    if not raw_descs:
        return False, "原导入表为空"
    if pe.nsec >= 96:
        return False, "段表已满"

    # ---- 新段 RVA ----
    secs = pe.sections()
    last_end = max(va + max(vs, rs) for _n, va, vs, _rp, rs, _o in secs)
    new_rva = _align_up(last_end, pe.sect_align)

    step = 8

    # ---- 段内布局 ----
    desc_bytes = 20 * (len(raw_descs) + 2)      # 原有 + 我们 + 终止

    our_ilt_off = desc_bytes
    our_iat_off = our_ilt_off + 2 * step        # 1 项 + 终止项
    cursor = our_iat_off + 2 * step

    hintname = struct.pack("<H", 0) + func_name.encode("latin1") + b"\0"
    hintname += b"\0" * ((-len(hintname)) % 2)
    hintname_off = cursor
    cursor += len(hintname)

    dllname = dll_name.encode("latin1") + b"\0"
    dllname += b"\0" * ((-len(dllname)) % 2)
    dllname_off = cursor
    cursor += len(dllname)

    total = cursor
    seg = bytearray(total)

    seg[hintname_off:hintname_off + len(hintname)] = hintname
    seg[dllname_off:dllname_off + len(dllname)] = dllname

    entry_va = new_rva + hintname_off
    struct.pack_into("<Q", seg, our_ilt_off, entry_va)
    struct.pack_into("<Q", seg, our_ilt_off + step, 0)
    struct.pack_into("<Q", seg, our_iat_off, entry_va)
    struct.pack_into("<Q", seg, our_iat_off + step, 0)

    # 原项原样照抄
    o = 0
    for oft, ts, fwd, name_rva, iat_rva in raw_descs:
        struct.pack_into("<IIIII", seg, o, oft, ts, fwd, name_rva, iat_rva)
        o += 20

    # 我们的一项
    struct.pack_into("<IIIII", seg, o,
                     new_rva + our_ilt_off, 0, 0,
                     new_rva + dllname_off,
                     new_rva + our_iat_off)
    # 终止项已全 0

    # ---- 追加到文件 ----
    rawsize = _align_up(total, pe.file_align)
    pad = (-len(data)) % pe.file_align
    data += b"\0" * pad
    raw_ptr = len(data)
    data += seg + b"\0" * (rawsize - total)

    entry = bytearray(40)
    entry[0:8] = SECTION_NAME.encode().ljust(8, b"\0")
    struct.pack_into("<I", entry, 8, total)
    struct.pack_into("<I", entry, 12, new_rva)
    struct.pack_into("<I", entry, 16, rawsize)
    struct.pack_into("<I", entry, 20, raw_ptr)
    struct.pack_into("<I", entry, 36, SECTION_CHARS)
    so = pe.sec_off + pe.nsec * 40
    data[so:so + 40] = entry

    # ---- 更新 PE 头 ----
    struct.pack_into("<H", data, pe.e + 6, pe.nsec + 1)
    struct.pack_into("<I", data, pe.dd_off + 8 * IMAGE_DIRECTORY_ENTRY_IMPORT,
                     new_rva)
    struct.pack_into("<I",
                     data, pe.dd_off + 8 * IMAGE_DIRECTORY_ENTRY_IMPORT + 4,
                     20 * (len(raw_descs) + 1))

    # IAT 目录：**保持原值不动**。
    #
    # ⚠ 这里跳过了一个很诱人的错误做法：把目录范围改成
    #   "原范围 ∪ 新范围"。
    #
    #   原范围是 0x2F000-0x2F410（1040 字节），我们的新 IAT 在 0x5C000 之后。
    #   取并集 = 0x2F000-0x5C084，**18 万字节**——把 `.rdata` 中间那一大片
    #   完全无关的数据全圈进来了。加载器会按这个范围逐个"恢复页保护"，
    #   把那些本来只读的数据当成 IAT 处理，直接崩溃
    #   （BEX64 / 0xC0000005）。实测就是这个原因，而且崩溃偏移固定在
    #   .rdata 的字符串表处，完全看不出和 IAT 有关。
    #
    #   正确认识：`DataDirectory[IAT]` 的作用是**提示加载器哪段内存要改成可写**。
    #   我们新段的属性里已经带了 `MEM_WRITE`（见 SECTION_CHARS），
    #   加载器按段属性就能写 IAT，不需要这个目录再指一遍。
    #   原目录保持原样，既有行为完全不变。

    size_image = _align_up(new_rva + total, pe.sect_align)
    struct.pack_into("<I", data, pe.opt + 56, size_image)

    csum_off = pe.opt + 64
    struct.pack_into("<I", data, csum_off, 0)
    struct.pack_into("<I", data, csum_off, _calc_checksum(data, csum_off))

    try:
        with open(exe_path, "wb") as f:
            f.write(data)
    except OSError as e:
        return False, "写入失败：%r" % (e,)

    return True, ("已注入 %s!%s（新段 %s @0x%X，沿用原 %d 项）"
                  % (dll_name, func_name, SECTION_NAME, new_rva,
                     len(raw_descs)))
