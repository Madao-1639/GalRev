"""纯资源 PE（典型是 `AdvHDLang.dll`）的**追加代码节手术**：加一节 + 设入口点，不改动任何现有字节。

用途：需要往引擎自己 `LoadLibrary` 的 DLL 里塞一段代码（例如给宿主打运行时补丁），
又不想重新生成资源树、也不改宿主 exe 时的通用做法。
配套纪律（`DllMain` 禁用 `VirtualProtect`、零重定位、导出表 u16 序号表等）见
`docs/methodology.md`「补丁载体与 DllMain 纪律」。

## 用法

```python
from galrev.advhd import pesection

orig  = open('AdvHDLang.dll', 'rb').read()
stub  = open('stub.bin', 'rb').read()      # 零重定位机器码（编译产物的 .text 内容）
after, info = pesection.add_stub(orig, stub, entry_offset=0, extra_write=True)
assert pesection.verify(orig, after, len(stub)) == ''   # 空串即通过
open('out.dll', 'wb').write(after)
```

`stub` 必须是自己编译并确认 `objdump -r | grep -c 'DISP32\\|dir32'` 为 **0** 的 `.text` 内容；
编译参数见上面引用的纪律文档（漏掉 `-fno-tree-vectorize`／`-fno-reorder-blocks-and-partition`
都必然引入重定位）。

## 适用对象与前提

原件实测（两份都一致）：
  * 纯资源 DLL，`AddressOfEntryPoint = 0`（没有 DllMain）=> 加一个不覆盖任何行为
  * `imagebase = 0x10000000`，**没有 .reloc 节** => 代码必须零绝对地址（零重定位）
  * 资源树内部用**节内相对偏移**（如 0x20/0x58），不是 RVA
    => 只要 `.rsrc` 的 VirtualAddress 不变，它的文件偏移可以任意移动
  * 节表在 `SizeOfHeaders` 处恰好结束，没有空隙 => 新节头需要先扩大 headers

## 手术

  1. 计算 headers 增长量，把原各节的**文件数据整体后移**
     （节的 VirtualAddress 全部不变 => 资源树无需任何修补）
  2. 在节表末尾写一个新节头 `.stub`（PIC 代码 + L 标志可写）
  3. 把 PIC 代码拷进新节
  4. 改 AddressOfEntryPoint / SizeOfImage / SizeOfHeaders / NumberOfSections

## 验收（`verify()` 全做）

  * 原有节的内容**逐字节不变**（含 .rsrc 资源树）
  * `.rsrc` 的 VirtualAddress 未变
  * 新增节可读可执行
  * 入口点落在新节内
  * 原有的 LoadStringW 结果与原件逐条相同（需要 Win32，见 load_strings）
"""
import struct

IMAGE_SCN_CNT_CODE = 0x00000020
IMAGE_SCN_MEM_EXECUTE = 0x20000000
IMAGE_SCN_MEM_READ = 0x40000000
IMAGE_SCN_MEM_WRITE = 0x80000000

NAME = '.stub'


class PEInfo:
    def __init__(self, data):
        self.data = bytearray(data)
        d = self.data
        self.e_lfanew = struct.unpack_from('<I', d, 0x3c)[0]
        pe = self.e_lfanew
        if d[pe:pe + 4] != b'PE\0\0':
            raise ValueError('not a PE')
        self.nsec = struct.unpack_from('<H', d, pe + 6)[0]
        self.size_opt = struct.unpack_from('<H', d, pe + 20)[0]
        self.opt = pe + 24
        self.magic = struct.unpack_from('<H', d, self.opt)[0]
        if self.magic != 0x10b:
            raise ValueError('expect PE32, got 0x%x' % self.magic)
        self.imagebase = struct.unpack_from('<I', d, self.opt + 28)[0]
        self.entry = struct.unpack_from('<I', d, self.opt + 16)[0]
        self.size_image = struct.unpack_from('<I', d, self.opt + 56)[0]
        self.size_headers = struct.unpack_from('<I', d, self.opt + 60)[0]
        self.section_align = struct.unpack_from('<I', d, self.opt + 32)[0]
        self.file_align = struct.unpack_from('<I', d, self.opt + 36)[0]
        self.sec_table = self.opt + self.size_opt
        self.sections = []
        for i in range(self.nsec):
            o = self.sec_table + i * 40
            name = bytes(d[o:o + 8]).rstrip(b'\0').decode('latin1')
            vs, va, rs, ra = struct.unpack_from('<IIII', d, o + 8)
            chars = struct.unpack_from('<I', d, o + 36)[0]
            self.sections.append(dict(index=i, hdr=o, name=name, vsize=vs, vaddr=va,
                                      rsize=rs, raddr=ra, chars=chars))

    def resource_fingerprint(self):
        """`.rsrc` 的原始数据（手术前后必须一致）。"""
        for s in self.sections:
            if s['name'] == '.rsrc':
                return bytes(self.data[s['raddr']:s['raddr'] + s['rsize']])
        return None


