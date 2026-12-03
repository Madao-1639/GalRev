# FVP 文件格式

本文只讲**静态二进制布局**。运行时行为（资源查找顺序、脚本选择、编码路径）见 [README.md](README.md)。

**具体数值（条目数、字节数、偏移）按作品而异，跨作需重验。**

## `.hcb` 脚本容器

```
u32 code_size                 @0    指令区长度（不含这 4 字节本身）
code[code_size]               @4    指令流
header                        @4+code_size
    u32 entry                       入口偏移（相对 code 起点）
    u8  unknown[6]                  未定
    pascal title                    1 字节长度 + 内容（SJIS，常见带尾随空格）
    u16 import_count
    pascal imports[import_count]    每项 1 字节长度 + ASCII 函数名
    u16 0                           terminator，多为 0
[extra]                             部分第三方产物在此追加数据
```

### 指令编码

每条指令 = `1 字节 opcode` + 参数。参数宽度由 opcode 决定，两种特例：

| 特例 | 编码 |
|---|---|
| `pushstring`（`0x0E`）| `0x0E` + `u8 长度` + 内容 |
| 其它 | `0xNN` + 定宽参数 |

线性扫描必须恰好停在 `code_size` 处，否则说明 opcode 表不完整或有非标准结构。

**往返校验**：按 opcode 表把扫描出的指令重新编码，结果必须与原始 `code[code_size]` 逐字节相同。这是判断 opcode 表正确性的唯一可靠手段。

#### `0x08` 是 `push_nil`，`0x09` 是 `push_true`

`akerou/fvp` 的 `hcb_opcodes.h` 写作 `0x08 = pushtrue`、`0x09 = pushfalse`，与本表不符。按它读脚本会把「参数缺省」当成「参数为真」，多参数 API 上会静默得出反向结论。

三个独立来源一致（`rfvp`）：

| 位置 | `0x08` | `0x09` |
|---|---|---|
| `lua2hcb_compiler/src/asm.rs:opcode()` | `PushNil` | `PushTrue` |
| `hcb2lua_decompiler/src/lua.rs` | 输出 `nil` | 输出 `true` |
| `rfvp/src/script/opcode.rs` 枚举顺序 | `PushNil = 8` | `PushTrue = 9` |

字节层验法：挑一个参数列表里同时含 `nil` 与 `true` 的调用，把反编译文本的实参逐个对齐到 call 之前的 push 序列。`0x08` 处必为 `nil`，`0x09` 处必为 `true`，参数个数必须与 push 条数相等（不等则说明取错了 push 集合）。

`0x08` 在典型作品里占全部 push 类指令的绝大多数（某作品 134 万条指令中 69 万条），因为空值判断与可选参数全靠它。若某份表里 `0x08` 频次很低，该表即为误标。

注：`push_false` 在本系列脚本中不作为指令出现，布尔假由比较类 opcode 产生；文档与代码统一用 `push_nil` / `push_true`。

### sysimport 表与构建世代

`imports` 的顺序即 `syscall` 的下标，因此**位置敏感**：

- SD 与 HD 的表长不同，从某个下标起分叉
- HD 通常多出若干函数（如雪花特效相关）
- 表不匹配时引擎报「インポートラベルの引数の数が違います」并退出

⇒ 每个引擎只能加载与自身 sysimport 表匹配的脚本，两代脚本不可互换。

### 非标准产物

第三方汉化脚本常见两种偏离：

1. **尾部追加数据**：header 之后还有字节，且这些字节不符合指令流结构。此时线性扫描会在某个偏移处遇到未知 opcode。
2. **标题带填充**：pascal 标题里塞入尾随空格或非标准字符。

处理方式：对这类文件**不要依赖线性扫描**。定位要改的字节时用字节模式（如固定的 selector 指令序列）搜索，并保持**等长替换**，避免所有绝对跳转目标失效。

## `.bin` 资源归档

```
u32 file_count                @0
u32 filename_table_size       @4
entry[file_count]             @8   每条 12 字节
    u32 name_off              相对名字表起点的偏移
    u32 data_off              相对**文件起点**的偏移
    u32 data_size             该条目字节数
names[filename_table_size]   紧跟条目表；NUL 分隔的 SJIS 名字，尾部可能有填充
data[]                        data_off 指向的数据
```

要点：

- `name_off` 相对名字表起点，`data_off` 相对文件起点——两者基准不同，容易搞混
- 名字是 **SJIS 字节**，不是 UTF-8 也不是 UTF-16
- 名字表可能带尾部填充，`filename_table_size` 大于实际名字总长属正常
- 引擎读这个文件时用 `mmioRead` 分四步：读 `file_count`、读 `namesz`、读条目表、读名字表

### 名字表必须有序

引擎用**二分查找**定位条目，因此名字表必须按运行环境的 `lstrcmpiA` 升序。

`lstrcmpiA` 是「当前 ANSI 代码页 + 大小写不敏感」的语言学排序：

- 纯 ASCII 名字：任何代码页下排序相同，安全
- **含非 ASCII 名字**：打包环境与运行环境代码页不同就会乱序

乱序的后果是「极少数命中」而非全部失败，必须用**命中率**判定：

```python
def binsearch(ents, target):
    lo, hi = 0, len(ents) - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        c = lstrcmpiA(ents[mid], target)
        if c == 0: return mid
        if c > 0: hi = mid - 1
        else:     lo = mid + 1
    return -1

hits = sum(1 for n in names if binsearch(ents, n) >= 0)
# hits == len(names) 才算有序
```

修复时可做**等长替换**：用真实 `lstrcmpiA` 排序后，只重写条目表的 `name_off` 与名字表内容顺序，数据区和文件大小都不变。

```python
order = sorted(range(cnt), key=cmp_to_key(
    lambda i, j: lstrcmpiA(ents[i].name, ents[j].name)))

new_blob, new_off = bytearray(), []
for i in order:
    new_off.append(len(new_blob))
    new_blob += ents[i].name + b'\x00'
new_blob += b'\x00' * (namesz - len(new_blob))   # 补齐到原长度

for pos, i in enumerate(order):
    write_entry(pos, new_off[pos], ents[i].data_off, ents[i].data_size)
write_names(new_blob)
assert sorted((e.data_off, e.data_size) for e in ents) == \
       sorted((e.data_off, e.data_size) for e in reread())
```

自检必须验证三件事：重排后严格有序、每个名字都能二分命中、`(data_off, data_size)` 集合不变。

## 图像压缩块（hzc1）

归档内的图像数据多为自定义压缩块：

```
magic 'hzc1'                  @0    4 字节
u32 解压后字节数               @4
u32 常量 32                    @8
'NVSG'                        @0x0C
u16 宽                        @0x14
u16 高                        @0x16
u32 恒为 0                    @0x24  不可当帧数用
zlib 流                       @0x2C
```

要点：

- 通道数**没有显式字段**，由 `u32@4 / (宽 × 高)` 反推（1/3/4）
- 帧数由「解压后总长度 / (宽 × 高 × 通道)」推断
- `u32@0x24` 恒为 0，不要当帧数读
- 多帧图像解压后是连续帧数据

**不要重压缩这类块**：通道数与帧数的推断依赖具体字节数，重压缩会破坏前提。素材处理一律逐字节复制。
