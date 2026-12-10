"""二进制留档包（跨页 64 KiB 块去重）——读写、最优基准选择、校验与还原。

格式（v1，小端序，魔数 ``LDARCPK1``）::

    文件头
      magic                 8 字节  b"LDARCPK1"
      version               u16     = 1
      flags                 u16     = 0（保留）
      page_count            u32     1..32
      baseline_count        u32     1..page_count
      baseline_page_index   u32 × baseline_count   升序、唯一，0 基页码
      total_chunks          u32     全部页的切块总数
      expanded_bytes        u64     全部页解压字节之和（展开总字节）
      direct_bytes          u64     全部直存块载荷字节之和（优化目标值）
      header_crc32          u32     上述文件头前缀（不含本字段）的 CRC32
    逐页记录（页序即页码顺序）
      name_len              u16
      name_utf8             name_len 字节（严格 UTF-8 的校对后页名）
      page_len              u64     该页解压字节数
      page_crc32            u32     整页解压内容的 CRC32
      chunk_count           u32     ceil(page_len / 64KiB)
      逐块记录（每块从头按 64 KiB 切，末块按余量）：
        kind                u8      0=直存块  1=基准引用块
        chunk_len           u32     该块字节数（必须符合 64KiB 边界）
        chunk_crc32         u32     该块解压字节的 CRC32
        kind=0: payload[chunk_len]            直存块原始字节
        kind=1: ref_page    u32     被引用基准页的 0 基页码（必须在基准列表中）
                ref_chunk   u32     被引用基准页内的块序号（不得越界）
    文件尾
      archive_crc32         u32     除本字段外整个文件的 CRC32

规则约束（校验器逐条检查并给出中文原因）：
- 魔数错误 / 版本不支持；
- 任何读取超出文件末尾 => 截断；
- 块长不符合 64 KiB 边界、块数与页长不符、头部总字节不符 => 块长/页长不符；
- 基准页的所有块必须是直存块（基准页含引用即非法）；
- 引用目标页必须是基准页，块序号必须在目标页块范围内（引用非基准页 / 越界）；
- 块 CRC、整页 CRC、文件尾 CRC 任一不符 => 校验不符。

本模块只依赖标准库，所有大对象（页字节、块载荷）均流式落盘/读取，
内存中只保留每块的定长摘要与元数据，保证 96 MiB 样包下进程 RSS 可控。
"""

from __future__ import annotations

import argparse
import hashlib
import os
import struct
import sys
import zlib
from dataclasses import dataclass, field
from itertools import combinations
from typing import Callable, Iterator, Iterable

from . import zipx

# ---------------------------------------------------------------- 常量

ARC_MAGIC = b"LDARCPK1"
ARC_VERSION = 1
KIND_DIRECT = 0
KIND_REF = 1

MAX_PAGES = 32
MIN_BASELINE_LIMIT = 1
MAX_BASELINE_LIMIT = 4
MAX_NAME_BYTES = 65535

_U8 = struct.Struct("<B")
_U16 = struct.Struct("<H")
_U32 = struct.Struct("<I")
_U64 = struct.Struct("<Q")
_MASK32 = 0xFFFFFFFF

# 与 ZIP 流程共用同一块大小，确保“从头按 64 KiB 切块”的口径一致。
CHUNK_SIZE = zipx.CHUNK_SIZE  # 64 * 1024


class ArchiveError(Exception):
    """留档包结构、语义或校验错误；消息为可直接展示给用户的中文说明。"""


# ---------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class ChunkInfo:
    """一个 64 KiB 切块的摘要元数据（不持有块字节）。"""

    length: int
    crc32: int
    digest: bytes  # SHA-256

    @property
    def key(self) -> tuple[int, bytes]:
        """内容同一性键：长度 + SHA-256。"""
        return (self.length, self.digest)


@dataclass
class PageIndex:
    name: str
    length: int
    crc32: int
    chunks: list[ChunkInfo] = field(default_factory=list)


