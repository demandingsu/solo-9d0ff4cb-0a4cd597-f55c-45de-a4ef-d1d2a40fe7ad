#!/usr/bin/env python3
"""生成本任务约定的留档包样包与各类损坏留档包样本（纯标准库，分块流式）。

产物（均在 samples/ 下，可重复运行、幂等）：

1. ``sample_shared_96MiB.zip``
   12 页 × 8 MiB = 展开 96 MiB 的源 ZIP（Deflate，UTF-8 页名）。
   每页 128 个 64 KiB 块；第 0 块是全册共用版头 POOL[0]、末块是共用版尾 POOL[15]，
   中间 72 块在该页分到的 4 个“底表块”池（16 个池块按页分组）中循环，
   其余 54 块为该页独有正文。前 4 页的底表池恰好覆盖全部 16 个共享块，
   因此 cap=4 时最优基准为第 1～4 页，其余页的共享块全部改存引用。

2. ``sample_archive_96MiB.arc``
   用服务自身的 ``app.archive.build_archive(cap=4)`` 生成的合法二进制留档包，
   展开总字节精确为 96 MiB，含大量跨页相同块引用。

3. ``sample_archive_corrupt.arc``
   合法 96 MiB 样包的副本，在首个直存块载荷中翻转 1 字节，触发“校验不符”。

4. 小型损坏样本（每个仅数 KB，分别对应一类拒绝原因，便于 HTTP/手工验证）：
   ``sample_archive_bad_magic.arc``            魔数错误
   ``sample_archive_truncated.arc``           截断
   ``sample_archive_bad_length.arc``          块长不符
   ``sample_archive_bad_checksum.arc``        块校验不符
   ``sample_archive_baseline_ref.arc``        基准页含引用
   ``sample_archive_ref_nonbaseline.arc``     引用非基准页
   ``sample_archive_ref_out_of_range.arc``    引用越界

脚本自身不把 96 MiB 内容整体放入内存（块按需生成/缓存 16 个共享块各 64 KiB）。
"""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from app import archive, zipx  # noqa: E402

SAMPLE_DIR = os.path.join(ROOT, "samples")

PAGE_COUNT = 12
PAGE_SIZE = 8 * 1024 * 1024
CHUNK = 64 * 1024
CHUNKS_PER_PAGE = PAGE_SIZE // CHUNK  # 128
POOL_SIZE = 16

SHARED_ZIP = os.path.join(SAMPLE_DIR, "sample_shared_96MiB.zip")
GOOD_ARC = os.path.join(SAMPLE_DIR, "sample_archive_96MiB.arc")
CORRUPT_ARC = os.path.join(SAMPLE_DIR, "sample_archive_corrupt.arc")
BAD_MAGIC_ARC = os.path.join(SAMPLE_DIR, "sample_archive_bad_magic.arc")
TRUNCATED_ARC = os.path.join(SAMPLE_DIR, "sample_archive_truncated.arc")
BAD_LENGTH_ARC = os.path.join(SAMPLE_DIR, "sample_archive_bad_length.arc")
BAD_CHECKSUM_ARC = os.path.join(SAMPLE_DIR, "sample_archive_bad_checksum.arc")
BASELINE_REF_ARC = os.path.join(SAMPLE_DIR, "sample_archive_baseline_ref.arc")
REF_NONBASE_ARC = os.path.join(SAMPLE_DIR, "sample_archive_ref_nonbaseline.arc")
REF_RANGE_ARC = os.path.join(SAMPLE_DIR, "sample_archive_ref_out_of_range.arc")

PAGE_NAMES = [f"共享扫描册-第{i + 1:02d}页-底表版头.txt" for i in range(PAGE_COUNT)]

MASK = 0xFFFFFFFF


# ---------------------------------------------------------------- 确定性块内容

def _pool_block(k: int) -> bytes:
    """64 KiB 可读“底表/版头”块：重复行，跨页逐字节相同且高压缩比。"""
    row = (
        f"[同册共用底表块 {k:02d}] 档案扫描册 版头/表底 编号-{k:02d}-2026 "
        "共用底表行 ABCDEFGH 0123456789 归档留存\n"
    ).encode("utf-8")
    reps = (CHUNK + len(row) - 1) // len(row)
    return (row * reps)[:CHUNK]


POOL_BLOCKS = [_pool_block(k) for k in range(POOL_SIZE)]


