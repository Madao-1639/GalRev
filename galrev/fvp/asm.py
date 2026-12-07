"""FVP `.hcb` 字节码组装与「追加代码块」注入。

## 为什么是追加代码块

`.hcb` 的跳转/调用操作数是**文件内绝对偏移**，任何长度变化都要重算全部引用。
所以改引擎行为只有两条路：等长替换（放不下几个指令）、或把新逻辑写到文件
**末尾**、原地只留一条等长的 5 字节 `call`/`jmp` 接管。追加块不移动任何既有
字节、不改 `code_size`，因此既有偏移一律不用重算。

形态（见 `docs/engines/fvp/file-formats.md`「追加代码块」）::

    原位   : call <原目标>          # 5 字节，0x02 + u32
    改写后 : call <追加块>          # 同样 5 字节
    追加块 : <新逻辑>
             call <原目标>          # 保留原语义
             retv                   # 把返回值原样交还调用方

## 三种接管形态与硬约束

栈帧归属决定块内能写什么：

| 接口 | 原位 | 块内 `init_stack` | 块末 |
|---|---|---|---|
| `takeover_call` | `call`（通常是函数入口） | **必须写，args 与被接管函数一致** | `retv` / `ret` |
| `takeover_body` | 函数体内的 ≥5 字节区 | **禁止**（改的是外层帧） | `jmp` 接回原位之后 |
| `takeover_jump` | 任意 ≥5 字节区 | **禁止** | `jmp` 接回原生流程 |

`takeover_body` 与 `takeover_jump` 的字节形态相同，区别只在校验：前者额外断言接入点
不是 `init_stack`、块内不含 `init_stack` / `ret` / `retv`；后者留给「本来就是独立控制流」
的场合。拿不准时用 `takeover_body`，它的检查更严。

`takeover_body` 会静态校验：接入点不是 `init_stack`（函数入口该走 `takeover_call`），
且块内不含 `init_stack` / `ret` / `retv`（会让外层函数提前返回或改坏它的栈帧）。
栈净零仍需调用方自己保证——它取决于接入点进入时栈上已有什么，工具无法代判。

其余硬约束：

1. 接管点必须 ≥5 字节（一条 `call`/`jmp`，或若干条指令合计）。覆盖后剩余字节填
   `nop`；留半条指令会让覆盖扫描的 stray 计数漂移。
2. `jmp` 只能在同一函数内。跳进另一函数的中段没有 `call` 建立的帧，栈基址与
   `SavedStackInfo` 层次全错，后续 `ret` 会弹错帧。跨函数只能 `call` 整个函数。
3. 跨基线的地址一律不可移植。`build()` 会校验每个跳转目标落在本文件的代码区或
   本次追加区之内 —— 从别处搬来的实现最常见的失效形态就是目标越界（构建期能
   拦住，否则运行期一片幽灵行为）。
4. 追加块里指回代码区的 `jmp` 属于**真实代码**，不是「长串外移」形态；
   `galrev.fvp.hcb.Hcb.iter_ops()` 不会跟进它，块本身由 `trailer_ops()` 遍历。

## 用法

```python
from galrev.fvp import asm, hcb

h = hcb.Hcb.from_file('<脚本>.hcb')

# 形态一：原位是 call，改写后仍是 call，块末 retv 把返回值交还调用方
a = asm.Assembler()
a.init_stack(1, 3)                # args 与被接管的函数一致
a.syscall(31)                     # InputGetDown
a.push_return()
a.push_i8(2)                      # 左键位
a.bit_test()
a.jz('skip')                      # 标签跳转，构建时回填
a.push_true()
a.call(0x08074D)                  # 原生流程，绝对偏移原样写入
a.push_return()
a.retv()
a.mark('skip')
a.push_true()
a.call(0x08074D)
a.push_return()
a.retv()

# 形态二：原位任意 ≥5 字节，改写为 jmp，块内自己接回原生流程
b = asm.Assembler()
b.push_global(976)
b.push_i8(1)                      # 补回被覆盖的两条原生指令
b.jmp(0x0808FB)                   # 接回原生流程

# 形态三：函数体内接管，绝不碰栈帧
c = asm.Assembler()
c.push_nil()
c.pop_global(400)                 # 自己的逻辑，栈净零
c.jmp(0x802E1)                    # 接回原位之后的第一条指令

inj = asm.Injection(h)
inj.block('block_a', a).block('block_b', b).block('block_c', c)
inj.takeover_call(0x0802DC, 'block_a')
inj.takeover_jump(0x0808F6, 'block_b')
inj.takeover_body(0x080300, 'block_c')
info = inj.build()
assert asm.verify_untouched(h, orig_bytes, info['takeovers']) == ''
h.save('<输出>.hcb')
```

标签只在 `Injection.build()` 时回填，因此支持跨块引用（先 `block()` 的块也可以
`jmp` 到后 `block()` 的块）。

## 不提供的能力

本模块不做指令流插入、删除、重排。那需要按指令类型逐个改写绝对偏移，且第三方
产物里还存在非指令的残留字节（长串外移后的空洞），无法可靠地区分。
"""