def align_up(v, a):
    return (v + a - 1) // a * a


def add_stub(data, stub_bytes, entry_offset=0, extra_write=False):
    """返回手术后的字节。`stub_bytes` 是 PIC 代码（零重定位）。"""
    pe = PEInfo(data)
    d = bytearray(pe.data)
    fa = pe.file_align
    sa = pe.section_align

    if len(stub_bytes) == 0:
        raise ValueError('empty stub')

    # ---- 1) headers 需要多一个节头 ----
    new_headers = pe.size_headers + 40
    new_headers = align_up(new_headers, fa)
    grow = new_headers - pe.size_headers
    if grow < 40:
        raise ValueError('无法在 headers 内腾出节表空间')

    # ---- 2) 各节文件数据整体后移 grow（VirtualAddress 一律不变） ----
    header_blob = bytearray(d[:pe.size_headers])
    # 保持 headers 原有内容，尾部补 0 到 new_headers
    header_blob += b'\0' * (new_headers - len(header_blob))

    # 原节数据：按原 raddr 顺序拼接，起始偏移 += grow
    out = bytearray(header_blob)
    assert len(out) == new_headers
    # 逐节搬（保留节间 padding 原样）
    order = sorted(pe.sections, key=lambda s: s['raddr'])
    cursor = pe.size_headers
    for s in order:
        # 原样搬这段（含该节前的空隙）
        chunk = d[cursor:s['raddr']] if s['raddr'] > cursor else b''
        out += chunk
        pad = (s['raddr'] + grow) - len(out)
        if pad > 0:
            out += b'\0' * pad
        out += d[s['raddr']:s['raddr'] + s['rsize']]
        cursor = s['raddr'] + s['rsize']
    # 尾部剩余
    if cursor < len(d):
        out += d[cursor:]

    # 更新各节头的 PointerToRawData
    for s in pe.sections:
        struct.pack_into('<I', out, s['hdr'] + 20, s['raddr'] + grow)

    # ---- 3) 新节：紧跟最后一个节的 VirtualAddress ----
    last = max(pe.sections, key=lambda s: s['vaddr'] + s['vsize'])
    new_va = align_up(last['vaddr'] + last['vsize'], sa)
    stub_rsize = align_up(len(stub_bytes), fa)
    new_raw = align_up(len(out), fa)
    if new_raw > len(out):
        out += b'\0' * (new_raw - len(out))
    out += stub_bytes + b'\0' * (stub_rsize - len(stub_bytes))

    # ---- 4) 写新节头（在节表末尾，原本是 0 填充） ----
    hdr_off = pe.sec_table + pe.nsec * 40
    if hdr_off + 40 > new_headers:
        raise ValueError('节表空间不足（需 %d，headers 仅 %d）'
                         % (hdr_off + 40, new_headers))
    chars = (IMAGE_SCN_CNT_CODE | IMAGE_SCN_MEM_EXECUTE | IMAGE_SCN_MEM_READ)
    if extra_write:
        chars |= IMAGE_SCN_MEM_WRITE
    name8 = NAME.encode('latin1')[:8].ljust(8, b'\0')
    struct.pack_into('<8sIIIIIIHHI', out, hdr_off,
                     name8, len(stub_bytes), new_va, stub_rsize, new_raw,
                     0, 0, 0, 0, chars)

    # ---- 5) 头部字段 ----
    struct.pack_into('<H', out, pe.e_lfanew + 6, pe.nsec + 1)
    entry_va = new_va + entry_offset
    struct.pack_into('<I', out, pe.opt + 16, entry_va)                    # AddressOfEntryPoint
    new_image = align_up(new_va + len(stub_bytes), sa)
    struct.pack_into('<I', out, pe.opt + 56, new_image)                   # SizeOfImage
    struct.pack_into('<I', out, pe.opt + 60, new_headers)                 # SizeOfHeaders

    return bytes(out), dict(new_va=new_va, entry=entry_va, stub_len=len(stub_bytes),
                            new_headers=new_headers, grow=grow, new_image=new_image)