def _unique_block(page: int, slot: int) -> bytes:
    """每页每槽独有的 64 KiB 正文块：512 字节确定性伪随机 tile 重复 128 次。"""
    seed = (page * 7919 + slot * 104729 + 17) & MASK
    tile = bytearray(512)
    state = seed
    for i in range(512):
        state = (state * 1103515245 + 12345) & MASK
        tile[i] = (state >> 16) & 0xFF
    return bytes(tile) * (CHUNK // 512)


def page_specs(page: int) -> list[tuple[str, int]]:
    """返回某页 128 个块的规格（按切块顺序）：('pool', k) 或 ('uniq', slot)。"""
    subset = [(4 * page + t) % POOL_SIZE for t in range(4)]
    specs: list[tuple[str, int]] = [("pool", 0)]            # 全册共用版头
    for s in range(1, 73):                                   # 72 个本页底表块循环
        specs.append(("pool", subset[s % 4]))
    for s in range(73, 127):                                 # 54 个本页独有块
        specs.append(("uniq", s))
    specs.append(("pool", 15))                              # 全册共用版尾
    assert len(specs) == CHUNKS_PER_PAGE
    return specs


def iter_page_blocks(page: int):
    for kind, tag in page_specs(page):
        if kind == "pool":
            yield POOL_BLOCKS[tag]
        else:
            yield _unique_block(page, tag)


# ---------------------------------------------------------------- 共享源 ZIP

def build_shared_zip(path: str) -> None:
    """把同一套页块写成 Deflate + UTF-8 标志的扁平 ZIP（流式压缩）。"""
    central = []
    with open(path, "wb") as z:
        for p, name in enumerate(PAGE_NAMES):
            name_b = name.encode("utf-8")
            compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
            comp_parts = bytearray()
            crc = 0
            total = 0
            for block in iter_page_blocks(p):
                crc = zlib.crc32(block, crc)
                total += len(block)
                comp_parts += compressor.compress(block)
            comp_parts += compressor.flush()
            blob = bytes(comp_parts)

            local_offset = z.tell()
            z.write(struct.pack(
                "<4sHHHHHIIIHH",
                zipx.LOCAL_FILE_SIG, 20, zipx.FLAG_UTF8, zipx.METHOD_DEFLATED,
                0, 0x21, crc & MASK, len(blob), total, len(name_b), 0,
            ))
            z.write(name_b)
            z.write(blob)
            central.append((name_b, crc & MASK, len(blob), total, local_offset))

        cd_offset = z.tell()
        for name_b, crc, comp_size, uncomp_size, local_offset in central:
            z.write(struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                zipx.CENTRAL_DIR_SIG, 0x0314, 20, zipx.FLAG_UTF8,
                zipx.METHOD_DEFLATED, 0, 0x21,
                crc, comp_size, uncomp_size, len(name_b),
                0, 0, 0, 0, 0, local_offset,
            ))
            z.write(name_b)
        cd_size = z.tell() - cd_offset
        z.write(struct.pack(
            "<4sHHHHIIH", zipx.EOCD_SIG, 0, 0,
            len(central), len(central), cd_size, cd_offset, 0,
        ))
        z.flush()
        os.fsync(z.fileno())


# ---------------------------------------------------------------- 原始小 arc 构造（用于语义损坏样本）

def write_raw_arc(path: str, pages: list[dict], baseline: list[int]) -> None:
    """按 LDARCPK1 布局手工打包；pages 中块记录为：
    直存 ``("d", length, crc32, payload)``；引用 ``("r", length, crc32, ref_page, ref_chunk)``。
    头部/尾部 CRC 均正确，以便把失败点精确留在目标语义规则上。
    """
    with open(path, "wb") as f:
        w = archive._CrcWriter(f)
        bc = len(baseline)
        header = (
            archive.ARC_MAGIC
            + struct.pack("<HHII", archive.ARC_VERSION, 0, len(pages), bc)
            + struct.pack(f"<{bc}I", *baseline)
        )
        total_chunks = sum(len(pg["chunks"]) for pg in pages)
        expanded = sum(pg["length"] for pg in pages)
        direct = sum(
            rec[1] for pg in pages for rec in pg["chunks"] if rec[0] == "d"
        )
        header += struct.pack("<IQQ", total_chunks, expanded, direct)
        w.write(header)
        w.u32(zlib.crc32(header) & MASK)

        for pg in pages:
            name_b = pg["name"].encode("utf-8")
            w.u16(len(name_b))
            w.write(name_b)
            w.u64(pg["length"])
            w.u32(pg["crc"])
            w.u32(len(pg["chunks"]))
            for rec in pg["chunks"]:
                if rec[0] == "d":
                    _, length, crc, payload = rec
                    w.u8(archive.KIND_DIRECT)
                    w.u32(length)
                    w.u32(crc)
                    w.write(payload)
                else:
                    _, length, crc, ref_page, ref_chunk = rec
                    w.u8(archive.KIND_REF)
                    w.u32(length)
                    w.u32(crc)
                    w.u32(ref_page)
                    w.u32(ref_chunk)
        f.write(struct.pack("<I", w.crc & MASK))
        f.flush()
        os.fsync(f.fileno())