import struct

from . import hcb as _hcb

# 助记名 -> (opcode, 参数编码器)。参数编码器接收 Python 值，返回 bytes。
# 跳转类单独处理（目标可以是 int 绝对偏移或标签名）。
_FIXED = {
    "nop": (0x00, lambda: b""),
    "ret": (0x04, lambda: b""),
    "retv": (0x05, lambda: b""),
    "push_nil": (0x08, lambda: b""),
    "push_true": (0x09, lambda: b""),
    "push_top": (0x13, lambda: b""),
    "push_return": (0x14, lambda: b""),
    "neg": (0x19, lambda: b""),
    "add": (0x1A, lambda: b""),
    "sub": (0x1B, lambda: b""),
    "mul": (0x1C, lambda: b""),
    "div": (0x1D, lambda: b""),
    "mod": (0x1E, lambda: b""),
    "bit_test": (0x1F, lambda: b""),
    "and": (0x20, lambda: b""),
    "or": (0x21, lambda: b""),
    "set_e": (0x22, lambda: b""),
    "set_ne": (0x23, lambda: b""),
    "set_g": (0x24, lambda: b""),
    "set_ge": (0x25, lambda: b""),      # 注意：行为是 a >= b
    "set_l": (0x26, lambda: b""),
    "set_le": (0x27, lambda: b""),      # 注意：行为是 a <= b
    "init_stack": (0x01, lambda args, locals_=0: bytes([args & 0xFF, locals_ & 0xFF])),
    "syscall": (0x03, lambda idx: struct.pack("<H", idx)),
    "push_i32": (0x0A, lambda v: struct.pack("<i", v)),
    "push_i16": (0x0B, lambda v: struct.pack("<h", v)),
    "push_i8": (0x0C, lambda v: struct.pack("<b", v)),
    "push_f32": (0x0D, lambda v: struct.pack("<f", v)),
    "push_global": (0x0F, lambda idx: struct.pack("<H", idx)),
    "push_stack": (0x10, lambda idx: struct.pack("<b", idx)),
    "push_global_table": (0x11, lambda idx: struct.pack("<H", idx)),
    "push_local_table": (0x12, lambda idx: struct.pack("<b", idx)),
    "pop_global": (0x15, lambda idx: struct.pack("<H", idx)),
    "pop_stack": (0x16, lambda idx: struct.pack("<b", idx)),
    "pop_global_table": (0x17, lambda idx: struct.pack("<H", idx)),
    "pop_local_table": (0x18, lambda idx: struct.pack("<b", idx)),
}

# 目标是「文件内绝对偏移」的指令：参数可以是 int（原样写入）或标签（构建时回填）
_TARGETED = {"call": 0x02, "jmp": 0x06, "jz": 0x07}


class AsmError(Exception):
    pass