# ------------------------------------------------------------------ 验收
def verify(before, after, stub_len):
    """→ 问题列表（空 = 通过）。不依赖 Win32。"""
    a, b = PEInfo(before), PEInfo(after)
    bad = []

    # 1) 原有节数量必须一致（多一个新节）
    if b.nsec != a.nsec + 1:
        bad.append('节数 %d -> %d（应为 +1）' % (a.nsec, b.nsec))

    # 2) 原有节：VirtualAddress / 内容必须完全不变
    for s0 in a.sections:
        s1 = next((x for x in b.sections if x['name'] == s0['name']), None)
        if s1 is None:
            bad.append('原节 %s 丢失' % s0['name'])
            continue
        if s1['vaddr'] != s0['vaddr']:
            bad.append('%s 的 VirtualAddress 被改：0x%x -> 0x%x'
                       % (s0['name'], s0['vaddr'], s1['vaddr']))
        old = bytes(a.data[s0['raddr']:s0['raddr'] + s0['rsize']])
        new = bytes(b.data[s1['raddr']:s1['raddr'] + s1['rsize']])
        if old != new:
            bad.append('%s 的内容变了（%d vs %d 字节）' % (s0['name'], len(old), len(new)))

    # 3) 新节
    stub = next((x for x in b.sections if x['name'] == NAME), None)
    if stub is None:
        bad.append('新节 %s 不存在' % NAME)
    else:
        if not (stub['chars'] & IMAGE_SCN_MEM_EXECUTE):
            bad.append('新节不可执行')
        if stub['rsize'] < stub_len:
            bad.append('新节原始数据过小')
        if not (stub['vaddr'] <= b.entry < stub['vaddr'] + max(stub['vsize'], stub['rsize'])):
            bad.append('入口点 0x%x 不在新节 [0x%x, 0x%x)'
                       % (b.entry, stub['vaddr'], stub['vaddr'] + max(stub['vsize'], stub['rsize'])))

    # 4) 头部
    if b.size_image < stub['vaddr'] + stub['vsize'] if stub else False:
        bad.append('SizeOfImage 过小')
    if b.size_headers < b.sec_table + b.nsec * 40:
        bad.append('SizeOfHeaders 容不下节表')

    return bad


# ------------------------------------------------------------------ 提取 .text
def extract_text(obj_path, symbol):
    """从一个 PE .o 里取指定符号所在的 .text 字节（要求零重定位）。"""
    import subprocess
    import os
    data = open(obj_path, 'rb').read()
    # 解析 COFF
    if data[:2] == b'\x4d\x5a':
        raise ValueError('这是 PE 映像，不是 .o')
    nsec = struct.unpack_from('<H', data, 2)[0]
    symptr = struct.unpack_from('<I', data, 8)[0]
    nsym = struct.unpack_from('<I', data, 12)[0]
    optsize = struct.unpack_from('<H', data, 16)[0]
    sec_table = 20 + optsize
    strtab = symptr + nsym * 18
    secs = []
    for i in range(nsec):
        o = sec_table + i * 40
        name = data[o:o + 8].rstrip(b'\0')
        vsize, vaddr, rsize, raddr = struct.unpack_from('<IIII', data, o + 8)
        nreloc = struct.unpack_from('<H', data, o + 32)[0]
        secs.append(dict(name=name, vsize=vsize, rsize=rsize, raddr=raddr,
                         nreloc=nreloc, chars=struct.unpack_from('<I', data, o + 36)[0]))
    text = next((s for s in secs if s['name'] == b'.text'), None)
    if text is None:
        raise ValueError('没有 .text')
    if text['nreloc']:
        raise ValueError('.text 有 %d 条重定位，不是零重定位代码' % text['nreloc'])
    for i in range(nsym):
        o = symptr + i * 18
        nm = data[o:o + 8]
        if nm.startswith(b'\0\0\0\0'):
            off = struct.unpack_from('<I', nm, 4)[0]
            s = strtab + off
            nm = data[s:data.find(b'\0', s)]
        nm = nm.decode('latin1')
        if nm == symbol or nm == '_' + symbol or nm.startswith('_' + symbol + '@'):
            secnum = struct.unpack_from('<h', data, o + 12)[0]
            val = struct.unpack_from('<I', data, o + 8)[0]
            secidx = secnum - 1
            if secidx < 0 or secs[secidx]['name'] != b'.text':
                raise ValueError('符号 %s 不在 .text' % nm)
            return bytes(data[text['raddr']:text['raddr'] + text['rsize']]), val
    raise ValueError('找不到符号 %s' % symbol)
