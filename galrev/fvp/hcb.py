"""FVP `.hcb` 脚本容器：解析 / 指令扫描 / 附加区遍历 / 等长替换。

容器布局（见 `docs/engines/fvp/file-formats.md`）::

    [u32 code_size][code: 0x04 .. code_size][header: code_size .. EOF]
    header = u32 entry
             + u8 unknown[6]
             + pascal 标题（单字节长度）
             + u16 sysimport 个数 + 每项 pascal 字符串
             + u16 终止符
    [extra]  header 之后若还有字节，即第三方产物追加的数据

## 为什么扫描要跟随 trampoline

第三方汉化常把长字符串挪到附加区，原地只留一条跳转：指令流里出现
`jmp <附加区>`，附加区该处是 `pushstring ...` 紧跟一条 `jmp` 跳回代码区。
原地残留的旧字符串字节不再是任何指令的起点，纯线性扫描会在那里撞到未知
opcode（实测语料：4307 处外移，代码区留下 49 字节无法解析的尾巴）。

因此 `iter_ops()` 只跟进**「`pushstring` + `jmp` 回代码区」**这一种两指令形态。
同一份附加区里也可能存在真实的注入代码块，它的跳转若一并跟进就会与代码区
互相跳转成环；那些块由 `trailer_ops()` 单独遍历。

## 写操作的边界

所有跳转/调用的操作数是**文件内绝对偏移**，因此本模块只提供**等长替换**
（`replace_same_len`）。需要放更多逻辑时用 `galrev.fvp.asm` 的追加代码块，
它同样不改 `code_size`。

`stray_bytes` / `coverage()` 是给调用方自查用的：判断「扫描器在这个文件上
是否自洽」，正确判据是与基线脚本比对，而不是要求 stray 归零（官方产物本身
就带无法解析的尾巴）。
"""

import struct

# opcode -> (名字, 参数宽度字节数)。0x0E 是变长字符串，宽度记 -1。
# 参数宽度 0 表示无参数。命名对齐 rfvp 的 mnemonic；0x25 / 0x27 保留
# 「数值 + 参数宽度」不动，语义标注见下方 SEMANTICS_NOTE。
OPCODES = {
    0x00: ("nop", 0),
    0x01: ("init_stack", 2),
    0x02: ("call", 4),
    0x03: ("syscall", 2),
    0x04: ("ret", 0),
    0x05: ("retv", 0),
    0x06: ("jmp", 4),
    0x07: ("jz", 4),
    0x08: ("push_nil", 0),
    0x09: ("push_true", 0),
    0x0A: ("push_i32", 4),
    0x0B: ("push_i16", 2),
    0x0C: ("push_i8", 1),
    0x0D: ("push_f32", 4),
    0x0E: ("push_string", -1),
    0x0F: ("push_global", 2),
    0x10: ("push_stack", 1),
    0x11: ("push_global_table", 2),
    0x12: ("push_local_table", 1),
    0x13: ("push_top", 0),
    0x14: ("push_return", 0),
    0x15: ("pop_global", 2),
    0x16: ("pop_stack", 1),
    0x17: ("pop_global_table", 2),
    0x18: ("pop_local_table", 1),
    0x19: ("neg", 0),
    0x1A: ("add", 0),
    0x1B: ("sub", 0),
    0x1C: ("mul", 0),
    0x1D: ("div", 0),
    0x1E: ("mod", 0),
    0x1F: ("bit_test", 0),
    0x20: ("and", 0),
    0x21: ("or", 0),
    0x22: ("set_e", 0),
    0x23: ("set_ne", 0),
    0x24: ("set_g", 0),
    0x25: ("set_ge", 0),
    0x26: ("set_l", 0),
    0x27: ("set_le", 0),
}

# 0x25 / 0x27 的助记名与 rfvp 源码里的枚举名相反，这里按**行为**命名：
#   rfvp 的 `Opcode::SetLE = 0x25` 实际行为是 `a >= b`，`Opcode::SetGE = 0x27`
#   实际行为是 `a <= b`（源码里两处 NOTE 自认命名出错）。按源码枚举名读脚本会
#   把条件判断方向读反，且不报错。
SEMANTICS_NOTE = "0x25 = a >= b，0x27 = a <= b（与 rfvp 枚举名相反）"

# 参数是文件内绝对偏移的指令（写回时必须逐个重算）
ABS_TARGET_OPS = (0x02, 0x06, 0x07)

# header 的 `game_mode` → 虚拟游戏分辨率。未列出的 mode 一律 640×480。
SCREEN_SIZES = {
    0: (640, 480), 1: (800, 600), 2: (1024, 768), 3: (1280, 960),
    4: (1600, 1200), 5: (640, 480), 6: (1024, 576), 7: (1024, 640),
    8: (1280, 720), 9: (1280, 800), 10: (1440, 810), 11: (1440, 900),
    12: (1680, 945), 13: (1680, 1050), 14: (1920, 1080), 15: (1920, 1200),
}