def _flip_byte(path: str, offset: int) -> None:
    with open(path, "r+b") as f:
        f.seek(offset)
        b = f.read(1)
        f.seek(offset)
        f.write(bytes([b[0] ^ 0xFF]))
        f.flush()
        os.fsync(f.fileno())


def _copy_file(src: str, dst: str) -> None:
    with open(src, "rb") as a, open(dst, "wb") as b:
        while True:
            chunk = a.read(CHUNK)
            if not chunk:
                break
            b.write(chunk)
        b.flush()
        os.fsync(b.fileno())


# ---------------------------------------------------------------- 主流程

def main() -> int:
    os.makedirs(SAMPLE_DIR, exist_ok=True)
    expected_expanded = PAGE_COUNT * PAGE_SIZE

    print(f"[samples] 生成跨页共享源 ZIP：{SHARED_ZIP}")
    build_shared_zip(SHARED_ZIP)
    print(f"[samples]   源 ZIP {os.path.getsize(SHARED_ZIP):,} 字节，"
          f"展开 {expected_expanded:,} 字节（96 MiB），{PAGE_COUNT} 页 × {CHUNKS_PER_PAGE} 块")

    print(f"[samples] 用服务归档器生成合法留档包：{GOOD_ARC}（cap=4）")
    sources = [
        archive.PageSource(PAGE_NAMES[p], lambda p=p: iter_page_blocks(p))
        for p in range(PAGE_COUNT)
    ]
    result = archive.build_archive(GOOD_ARC, sources, cap=4)
    plan = result.plan
    print(f"[samples]   最优基准（1 基页码）：{plan.baseline_pages_1based}；"
          f"直存 {plan.direct_bytes:,} 字节（{plan.direct_bytes / 1024 / 1024:.2f} MiB）；"
          f"节省 {plan.saved_bytes:,} 字节；arc {result.size:,} 字节")

    manifest = archive.validate_archive(GOOD_ARC)
    assert manifest.expanded_bytes == expected_expanded, manifest.expanded_bytes
    assert manifest.page_count == PAGE_COUNT
    assert plan.direct_bytes < expected_expanded, "共享样包应产生显著去重"
    print("[samples]   合法留档包完整校验通过（结构/语义/块/页/整包 CRC）")

    # 主损坏样本：首个直存块载荷翻转 1 字节 -> 校验不符
    print(f"[samples] 生成校验损坏样本：{CORRUPT_ARC}")
    _copy_file(GOOD_ARC, CORRUPT_ARC)
    first_direct = next(
        c for pg in manifest.pages for c in pg.chunks
        if c.kind == archive.KIND_DIRECT
    )
    assert first_direct.payload_offset is not None
    _flip_byte(CORRUPT_ARC, first_direct.payload_offset)
    try:
        archive.validate_archive(CORRUPT_ARC)
    except archive.ArchiveError as exc:
        assert "校验不符" in str(exc), str(exc)
        print(f"[samples]   损坏样本按预期被拒：{str(exc).split('；')[0]}")
    else:
        raise AssertionError("损坏样本竟然通过了校验")

    # 小型合法基底，用于派生结构类损坏样本
    tmp_dir = tempfile.mkdtemp(prefix="arc-sample-tiny-")
    tiny_good = os.path.join(tmp_dir, "tiny.arc")
    tiny_pages = [
        archive.PageSource("tiny-0-基准.txt",
                           lambda: iter([b"tiny baseline shared header " * 120])),
        archive.PageSource("tiny-1-次页.txt",
                           lambda: iter([b"tiny second page unique body " * 120])),
    ]
    tiny_res = archive.build_archive(tiny_good, tiny_pages, cap=1)
    tiny_m = archive.read_manifest(tiny_good)
    print(f"[samples] 小型基底 arc：{tiny_res.size} 字节，基准 {tiny_res.plan.baseline_pages_1based}")

    # 1) 魔数错误
    _copy_file(tiny_good, BAD_MAGIC_ARC)
    with open(BAD_MAGIC_ARC, "r+b") as f:
        f.seek(0)
        f.write(b"BADMAGIC")
    _expect_reject(BAD_MAGIC_ARC, "魔数")

    # 2) 截断（去掉末尾 96 字节，落入最后一块载荷/文件尾）
    _copy_file(tiny_good, TRUNCATED_ARC)
    sz = os.path.getsize(TRUNCATED_ARC)
    with open(TRUNCATED_ARC, "r+b") as f:
        f.truncate(sz - 96)
    _expect_reject(TRUNCATED_ARC, "截断")

    # 3) 块长不符：篡改第一个块的 chunk_len 字段
    _copy_file(tiny_good, BAD_LENGTH_ARC)
    target = tiny_m.pages[0].chunks[0]
    with open(BAD_LENGTH_ARC, "r+b") as f:
        f.seek(target.length_field_offset)
        f.write(struct.pack("<I", 999_999))
    _expect_reject(BAD_LENGTH_ARC, "块长")

    # 4) 块校验不符：翻转小块载荷
    _copy_file(tiny_good, BAD_CHECKSUM_ARC)
    _flip_byte(BAD_CHECKSUM_ARC, target.payload_offset)
    _expect_reject(BAD_CHECKSUM_ARC, "校验不符")

    # 5) 基准页含引用
    payload_a = b"A" * 100
    payload_b = b"B" * 100
    write_raw_arc(BASELINE_REF_ARC, [
        {"name": "基准页却含引用.txt", "length": 100,
         "crc": zlib.crc32(payload_a) & MASK,
         "chunks": [("r", 100, 0, 0, 0)]},
        {"name": "普通页.txt", "length": 100,
         "crc": zlib.crc32(payload_b) & MASK,
         "chunks": [("d", 100, zlib.crc32(payload_b) & MASK, payload_b)]},
    ], baseline=[0])
    _expect_reject(BASELINE_REF_ARC, "基准页含引用")

    # 6) 引用非基准页
    write_raw_arc(REF_NONBASE_ARC, [
        {"name": "基准页.txt", "length": 100,
         "crc": zlib.crc32(payload_a) & MASK,
         "chunks": [("d", 100, zlib.crc32(payload_a) & MASK, payload_a)]},
        {"name": "引用了非基准页.txt", "length": 100, "crc": 0,
         "chunks": [("r", 100, 0, 1, 0)]},
    ], baseline=[0])
    _expect_reject(REF_NONBASE_ARC, "引用非基准页")

    # 7) 引用越界
    write_raw_arc(REF_RANGE_ARC, [
        {"name": "基准页.txt", "length": 100,
         "crc": zlib.crc32(payload_a) & MASK,
         "chunks": [("d", 100, zlib.crc32(payload_a) & MASK, payload_a)]},
        {"name": "引用块号越界.txt", "length": 100, "crc": 0,
         "chunks": [("r", 100, 0, 0, 7)]},
    ], baseline=[0])
    _expect_reject(REF_RANGE_ARC, "越界")

    print("[samples] 全部样包与 7 类损坏样本已生成并逐一验证拒绝原因：")
    for p in (SHARED_ZIP, GOOD_ARC, CORRUPT_ARC, BAD_MAGIC_ARC, TRUNCATED_ARC,
              BAD_LENGTH_ARC, BAD_CHECKSUM_ARC, BASELINE_REF_ARC,
              REF_NONBASE_ARC, REF_RANGE_ARC):
        print(f"  {os.path.basename(p):42s} {os.path.getsize(p):>12,} 字节")
    return 0


def _expect_reject(path: str, keyword: str) -> None:
    try:
        archive.validate_archive(path)
    except archive.ArchiveError as exc:
        assert keyword in str(exc), f"{os.path.basename(path)} 期望含 {keyword!r}，实际：{exc}"
        print(f"[samples]   {os.path.basename(path)} -> {keyword} 类拒绝原因 ✔")
        return
    raise AssertionError(f"{path} 应当被拒绝（期望原因含 {keyword}）")


if __name__ == "__main__":
    sys.exit(main())