def _is_label(x):
    """标签引用：字符串，或 Label 实例。整数一律视为绝对偏移。"""
    return isinstance(x, (str, Label))


class Label:
    """块内/跨块的跳转标签。`Assembler.mark()` 定义位置，`jmp`/`jz`/`call` 直接传标签名。"""

    __slots__ = ("name",)

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return f"Label({self.name!r})"


class Assembler:
    """顺序发射指令，标签在 link 时回填。

    `base` 由 `Injection` 在构建时写入（= 该块落在文件里的绝对偏移），
    单独使用时保持 0 即可 —— 只要块内不引用标签。
    """

    def __init__(self, base=0):
        self.base = base
        self.buf = bytearray()
        self.marks = {}          # 标签名 -> 块内相对偏移
        self._fixups = []        # [(参数在 buf 中的位置, 目标)]
        self.targets = []        # 全部跳转/调用目标（int 或标签），用于落区校验
        self.emitted = []        # [(块内偏移, 助记名)]，供静态校验

    # ---------- 标签 ----------

    def mark(self, name):
        """在当前位置定义标签。"""
        if name in self.marks:
            raise AsmError(f"标签重复定义：{name}")
        self.marks[name] = len(self.buf)
        return self

    def at(self, name):
        """返回标签在本块内的绝对地址（仅对已 mark 的标签有效）。"""
        if name not in self.marks:
            raise AsmError(f"标签未定义：{name}")
        return self.base + self.marks[name]

    # ---------- 发射 ----------

    def raw(self, data):
        self.buf += bytes(data)
        return self

    def op(self, name, *args):
        """按助记名发射一条指令。"""
        if name in _TARGETED:
            if len(args) != 1:
                raise AsmError(f"{name} 需要 1 个目标")
            self.emitted.append((len(self.buf), name))
            self.buf.append(_TARGETED[name])
            target = args[0]
            self.targets.append((name, target))
            if _is_label(target):
                self._fixups.append((len(self.buf), target))
                self.buf += b"\0\0\0\0"
            else:
                self.buf += struct.pack("<I", target)
            return self
        if name == "push_string":
            payload = args[0]
            if isinstance(payload, str):
                payload = payload.encode("cp932")
            if len(payload) > 0xFF:
                raise AsmError(f"push_string 长度 {len(payload)} > 255")
            self.emitted.append((len(self.buf), name))
            self.buf.append(0x0E)
            self.buf.append(len(payload))
            self.buf += payload
            return self
        if name not in _FIXED:
            raise AsmError(f"未知助记名：{name}")
        opcode, encode = _FIXED[name]
        self.emitted.append((len(self.buf), name))
        self.buf.append(opcode)
        self.buf += encode(*args)
        return self

    def __getattr__(self, name):
        """把助记名直接当方法：`a.push_nil()` 等价于 `a.op('push_nil')`。

        助记名表见 `hcb.OPCODES`，加上 `push_string` / `call` / `jmp` / `jz`。
        """
        if name in _FIXED or name in _TARGETED or name == "push_string":
            def emit(*args):
                return self.op(name, *args)
            return emit
        raise AttributeError(name)

    # ---------- 链接 ----------

    def __len__(self):
        return len(self.buf)

    def link(self, resolve=None):
        """回填标签并返回 (bytes, {标签名: 绝对地址})。

        `resolve(name)` 用于解析本块未定义的标签（跨块引用），默认只查本块。
        未解析的标签或越界目标一律抛错，不生成半成品。
        """
        def addr_of(target):
            name = target.name if isinstance(target, Label) else target
            if name in self.marks:
                return self.base + self.marks[name]
            if resolve is not None:
                got = resolve(name)
                if got is not None:
                    return got
            raise AsmError(f"标签无法解析：{name}")

        out = bytearray(self.buf)
        for pos, target in self._fixups:
            out[pos:pos + 4] = struct.pack("<I", addr_of(target))
        return bytes(out), {n: self.base + o for n, o in self.marks.items()}