@dataclass(frozen=True)
class Plan:
    """最优基准页选择结果。baseline 为升序 0 基页码元组。"""

    baseline: tuple[int, ...]
    cap: int
    direct_bytes: int
    total_bytes: int

    @property
    def saved_bytes(self) -> int:
        return self.total_bytes - self.direct_bytes

    @property
    def baseline_pages_1based(self) -> list[int]:
        return [i + 1 for i in self.baseline]

    def to_dict(self) -> dict:
        return {
            "baseline": list(self.baseline),
            "baseline_pages": self.baseline_pages_1based,
            "cap": self.cap,
            "direct_bytes": self.direct_bytes,
            "total_bytes": self.total_bytes,
            "saved_bytes": self.saved_bytes,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Plan":
        return cls(
            baseline=tuple(int(x) for x in d["baseline"]),
            cap=int(d["cap"]),
            direct_bytes=int(d["direct_bytes"]),
            total_bytes=int(d["total_bytes"]),
        )


@dataclass
class ChunkRecord:
    """解析后的单个块记录（含直存载荷在文件中的偏移）。"""

    kind: int
    length: int
    crc32: int
    length_field_offset: int = -1
    payload_offset: int | None = None
    ref_page: int | None = None
    ref_chunk: int | None = None


@dataclass
class PageRecord:
    index: int
    name: str
    length: int
    crc32: int
    length_field_offset: int
    chunks: list[ChunkRecord]


@dataclass
class ArchiveManifest:
    path: str
    page_count: int
    baseline: tuple[int, ...]
    total_chunks: int
    expanded_bytes: int
    direct_bytes: int
    header_crc_ok: bool
    footer_crc: int | None
    pages: list[PageRecord]

    def baseline_set(self) -> set[int]:
        return set(self.baseline)


@dataclass
class BuildResult:
    path: str
    size: int
    plan: Plan
    direct_bytes_written: int


# ---------------------------------------------------------------- 字节流工具


def split_fixed(byte_iter: Iterable[bytes], block: int = CHUNK_SIZE) -> Iterator[bytes]:
    """把任意分块的字节流从头切成固定 ``block`` 字节，末块为余量。

    输入块本身不保证边界；用 bytearray 缓冲，正常情况下输入均为 ≤64KiB，
    缓冲不会超过约两个块。
    """
    buf = bytearray()
    for piece in byte_iter:
        if not piece:
            continue
        buf.extend(piece)
        while len(buf) >= block:
            yield bytes(buf[:block])
            del buf[:block]
    if buf:
        yield bytes(buf)


def chunk_info(chunk: bytes) -> ChunkInfo:
    return ChunkInfo(
        length=len(chunk),
        crc32=zlib.crc32(chunk) & _MASK32,
        digest=hashlib.sha256(chunk).digest(),
    )


class PageSource:
    """一页的逻辑输入：校对后页名 + 解压字节流工厂（可重复调用，供两遍扫描）。"""

    __slots__ = ("name", "bytes_factory")

    def __init__(self, name: str, bytes_factory: Callable[[], Iterable[bytes]]):
        if not isinstance(name, str):
            raise ArchiveError("页名必须是字符串")
        self.name = name
        self.bytes_factory = bytes_factory

    def iter_bytes(self) -> Iterator[bytes]:
        yield from self.bytes_factory()


def iter_zip_decompressed(path: str, entry: zipx.Entry) -> Iterator[bytes]:
    """从会话原 ZIP 中流式取出某页的**解压后**字节，产出块 ≤ 64 KiB。

    复用 :func:`zipx.iter_decompressed_blocks` 的限幅 Deflate 解码，
    避免高压缩比条目一次吐出整页而推高 RSS；ZIP 层错误归一为 ArchiveError。
    """
    try:
        with open(path, "rb") as f:
            f.seek(entry.data_offset)
            yield from zipx.iter_decompressed_blocks(f, entry)
    except zipx.ZipError as exc:
        raise ArchiveError(str(exc)) from exc
    except zlib.error as exc:
        raise ArchiveError(f"第 {entry.index + 1} 页 Deflate 流损坏：{exc}") from exc


def sources_from_zip(zip_path: str, entries: list[zipx.Entry], names: list[str]) -> list[PageSource]:
    if len(entries) != len(names):
        raise ArchiveError("内部错误：页数与页名数不一致")
    return [
        PageSource(
            names[i],
            lambda zp=zip_path, e=entries[i]: iter_zip_decompressed(zp, e),
        )
        for i in range(len(entries))
    ]


# ---------------------------------------------------------------- 第一遍：切块摘要


def index_page(source: PageSource) -> PageIndex:
    """流式扫描一页，得到每块的长度/CRC/SHA-256 与整页 CRC、长度。"""
    total = 0
    page_crc = 0
    chunks: list[ChunkInfo] = []
    for block in split_fixed(source.iter_bytes()):
        info = chunk_info(block)
        chunks.append(info)
        total += info.length
        page_crc = zlib.crc32(block, page_crc)
    name_bytes = source.name.encode("utf-8")
    if len(name_bytes) > MAX_NAME_BYTES:
        raise ArchiveError(f"页名「{source.name}」的 UTF-8 长度超过 {MAX_NAME_BYTES} 字节")
    return PageIndex(name=source.name, length=total, crc32=page_crc & _MASK32, chunks=chunks)


def index_sources(sources: list[PageSource]) -> list[PageIndex]:
    if len(sources) > MAX_PAGES:
        raise ArchiveError(f"留档包最多支持 {MAX_PAGES} 页，当前为 {len(sources)} 页")
    if not sources:
        raise ArchiveError("没有任何页，无法生成留档包")
    return [index_page(s) for s in sources]


# ---------------------------------------------------------------- 最优基准选择


def _direct_cost(pages: list[PageIndex], baseline: tuple[int, ...]) -> int:
    """给定基准页集合时的直存块总字节数（与写出规则完全一致）。"""
    base_set = set(baseline)
    baseline_keys: set[tuple[int, bytes]] = set()
    cost = 0
    for p in baseline:
        cost += pages[p].length  # 基准页各块全部直存（含重复块各自占字节）
        baseline_keys.update(c.key for c in pages[p].chunks)
    for p, page in enumerate(pages):
        if p in base_set:
            continue
        for c in page.chunks:
            if c.key not in baseline_keys:
                cost += c.length  # 与任一基准块都不相同 -> 其余块直存
    return cost


def choose_plan(pages: list[PageIndex], cap: int) -> Plan:
    """在 ``1..cap`` 个基准页中枚举，使直存块总字节数最少。

    页数 ≤ 32、cap ≤ 4，组合数最多 Σ C(32,k) ≈ 4.1 万，可精确枚举；
    平局时依次取：基准页数更少、页码字典序更小，保证结果确定。
    """
    n = len(pages)
    if n == 0:
        raise ArchiveError("没有任何页，无法生成留档包")
    try:
        cap_int = int(cap)
    except (TypeError, ValueError):
        raise ArchiveError(f"基准页上限必须是 1～{MAX_BASELINE_LIMIT} 的整数（收到 {cap!r}）")
    if not (MIN_BASELINE_LIMIT <= cap_int <= MAX_BASELINE_LIMIT):
        raise ArchiveError(
            f"基准页上限必须在 {MIN_BASELINE_LIMIT}～{MAX_BASELINE_LIMIT} 之间（收到 {cap_int}）"
        )
    cap_eff = min(cap_int, n)
    total = sum(p.length for p in pages)

    best_baseline: tuple[int, ...] | None = None
    best_direct = None
    best_key = None
    for r in range(1, cap_eff + 1):
        for combo in combinations(range(n), r):
            direct = _direct_cost(pages, combo)
            # 排序键：直存字节最少 → 基准页更少 → 页码元组字典序
            key = (direct, r, combo)
            if best_key is None or key < best_key:
                best_key = key
                best_baseline = combo
                best_direct = direct
    assert best_baseline is not None and best_direct is not None
    return Plan(
        baseline=tuple(best_baseline),
        cap=cap_int,
        direct_bytes=best_direct,
        total_bytes=total,
    )


def build_reference_map(pages: list[PageIndex], baseline: tuple[int, ...]) -> dict:
    """内容键 -> 规范基准块位置（基准页升序、块序升序的首次出现）。"""
    ref_map: dict[tuple[int, bytes], tuple[int, int]] = {}
    for p in baseline:
        for j, c in enumerate(pages[p].chunks):
            ref_map.setdefault(c.key, (p, j))
    return ref_map


# ---------------------------------------------------------------- 写出


class _CrcWriter:
    """顺序写文件并累计除文件尾 CRC 外的整包 CRC32。"""

    __slots__ = ("f", "crc")

    def __init__(self, f):
        self.f = f
        self.crc = 0

    def write(self, data: bytes) -> None:
        self.f.write(data)
        self.crc = zlib.crc32(data, self.crc) & _MASK32

    def u8(self, v: int) -> None:
        self.write(_U8.pack(v))

    def u16(self, v: int) -> None:
        self.write(_U16.pack(v))

    def u32(self, v: int) -> None:
        self.write(_U32.pack(v))

    def u64(self, v: int) -> None:
        self.write(_U64.pack(v))


def build_archive(out_path: str, sources: list[PageSource], cap: int) -> BuildResult:
    """两遍扫描生成留档包到 ``out_path``（先写 ``.tmp`` 再原子替换）。"""
    indexes = index_sources(sources)
    plan = choose_plan(indexes, cap)
    baseline_set = set(plan.baseline)
    ref_map = build_reference_map(indexes, plan.baseline)

    total_chunks = sum(len(p.chunks) for p in indexes)
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    tmp_path = out_path + ".tmp"

    direct_written = 0
    try:
        with open(tmp_path, "wb") as f:
            w = _CrcWriter(f)
            header_prefix = (
                ARC_MAGIC
                + struct.pack("<HHII", ARC_VERSION, 0, len(indexes), len(plan.baseline))
                + struct.pack(f"<{len(plan.baseline)}I", *plan.baseline)
                + struct.pack("<IQQ", total_chunks, plan.total_bytes, plan.direct_bytes)
            )
            header_crc = zlib.crc32(header_prefix) & _MASK32
            w.write(header_prefix)
            w.u32(header_crc)

            for i, (source, page) in enumerate(zip(sources, indexes)):
                name_b = page.name.encode("utf-8")
                w.u16(len(name_b))
                w.write(name_b)
                w.u64(page.length)
                w.u32(page.crc32)
                w.u32(len(page.chunks))

                j = 0
                for block in split_fixed(source.iter_bytes()):
                    meta = page.chunks[j]
                    if len(block) != meta.length:
                        raise ArchiveError(
                            f"第 {i + 1} 页第 {j + 1} 块在第二遍扫描时长度变化，"
                            "源数据可能在生成期间被修改"
                        )
                    if zlib.crc32(block) & _MASK32 != meta.crc32:
                        raise ArchiveError(f"第 {i + 1} 页第 {j + 1} 块在第二遍扫描时校验变化")

                    if i in baseline_set:
                        # 基准页：所有块一律直存
                        w.u8(KIND_DIRECT)
                        w.u32(meta.length)
                        w.u32(meta.crc32)
                        w.write(block)
                        direct_written += meta.length
                    else:
                        target = ref_map.get(meta.key)
                        if target is not None:
                            # 与任一基准页的某块逐字节相同 -> 基准块引用
                            rp, rc = target
                            w.u8(KIND_REF)
                            w.u32(meta.length)
                            w.u32(meta.crc32)
                            w.u32(rp)
                            w.u32(rc)
                        else:
                            # 其余块直存
                            w.u8(KIND_DIRECT)
                            w.u32(meta.length)
                            w.u32(meta.crc32)
                            w.write(block)
                            direct_written += meta.length
                    j += 1
                if j != len(page.chunks):
                    raise ArchiveError(f"第 {i + 1} 页切块数量两遍扫描不一致")

            # 文件尾整包 CRC（不纳入自身）
            footer_crc = w.crc & _MASK32
            f.write(_U32.pack(footer_crc))
            f.flush()
            os.fsync(f.fileno())

        if direct_written != plan.direct_bytes:
            raise ArchiveError(
                f"内部错误：直存字节统计不一致（计划 {plan.direct_bytes}，实写 {direct_written}）"
            )
        os.replace(tmp_path, out_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise

    return BuildResult(
        path=out_path,
        size=os.path.getsize(out_path),
        plan=plan,
        direct_bytes_written=direct_written,
    )


# ---------------------------------------------------------------- 读取与严格校验


def _exact_read(f, size: int, what: str) -> bytes:
    data = f.read(size)
    if len(data) != size:
        raise ArchiveError(
            f"留档包已截断：{what}需要 {size} 字节，实际仅读到 {len(data)} 字节"
        )
    return data


def read_manifest(path: str) -> ArchiveManifest:
    """顺序解析留档包结构并做块级 CRC / 边界检查，返回清单（含载荷偏移）。

    结构性错误与块 CRC 不符在此阶段即抛出带中文原因的 :class:`ArchiveError`。
    """
    file_size = os.path.getsize(path)
    if file_size < 8:
        raise ArchiveError("留档包魔数错误：文件过小，不是有效的留档包（至少应有 8 字节魔数）")

    with open(path, "rb") as f:
        magic = _exact_read(f, len(ARC_MAGIC), "魔数")
        if magic != ARC_MAGIC:
            raise ArchiveError(
                "留档包魔数错误：文件开头为 "
                f"{magic.hex()}（{magic!r}），应为 {ARC_MAGIC.hex()}（{ARC_MAGIC!r}）；"
                "请确认上传的是本服务生成的 .arc 留档包"
            )
        header_crc = zlib.crc32(magic) & _MASK32

        fixed = _exact_read(f, 12, "文件头固定字段")
        header_crc = zlib.crc32(fixed, header_crc) & _MASK32
        version, flags, page_count, baseline_count = struct.unpack("<HHII", fixed)
        if version != ARC_VERSION:
            raise ArchiveError(
                f"留档包版本不支持：版本号 {version}，本服务仅支持版本 {ARC_VERSION}"
            )
        if page_count < 1 or page_count > MAX_PAGES:
            raise ArchiveError(
                f"留档包页数非法：声明 {page_count} 页，要求 1～{MAX_PAGES} 页"
            )
        if baseline_count < 1 or baseline_count > page_count:
            raise ArchiveError(
                f"留档包基准页数非法：声明 {baseline_count}，应在 1～{page_count} 之间"
            )

        base_raw = _exact_read(f, 4 * baseline_count, "基准页索引表")
        header_crc = zlib.crc32(base_raw, header_crc) & _MASK32
        baseline = list(struct.unpack(f"<{baseline_count}I", base_raw))
        if any(b >= page_count for b in baseline):
            raise ArchiveError(
                f"留档包基准页索引越界：{[b + 1 for b in baseline]}，"
                f"页数为 {page_count}"
            )
        if len(set(baseline)) != baseline_count:
            raise ArchiveError("留档包基准页索引重复，结构不符")
        if baseline != sorted(baseline):
            raise ArchiveError("留档包基准页索引未按升序排列，结构不符")

        tail = _exact_read(f, 20, "文件头统计字段")
        header_crc = zlib.crc32(tail, header_crc) & _MASK32
        total_chunks, expanded_bytes, direct_bytes = struct.unpack("<IQQ", tail)

        header_crc_field = _U32.unpack(_exact_read(f, 4, "文件头 CRC"))[0]
        if (header_crc & _MASK32) != header_crc_field:
            raise ArchiveError(
                "校验不符：文件头 CRC32 不匹配（记录 "
                f"0x{header_crc_field:08X}，计算 0x{header_crc:08X}），文件头可能已损坏或被篡改"
            )

        pages: list[PageRecord] = []
        for i in range(page_count):
            name_len = _U16.unpack(_exact_read(f, 2, f"第 {i + 1} 页页名长度"))[0]
            if name_len == 0:
                raise ArchiveError(f"第 {i + 1} 页页名长度为 0，页长/页名结构不符")
            name_raw = _exact_read(f, name_len, f"第 {i + 1} 页页名")
            try:
                name = name_raw.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                raise ArchiveError(f"第 {i + 1} 页页名不是合法 UTF-8：{exc}") from exc

            page_len_field_offset = f.tell()
            page_len = _U64.unpack(_exact_read(f, 8, f"第 {i + 1} 页页长"))[0]
            page_crc = _U32.unpack(_exact_read(f, 4, f"第 {i + 1} 页 CRC"))[0]
            chunk_count = _U32.unpack(_exact_read(f, 4, f"第 {i + 1} 页块数"))[0]

            expected_count = (page_len + CHUNK_SIZE - 1) // CHUNK_SIZE
            if chunk_count != expected_count:
                raise ArchiveError(
                    f"第 {i + 1} 页「{name}」页长不符：页长 {page_len} 字节按 "
                    f"{CHUNK_SIZE // 1024} KiB 切块应为 {expected_count} 块，"
                    f"但记录了 {chunk_count} 块"
                )

            chunks: list[ChunkRecord] = []
            for j in range(chunk_count):
                kind_offset = f.tell()
                kind = _U8.unpack(_exact_read(f, 1, f"第 {i + 1} 页第 {j + 1} 块类型"))[0]
                length_field_offset = f.tell()
                chunk_len = _U32.unpack(
                    _exact_read(f, 4, f"第 {i + 1} 页第 {j + 1} 块块长")
                )[0]
                chunk_crc = _U32.unpack(
                    _exact_read(f, 4, f"第 {i + 1} 页第 {j + 1} 块 CRC")
                )[0]

                expected_len = min(CHUNK_SIZE, page_len - j * CHUNK_SIZE)
                if chunk_len != expected_len:
                    raise ArchiveError(
                        f"第 {i + 1} 页「{name}」第 {j + 1} 块块长不符："
                        f"记录块长 {chunk_len} 字节，按页长与 {CHUNK_SIZE // 1024} KiB "
                        f"边界应为 {expected_len} 字节（末块按余量）"
                    )
                if kind not in (KIND_DIRECT, KIND_REF):
                    raise ArchiveError(
                        f"第 {i + 1} 页第 {j + 1} 块类型字节非法：{kind}（只允许 0 直存 / 1 引用）"
                    )

                rec = ChunkRecord(
                    kind=kind,
                    length=chunk_len,
                    crc32=chunk_crc,
                    length_field_offset=length_field_offset,
                )
                if kind == KIND_DIRECT:
                    rec.payload_offset = f.tell()
                    payload = _exact_read(
                        f, chunk_len, f"第 {i + 1} 页第 {j + 1} 直存块载荷"
                    )
                    actual_crc = zlib.crc32(payload) & _MASK32
                    if actual_crc != chunk_crc:
                        raise ArchiveError(
                            f"校验不符：第 {i + 1} 页「{name}」第 {j + 1} 个直存块 "
                            f"CRC32 不匹配（记录 0x{chunk_crc:08X}，实际 0x{actual_crc:08X}）；"
                            "留档包数据已损坏"
                        )
                else:
                    rec.ref_page = _U32.unpack(
                        _exact_read(f, 4, f"第 {i + 1} 页第 {j + 1} 块引用页号")
                    )[0]
                    rec.ref_chunk = _U32.unpack(
                        _exact_read(f, 4, f"第 {i + 1} 页第 {j + 1} 块引用块号")
                    )[0]
                chunks.append(rec)

            pages.append(
                PageRecord(
                    index=i,
                    name=name,
                    length=page_len,
                    crc32=page_crc,
                    length_field_offset=page_len_field_offset,
                    chunks=chunks,
                )
            )

        footer_crc = _U32.unpack(_exact_read(f, 4, "文件尾 CRC"))[0]
        extra = f.read(1)
        if extra:
            raise ArchiveError("留档包尾部在文件尾 CRC 之后仍有多余字节，结构不符")

    return ArchiveManifest(
        path=path,
        page_count=page_count,
        baseline=tuple(baseline),
        total_chunks=total_chunks,
        expanded_bytes=expanded_bytes,
        direct_bytes=direct_bytes,
        header_crc_ok=True,
        footer_crc=footer_crc,
        pages=pages,
    )


def _semantic_checks(m: ArchiveManifest) -> None:
    """跨记录语义规则与头部统计一致性检查。"""
    base_set = m.baseline_set()

    if m.page_count != len(m.pages):
        raise ArchiveError("留档包页数与实际页记录数不符，页长/结构已损坏")
    sum_page_len = sum(p.length for p in m.pages)
    if sum_page_len != m.expanded_bytes:
        raise ArchiveError(
            f"页长不符：各页页长之和为 {sum_page_len} 字节，"
            f"文件头声明展开总字节为 {m.expanded_bytes} 字节"
        )
    sum_chunks = sum(len(p.chunks) for p in m.pages)
    if sum_chunks != m.total_chunks:
        raise ArchiveError(
            f"块数不符：各页切块总数为 {sum_chunks}，文件头声明 {m.total_chunks}"
        )
    sum_direct = sum(
        c.length for p in m.pages for c in p.chunks if c.kind == KIND_DIRECT
    )
    if sum_direct != m.direct_bytes:
        raise ArchiveError(
            f"直存块总字节不符：按记录实算 {sum_direct} 字节，"
            f"文件头声明 {m.direct_bytes} 字节（块长/统计已损坏）"
        )

    for p in m.pages:
        for j, c in enumerate(p.chunks):
            if p.index in base_set and c.kind == KIND_REF:
                raise ArchiveError(
                    f"基准页含引用：第 {p.index + 1} 页「{p.name}」是所选基准页，"
                    f"但其第 {j + 1} 块是引用块；按格式基准页必须把全部块直存，"
                    "请重新生成留档包"
                )

    for p in m.pages:
        for j, c in enumerate(p.chunks):
            if c.kind != KIND_REF:
                continue
            assert c.ref_page is not None and c.ref_chunk is not None
            if c.ref_page not in base_set:
                raise ArchiveError(
                    f"引用非基准页：第 {p.index + 1} 页「{p.name}」第 {j + 1} 块"
                    f"引用了第 {c.ref_page + 1} 页，而该页不在基准页列表 "
                    f"{[b + 1 for b in m.baseline]} 中"
                )
            target_page = m.pages[c.ref_page]
            if c.ref_chunk >= len(target_page.chunks):
                raise ArchiveError(
                    f"引用越界：第 {p.index + 1} 页第 {j + 1} 块引用第 "
                    f"{c.ref_page + 1} 页「{target_page.name}」的第 {c.ref_chunk + 1} 块，"
                    f"但该基准页只有 {len(target_page.chunks)} 块"
                )
            target = target_page.chunks[c.ref_chunk]
            if target.kind != KIND_DIRECT:
                raise ArchiveError(
                    f"引用越界/非法：被引用的基准页第 {c.ref_page + 1} 页第 "
                    f"{c.ref_chunk + 1} 块本身是引用块，基准块必须直存"
                )
            if target.length != c.length or target.crc32 != c.crc32:
                raise ArchiveError(
                    f"块长或校验不符：第 {p.index + 1} 页第 {j + 1} 个引用块与"
                    f"基准第 {c.ref_page + 1} 页第 {c.ref_chunk + 1} 块的"
                    "块长/CRC 不一致"
                )


def _assemble_page(f: "BinaryIO", m: ArchiveManifest, p: PageRecord) -> Iterator[bytes]:
    """按页序把直存载荷 / 基准引用拼成该页的解压字节流（每块 ≤64KiB）。"""
    for c in p.chunks:
        if c.kind == KIND_DIRECT:
            f.seek(c.payload_offset)
            data = f.read(c.length)
            if len(data) != c.length:
                raise ArchiveError(
                    f"留档包已截断：第 {p.index + 1} 页第块载荷读取不完整"
                )
            yield data
        else:
            target = m.pages[c.ref_page].chunks[c.ref_chunk]  # type: ignore[index]
            f.seek(target.payload_offset)
            data = f.read(target.length)
            if len(data) != target.length:
                raise ArchiveError(
                    f"留档包已截断：引用的基准块载荷读取不完整（第 {p.index + 1} 页）"
                )
            yield data


def _verify_content(path: str, m: ArchiveManifest) -> None:
    """逐页重组并校验整页 CRC，同时校验文件尾整包 CRC。"""
    file_size = os.path.getsize(path)
    with open(path, "rb") as f:
        for p in m.pages:
            crc = 0
            total = 0
            for block in _assemble_page(f, m, p):
                crc = zlib.crc32(block, crc)
                total += len(block)
            if total != p.length:
                raise ArchiveError(
                    f"页长不符：第 {p.index + 1} 页「{p.name}」重组后为 {total} 字节，"
                    f"记录页长 {p.length} 字节"
                )
            if (crc & _MASK32) != p.crc32:
                raise ArchiveError(
                    f"校验不符：第 {p.index + 1} 页「{p.name}」整页 CRC32 不匹配"
                    f"（记录 0x{p.crc32:08X}，实际 0x{crc & _MASK32:08X}），"
                    "页内容已损坏或引用关系错误"
                )

        # 文件尾 CRC：覆盖除最后 4 字节外的整个文件
        f.seek(0)
        remain = file_size - 4
        crc = 0
        while remain > 0:
            n = min(CHUNK_SIZE, remain)
            block = f.read(n)
            if not block:
                raise ArchiveError("留档包已截断：读取整包校验区时遇到文件末尾")
            crc = zlib.crc32(block, crc)
            remain -= len(block)
        footer_raw = f.read(4)
        if len(footer_raw) != 4:
            raise ArchiveError("留档包已截断：缺少文件尾 CRC")
        footer = _U32.unpack(footer_raw)[0]
        if (crc & _MASK32) != footer:
            raise ArchiveError(
                "校验不符：留档包文件尾整包 CRC32 不匹配"
                f"（记录 0x{footer:08X}，计算 0x{crc & _MASK32:08X}），"
                "文件可能被截断、篡改或损坏"
            )


def validate_archive(path: str) -> ArchiveManifest:
    """完整校验留档包：结构 + 语义规则 + 块/页/整包校验和。

    任何不满足都抛 :class:`ArchiveError`（中文原因）；成功返回清单。
    """
    m = read_manifest(path)
    _semantic_checks(m)
    _verify_content(path, m)
    return m


# ---------------------------------------------------------------- 还原 UTF-8 ZIP


def write_restored_zip(arc_path: str, m: ArchiveManifest, zip_path: str) -> None:
    """把校验通过的留档包还原为统一 UTF-8 页名的 Stored ZIP。

    页序、页名与每页解压内容与留档包记录逐字节一致；输出不重新压缩，
    因此 ZIP 内每个条目解压后即原页字节。
    """
    os.makedirs(os.path.dirname(os.path.abspath(zip_path)), exist_ok=True)
    tmp_path = zip_path + ".tmp"
    central: list[tuple[bytes, int, int, int]] = []
    try:
        with open(arc_path, "rb") as af, open(tmp_path, "wb") as out:
            for p in m.pages:
                name_b = p.name.encode("utf-8")
                if len(name_b) > zipx.MAX_NAME_BYTES:
                    raise ArchiveError(f"第 {p.index + 1} 页页名 UTF-8 超长")
                local_offset = out.tell()
                out.write(
                    struct.pack(
                        "<4sHHHHHIIIHH",
                        zipx.LOCAL_FILE_SIG,
                        20,
                        zipx.FLAG_UTF8,
                        zipx.METHOD_STORED,
                        0,
                        0x21,
                        p.crc32,
                        p.length,
                        p.length,
                        len(name_b),
                        0,
                    )
                )
                out.write(name_b)

                crc = 0
                total = 0
                for block in _assemble_page(af, m, p):
                    out.write(block)
                    crc = zlib.crc32(block, crc)
                    total += len(block)
                if total != p.length or (crc & _MASK32) != p.crc32:
                    raise ArchiveError(
                        f"还原第 {p.index + 1} 页时校验失败，已中止且不产出 ZIP"
                    )
                central.append((name_b, local_offset, p.crc32, p.length))

            cd_offset = out.tell()
            for name_b, local_offset, crc, length in central:
                out.write(
                    struct.pack(
                        "<4sHHHHHHIIIHHHHHII",
                        zipx.CENTRAL_DIR_SIG,
                        0x0314,
                        20,
                        zipx.FLAG_UTF8,
                        zipx.METHOD_STORED,
                        0,
                        0x21,
                        crc,
                        length,
                        length,
                        len(name_b),
                        0,
                        0,
                        0,
                        0,
                        0,
                        local_offset,
                    )
                )
                out.write(name_b)
            cd_size = out.tell() - cd_offset
            out.write(
                struct.pack(
                    "<4sHHHHIIH",
                    zipx.EOCD_SIG,
                    0,
                    0,
                    len(central),
                    len(central),
                    cd_size,
                    cd_offset,
                    0,
                )
            )
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp_path, zip_path)
    except BaseException:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def restore_archive(arc_path: str, zip_path: str) -> ArchiveManifest:
    """校验留档包并还原 ZIP；校验失败抛 ArchiveError 且不留下成品。"""
    m = validate_archive(arc_path)
    write_restored_zip(arc_path, m, zip_path)
    return m


# ---------------------------------------------------------------- CLI


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LDARCPK1 留档包校验 / 还原工具（纯标准库）")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_info = sub.add_parser("info", help="解析并完整校验，输出清单摘要")
    p_info.add_argument("arc")
    p_verify = sub.add_parser("verify", help="仅校验，成功返回 0")
    p_verify.add_argument("arc")
    p_restore = sub.add_parser("restore", help="校验并还原为 UTF-8 ZIP")
    p_restore.add_argument("arc")
    p_restore.add_argument("zip_out")
    args = parser.parse_args(argv)

    try:
        if args.cmd == "restore":
            m = restore_archive(args.arc, args.zip_out)
            print(
                f"[archive] 校验通过并已还原 {m.page_count} 页 -> {args.zip_out} "
                f"（展开 {m.expanded_bytes:,} 字节，直存 {m.direct_bytes:,} 字节，"
                f"基准页 {[b + 1 for b in m.baseline]}）"
            )
            return 0
        m = validate_archive(args.arc)
        print(
            f"[archive] 校验通过：{m.page_count} 页，基准页 "
            f"{[b + 1 for b in m.baseline]}，切块 {m.total_chunks}，"
            f"展开 {m.expanded_bytes:,} 字节，直存 {m.direct_bytes:,} 字节，"
            f"文件 {os.path.getsize(args.arc):,} 字节"
        )
        if args.cmd == "info":
            for p in m.pages:
                kinds = {"direct": 0, "ref": 0}
                for c in p.chunks:
                    kinds["direct" if c.kind == KIND_DIRECT else "ref"] += 1
                print(
                    f"  第 {p.index + 1:2d} 页 {p.name!r}: {p.length:,} 字节, "
                    f"{len(p.chunks)} 块（直存 {kinds['direct']} / 引用 {kinds['ref']}）"
                )
        return 0
    except ArchiveError as exc:
        print(f"[archive] 拒绝：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())