class HcbFormatError(Exception):
    pass


class Hcb:
    """`.hcb` 容器。`data` 是整份文件的可变字节串。"""

    def __init__(self, data):
        self.data = bytearray(data)
        self.code_size = struct.unpack_from("<I", self.data, 0)[0]
        if not 0x10 < self.code_size <= len(self.data):
            raise HcbFormatError(
                f"code_size 越界: {self.code_size:#x} (文件 {len(self.data):#x})")
        self.stray_bytes = []
        self.external_targets = set()
        self.stray_trailer = []
        self._scanned = False
        self._parse_header()

    @classmethod
    def from_file(cls, path):
        with open(path, "rb") as f:
            return cls(f.read())

    def save(self, path):
        with open(path, "wb") as f:
            f.write(self.data)

    # ---------- 头部 ----------

    def _parse_header(self):
        p = self.code_size
        self.entry = struct.unpack_from("<I", self.data, p)[0]
        p += 4
        # 6 字节不是填充：是两个全局分区大小 + 两个分辨率相关字节
        self.non_volatile_globals = struct.unpack_from("<H", self.data, p)[0]
        self.volatile_globals = struct.unpack_from("<H", self.data, p + 2)[0]
        self.game_mode = self.data[p + 4]
        self.game_mode_reserved = self.data[p + 5]
        p += 6
        n = self.data[p]
        self.title = bytes(self.data[p + 1:p + 1 + n])
        p += 1 + n
        count = struct.unpack_from("<H", self.data, p)[0]
        p += 2
        self.imports = []
        self.import_args = []
        for _ in range(count):
            args = self.data[p]
            ln = self.data[p + 1]
            self.imports.append(bytes(self.data[p + 2:p + 2 + ln])
                                .rstrip(b"\0").decode("ascii"))
            self.import_args.append(args)
            p += 2 + ln
        self.custom_syscall_count = struct.unpack_from("<H", self.data, p)[0]
        p += 2
        self.header_end = p
        # header 之后若还有字节，说明该文件追加了额外数据（第三方产物常见）
        self.extra = bytes(self.data[p:])

    # ---------- 全局分区 ----------

    @property
    def screen_size(self):
        """`game_mode` 对应的虚拟游戏分辨率；未知 mode 回退 640\xd7480。"""
        return SCREEN_SIZES.get(self.game_mode, (640, 480))

    def used_globals(self):
        """全脚本引用到的全局编号（含表）。

        参数宽度为 2 的全局类指令全算在内（push/pop_global、push/pop_global_table、
        push/pop_local_table），宁宽勿漏：分配空闲槽时多避开几个也无害。
        """
        used = set()
        for _, op, arg in self.iter_ops():
            if op in (0x0F, 0x11, 0x12, 0x15, 0x17, 0x18) and len(arg) == 2:
                used.add(struct.unpack("<H", arg)[0])
        return used

    def free_globals(self, start=256):
        """返回 `(free_nv, free_vol)` 两个可用编号列表，从 `start` 起往后扫。

        编号分两段：`[0, nv)` 持久、`[nv, nv+vol)` 每局重置。补丁需要跨存档
        保留的值必须落在持久段。开头之前（< start）保留给脚本自身。
        """
        nv, vol = self.non_volatile_globals, self.volatile_globals
        used = self.used_globals()
        free_nv = [x for x in range(start, nv) if x not in used]
        free_vol = [x for x in range(max(start, nv), nv + vol) if x not in used]
        return free_nv, free_vol

    def describe(self):
        w, h = self.screen_size
        bits = [
            f"size       {len(self.data):,}",
            f"code_size  {self.code_size:#x}  ({self.code_size:,})",
            f"entry      {self.entry:#x}",
            f"globals    {self.non_volatile_globals} persistent"
            f" + {self.volatile_globals} volatile",
            f"game_mode  {self.game_mode} ({w}\xd7{h})",
            f"title      {self.title!r}",
            f"imports    {len(self.imports)}"
            f"   custom {self.custom_syscall_count}",
            f"header_end {self.header_end:#x}   extra {len(self.extra):,} B",
        ]
        return "\n".join(bits)

    # ---------- 解码 ----------

    def _decode(self, p, end):
        """解析 p 处一条指令，返回 (op, 参数, 长度)；越界或未知 opcode 返回 None。"""
        if p < 0 or p + 1 > end:
            return None
        op = self.data[p]
        if op not in OPCODES:
            return None
        name, width = OPCODES[op]
        if width < 0:
            if p + 1 >= end:
                return None
            n = self.data[p + 1]
            if p + 2 + n > end:
                return None
            return op, bytes(self.data[p + 2:p + 2 + n]), 2 + n
        if p + 1 + width > end:
            return None
        return op, bytes(self.data[p + 1:p + 1 + width]), 1 + width

    def _trampoline(self, target):
        """识别「长串外移」形态：`push_string` 紧跟一条跳回 code 区的 `jmp`。

        只认这一种两指令形态，不跟任何别的进附加区的跳转 —— 注入代码块里也有
        `jmp` 指回代码区，那是真实代码，一并跟进会与代码区互相跳转成环。

        返回 (指令列表, 跳回目标)；形态不符返回 None。
        """
        first = self._decode(target, len(self.data))
        if first is None or first[0] != 0x0E:
            return None
        second = self._decode(target + first[2], len(self.data))
        if second is None or second[0] != 0x06 or second[2] != 5:
            return None
        back = struct.unpack("<I", second[1])[0]
        if not 4 <= back < self.code_size:
            return None
        return [(target, first[0], first[1]),
                (target + first[2], second[0], second[1])], back

    # ---------- 扫描 ----------

    def iter_ops(self):
        """线性扫描 code 区，遇到「长串外移」的 `jmp` 就跟进去（trampoline）。

        未知 opcode 处前移 1 字节继续，跳过的位置记在 ``self.stray_bytes``；
        指向附加区且不是外移形态的目标记在 ``self.external_targets``（注入代码块）。
        """
        p = 4
        end = self.code_size
        stray, external = [], set()
        while p < end:
            got = self._decode(p, end)
            if got is None:
                stray.append(p)
                p += 1
                continue
            op, arg, step = got
            if op == 0x06 and step == 5:
                target = struct.unpack("<I", arg)[0]
                if self.header_end <= target < len(self.data):
                    followed = self._trampoline(target)
                    if followed is not None:
                        ops, back = followed
                        for q, o, a in ops:
                            yield q, o, a
                        p = back
                        continue
                    external.add(target)
            yield p, op, arg
            p += step
        self.stray_bytes = stray
        self.external_targets = external
        self._scanned = True

    def trailer_ops(self):
        """遍历附加区里的**真实代码**（注入的追加块）。

        起点取 ``iter_ops()`` 记录的、**不是**外移形态的最早外部跳转目标；
        没有这种跳转时返回空列表，调用方据此判断「这份文件没有追加代码」。

        返回 ``[(offset, opcode, 参数)]``；扫描途中的未知 opcode 记在
        ``self.stray_trailer``。
        """
        if not self._scanned:
            list(self.iter_ops())
        targets = {t for t in self.external_targets
                   if (self._decode(t, len(self.data)) or (None,))[0] != 0x0E}
        if not targets:
            return []
        p, out, stray = min(targets), [], []
        while p < len(self.data):
            got = self._decode(p, len(self.data))
            if got is None:
                stray.append(p)
                p += 1
                continue
            out.append((p, got[0], got[1]))
            p += got[2]
        self.stray_trailer = stray
        return out

    def coverage(self):
        """扫描结果对 code 区的覆盖情况。

        返回 dict：

            covered    被指令覆盖的字节数
            total      code 区字节数（``code_size - 4``）
            gaps       未被任何指令覆盖的区间 [(start, end)]
            stray      未知 opcode 被前移 1 字节跳过的位置

        未外移长串的干净脚本这三个量分别是 total / 空 / 空；把长串挪到附加区
        的汉化产物则每处外移留下一个空洞，``len(gaps)`` 即外移处数，那些空洞
        里是原地残留的旧字符串字节，不是扫描失败。
        """
        spans = []
        for off, op, arg in self.iter_ops():
            if off >= self.code_size:
                continue
            step = 2 + len(arg) if op == 0x0E else 1 + OPCODES[op][1]
            spans.append((off, min(off + step, self.code_size)))
        spans.sort()
        covered, cursor, gaps = 0, 4, []
        for a, b in spans:
            if b <= cursor:
                continue
            if a > cursor:
                gaps.append((cursor, a))
            covered += b - max(a, cursor)
            cursor = max(cursor, b)
        if cursor < self.code_size:
            gaps.append((cursor, self.code_size))
        return {"covered": covered, "total": self.code_size - 4,
                "gaps": gaps, "stray": list(self.stray_bytes)}

    def verify_roundtrip(self):
        """把扫描出的 code 区指令逐条重编码，必须与原始字节逐字节相同。

        前 4 字节是 code_size 本身，不属于指令流。只有无 trampoline、无残留
        空洞的脚本才可能整体一致；带附加区的脚本请改用 `coverage()`，
        正确判据是与基线比对 ``gaps`` / ``stray`` 的数量，而不是要求归零。
        """
        out = bytearray()
        for off, op, arg in self.iter_ops():
            if off >= self.code_size:
                continue
            out.append(op)
            if op == 0x0E:
                out.append(len(arg))
            out += arg
        return bytes(out) == bytes(self.data[4:self.code_size])

    # ---------- 查询 ----------

    def strings(self):
        """所有 push_string 的位置与内容。"""
        return [(off, arg) for off, op, arg in self.iter_ops() if op == 0x0E]

    def syscalls(self):
        """所有 syscall 的位置、下标与函数名。"""
        out = []
        for off, op, arg in self.iter_ops():
            if op == 0x03:
                idx = struct.unpack("<H", arg)[0]
                out.append((off, idx, self.imports[idx] if idx < len(self.imports) else None))
        return out

    def calls(self):
        """所有 call 的位置与目标文件偏移。"""
        return [(off, struct.unpack("<I", arg)[0])
                for off, op, arg in self.iter_ops() if op == 0x02]

    def jumps(self):
        """所有 jmp / jz 的位置、目标文件偏移与是否条件跳转。"""
        out = []
        for off, op, arg in self.iter_ops():
            if op in (0x06, 0x07):
                out.append((off, struct.unpack("<I", arg)[0], op == 0x07))
        return out

    def function_starts(self):
        """`init_stack` 的位置（函数入口）。"""
        return [off for off, op, _ in self.iter_ops() if op == 0x01]

    def disasm(self, start, end=None):
        """把 [start, end) 渲染成文本行，用于人工核对指令边界与语义。

        直接按字节解码，不依赖 `iter_ops()` 的覆盖范围，因此也能渲染
        代码区外的追加块（注入后用它核对块内指令）。
        """
        end = self.code_size if end is None else end
        lines, p = [], start
        while p < end:
            got = self._decode(p, end)
            if got is None:
                lines.append(f"{p:#010x}  <unknown opcode 0x{self.data[p]:02x}>")
                p += 1
                continue
            op, arg, step = got
            name = OPCODES[op][0]
            lines.append(f"{p:#010x}  {name:18s} {_fmt_arg(op, arg)}".rstrip())
            p += step
        return lines

    # ---------- 写 ----------

    def replace_same_len(self, offset, payload):
        """等长替换：offset 处必须已经是 `call`/`jmp`，payload 长度相同。

        跳转/调用的操作数是**文件内绝对偏移**，长度一变所有引用就失效，
        因此这里只接受等长替换。要放更多逻辑请用 `galrev.fvp.asm` 追加代码块。
        """
        if self.data[offset] not in ABS_TARGET_OPS:
            raise HcbFormatError(
                f"{offset:#x} 不是 call/jmp/jz，实际 opcode 0x{self.data[offset]:02x}")
        old_len = 1 + OPCODES[self.data[offset]][1]
        if len(payload) != old_len:
            raise HcbFormatError(
                f"{offset:#x} 需要 {old_len} 字节（等长替换），给了 {len(payload)}")
        self.data[offset:offset + old_len] = payload

    def append_trailer(self, blob):
        """把追加代码块写到文件末尾，返回它的起始文件偏移。

        不改 `code_size`、不移动任何既有字节，因此所有既有绝对偏移一律不用重算。
        """
        base = len(self.data)
        self.data += blob
        return base


def _fmt_arg(op, arg):
    if op == 0x0E:
        return repr(bytes(arg))
    if op in (0x02, 0x06, 0x07):
        return f"-> {struct.unpack('<I', arg)[0]:#x}"
    if op in (0x0F, 0x11, 0x15, 0x17, 0x03):
        return str(struct.unpack("<H", arg)[0])
    if op in (0x0B, 0x0A):
        return str(struct.unpack("<h" if op == 0x0B else "<i", arg)[0])
    if op == 0x0C:
        return str(struct.unpack("<b", arg)[0])
    if op == 0x01:
        return f"args={arg[0]} locals={arg[1]}"
    if op in (0x10, 0x12, 0x16, 0x18):
        return str(struct.unpack("<b", arg)[0])
    return arg.hex()


def describe(path):
    h = Hcb.from_file(path)
    print(path)
    print("  " + h.describe().replace("\n", "\n  "))
    cov = h.coverage()
    print(f"  覆盖 {cov['covered']}/{cov['total']} B  gaps {len(cov['gaps'])} 处"
          f"  stray {len(cov['stray'])} B  trailer {len(h.trailer_ops())} 条")
    return h


if __name__ == "__main__":
    import sys

    for a in sys.argv[1:]:
        describe(a)