class Injection:
    """把若干追加代码块顺序接在 `.hcb` 末尾，并改写接管点。

    块尺寸与目标值无关（所有指令定长），所以可以在追加之前就确定每块的落点，
    从而支持块间互相跳转。

    两种接管形态，区别只在**是否保留原位那条指令的返回值**：

    - ``takeover_call``：原位是 `call`，改写后**仍是 `call`**，块末用 `retv` 把
      返回值交给调用方。块内产生了新帧，因此**必须**自己写 `init_stack`
      （args 与原函数一致），否则 `retv` 按错误的 args 弹参数。
    - ``takeover_jump``：原位是任意 ≥5 字节区域，改写后是 `jmp` → 追加块，
      块内自己接回原生流程。不产生新栈帧，因此**不要**写 `init_stack`。

    步骤顺序：定落点 → link（块内做成 bytes）→ 改写接管点 → 追加块。
    块要放在改写之后追加，否则改写的偏移会错在「文件已变长」这个前提上。
    """

    def __init__(self, h):
        self.h = h
        self.blocks = []        # [(标签名, Assembler)]
        self.takeovers = []     # [(offset, 目标, span, kind)]
        self.addr = {}          # 标签名 -> 绝对地址
        self.built = False

    def block(self, name, asm):
        """注册一个追加块。`name` 是该块入口的标签名。"""
        if any(n == name for n, _ in self.blocks):
            raise AsmError(f"块标签重复：{name}")
        self.blocks.append((name, asm))
        return self

    def takeover_call(self, offset, target, span=5):
        """原位是 `call`：改写后仍是 `call <追加块>`，块末用 `retv` 返回。"""
        if self.h.data[offset] != 0x02:
            raise AsmError(f"{offset:#x}: 不是 call（opcode "
                           f"0x{self.h.data[offset]:02x}），用 takeover_jump")
        return self._takeover(offset, target, span, "call")

    def takeover_jump(self, offset, target, span=5):
        """原位是任意 ≥5 字节区域：改写为 `jmp <追加块>`，块内自己接回原生流程。"""
        if span < 5:
            raise AsmError(f"{offset:#x}: span={span} 放不下一条 jmp（需 5 字节）")
        return self._takeover(offset, target, span, "jmp")

    def takeover_body(self, offset, target, span=5):
        """**函数体内**接管：原位不是函数入口，块内绝不能碰栈帧。

        与 `takeover_jump` 的字节形态相同，区别在校验：会检查 `offset` 前面最近
        的函数边界不是它自己，并检查块里没有 `init_stack` / `ret` / `retv`。

        三条约束（违反时运行期症状离接入点很远，所以在这里静态拦）：
        - 不写 `init_stack` —— 改的是**外层函数**的 args/locals
        - 不出现 `ret` / `retv` —— 会让外层函数提前返回，跳过清理
        - 栈净零 —— 进入时的栈内容原样保留，自己 push 的弹干净再走
        """
        if self._at_function_start(offset):
            raise AsmError(
                f"{offset:#x}: 这是函数入口，用 takeover_call（该建帧的场合不要走本接口）")
        return self._takeover(offset, target, span, "body")

    def _at_function_start(self, offset):
        return self.h.data[offset] == 0x01     # init_stack

    def _takeover(self, offset, target, span, kind):
        if span < 5:
            raise AsmError(f"{offset:#x}: span={span} 放不下一条跳转（需 5 字节）")
        if offset < 4 or offset + span > self.h.code_size:
            raise AsmError(f"{offset:#x}: 接管点必须整段落在 code 区（4..{self.h.code_size:#x}）")
        self.takeovers.append((offset, target, span, kind))
        return self

    def _check_body_block(self, name, asm):
        """函数体内接管块不得含 `init_stack` / `ret` / `retv`。"""
        illegal = {"init_stack", "ret", "retv"}
        for pos, op in asm.emitted:
            if op in illegal:
                raise AsmError(
                    f"块 {name} 偏移 {pos}: 函数体内接管出现 {op}"
                    f"（会改外层栈帧或让外层提前返回）")

    def _dest(self, target):
        if isinstance(target, int):
            return target
        if target in self.addr:
            return self.addr[target]
        raise AsmError(f"接管目标 {target!r} 未注册")

    def build(self):
        """定落点 → 改写接管点 → 追加块。返回自检信息 dict。"""
        if self.built:
            raise AsmError("同一个 Injection 只能 build 一次")

        # 第一遍：定落点（块尺寸与目标值无关）
        cursor = len(self.h.data)
        plan = []
        for name, asm in self.blocks:
            asm.base = cursor
            self.addr[name] = cursor
            plan.append((name, asm, cursor))
            cursor += len(asm)

        # 第二遍：link（块内标签回填），并记下每块的字节
        blobs = []
        for name, asm, base in plan:
            blob, marks = asm.link(resolve=self.addr.get)
            self.addr.update(marks)
            blobs.append((name, blob, base))

        # 函数体内接管的静态校验：块里不许有 init_stack / ret / retv
        body_targets = {t for _, t, _, k in self.takeovers if k == "body"}
        for name, asm, _base in plan:
            if name in body_targets:
                self._check_body_block(name, asm)

        # 落区校验：追加块里的跳转只能落在「代码区 / 本文件的追加区」内。
        # 跨基线搬来的地址最常见的失效形态就是落在文件之外 —— 那在构建时就是
        # 一个确定的数字错误，不该留到运行时才闪退。
        low = len(self.h.data)
        for name, asm, _base in plan:
            for inst, target in asm.targets:
                dest = self._dest(target)
                if not (4 <= dest < self.h.code_size or low <= dest < cursor):
                    raise AsmError(
                        f"块 {name}: {inst} 目标 {dest:#x} 不在本文件内"
                        f"（代码区 4..{self.h.code_size:#x}，追加区 {low:#x}..{cursor:#x}）")

        # 第三遍：改写接管点（必须在追加之前 —— 改写按当前文件长度算偏移）
        info = {"blocks": {n: (b, len(bl)) for n, bl, b in blobs}, "takeovers": []}
        for offset, target, span, kind in self.takeovers:
            dest = self._dest(target)
            orig = bytes(self.h.data[offset:offset + span])
            opcode = 0x02 if kind == "call" else 0x06
            # 覆盖区超出跳转长度的剩余字节补 `nop`（0x00），保持为合法指令。
            # 留半条指令或补进非法字节都会让覆盖扫描的 stray 计数漂移。
            payload = bytes([opcode]) + struct.pack("<I", dest) + b"\x00" * (span - 5)
            self.h.data[offset:offset + span] = payload
            info["takeovers"].append({"offset": offset, "span": span, "kind": kind,
                                      "target": dest, "original": orig.hex()})

        # 第四遍：追加块
        for name, blob, base in blobs:
            got = self.h.append_trailer(blob)
            if got != base:
                raise AsmError(f"块 {name} 落点不一致：预期 {base:#x}，实际 {got:#x}")

        self.built = True
        return info


def verify_untouched(h, base, takeovers):
    """断言：除接管点之外，代码区与原脚本逐字节相同；返回空串即通过。

    `base` 是未注入的原始字节，`takeovers` 是 `Injection.build()` 返回的同名列表。
    追加的块都在 `code_size` 之后，不进这段比对 —— 因此这项检查能抓住
    「块内跳转算错落点」之外的另一种错：误改了代码区却没登记为接管点。
    """
    spans = sorted((t["offset"], t["offset"] + t["span"]) for t in takeovers)
    cur = 4
    for a, b in spans + [(h.code_size, h.code_size)]:
        if a > cur:
            if bytes(h.data[cur:a]) != bytes(base[cur:a]):
                return f"{cur:#x}..{a:#x} 与基线不同"
        cur = max(cur, b)
    return ""
