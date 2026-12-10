#!/usr/bin/env python3
"""留档包（app.archive）单元测试 + WSGI 端到端测试（纯标准库）。

覆盖：
- 64 KiB 固定切块 / 末块余量；
- 构建 -> 校验 -> 还原 ZIP 的逐字节往返（含跨页引用、多块、末块）；
- 最优基准枚举与暴力枚举一致性（随机小实例，cap=1..4，平局规则）；
- 六类损坏样本的中文原因：魔数 / 截断 / 块长 / 页长 / 基准页含引用 /
  引用非基准页 / 越界 / 校验不符；
- WSGI 全流程：上传共享块 ZIP -> 校对提交 finalize -> 结果页要素 ->
  下载 arc -> 上传 arc 还原 ZIP 逐字节一致；损坏包 400 后好包照常；
  >32 页拦截并保留校对页名；校对 ZIP 下载。
- 仓库内置 96 MiB 共享样包与全部损坏样本（若已由 make_archive_samples.py 生成）。
"""

from __future__ import annotations

import io
import os
import re
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
import zlib
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import archive  # noqa: E402
from app.webapp import Application  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_DIR = os.path.join(ROOT, "samples")
GOOD_96 = os.path.join(SAMPLE_DIR, "sample_archive_96MiB.arc")
CORRUPT_96 = os.path.join(SAMPLE_DIR, "sample_archive_corrupt.arc")

MASK = 0xFFFFFFFF
H_BLOCK = b"H" * archive.CHUNK_SIZE
M_BLOCK = bytes((i * 5 + 11) & 0xFF for i in range(archive.CHUNK_SIZE))


def make_zip(path: str, entries: list[dict]) -> None:
    """entries: [{"name": str, "data": bytes, "flag": int?}]，手写 Stored/Deflate ZIP。"""
    local_records = []
    with open(path, "wb") as z:
        for e in entries:
            name_b = e["name"].encode("utf-8") if e.get("utf8", True) else e["name"].encode("gbk")
            data = e["data"]
            method = e.get("method", 0)
            flag = e.get("flag", 0x0800 if e.get("utf8", True) else 0)
            crc = zlib.crc32(data) & MASK
            if method == 8:
                co = zlib.compressobj(6, zlib.DEFLATED, -15)
                blob = co.compress(data) + co.flush()
            else:
                blob = data
            offset = z.tell()
            z.write(struct.pack("<4sHHHHHIIIHH",
                                b"PK\x03\x04", 20, flag, method, 0, 0x21,
                                crc, len(blob), len(data), len(name_b), 0))
            z.write(name_b)
            z.write(blob)
            local_records.append((name_b, flag, method, crc, len(blob), len(data), offset))
        cd_offset = z.tell()
        for name_b, flag, method, crc, cs, us, offset in local_records:
            z.write(struct.pack("<4sHHHHHHIIIHHHHHII",
                                b"PK\x01\x02", 0x0314, 20, flag, method, 0, 0x21,
                                crc, cs, us, len(name_b), 0, 0, 0, 0, 0, offset))
            z.write(name_b)
        cd_size = z.tell() - cd_offset
        n = len(local_records)
        z.write(struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, n, n, cd_size, cd_offset, 0))


def raw_arc(path: str, pages: list[dict], baseline: list[int]) -> None:
    """与 tools/make_archive_samples.py 相同的底层打包器，用于制造语义非法包。"""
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
        direct = sum(rec[1] for pg in pages for rec in pg["chunks"] if rec[0] == "d")
        header += struct.pack("<IQQ", total_chunks, expanded, direct)
        w.write(header)
        w.u32(zlib.crc32(header) & MASK)
        for pg in pages:
            nb = pg["name"].encode("utf-8")
            w.u16(len(nb))
            w.write(nb)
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
                    _, length, crc, rp, rc = rec
                    w.u8(archive.KIND_REF)
                    w.u32(length)
                    w.u32(crc)
                    w.u32(rp)
                    w.u32(rc)
        f.write(struct.pack("<I", w.crc & MASK))


class ChunkSplitTests(unittest.TestCase):
    def test_boundaries_and_remainder(self):
        # 一次给入整段，应切成 64KiB 整块 + 余量
        data = bytes((i * 3) & 0xFF for i in range(archive.CHUNK_SIZE * 2 + 12345))
        blocks = list(archive.split_fixed(iter([data])))
        self.assertEqual([len(b) for b in blocks],
                         [archive.CHUNK_SIZE, archive.CHUNK_SIZE, 12345])
        self.assertEqual(b"".join(blocks), data)

    def test_piecewise_stream(self):
        pieces = [b"a" * 100, b"b" * (archive.CHUNK_SIZE - 50), b"c" * 70]
        blocks = list(archive.split_fixed(iter(pieces)))
        self.assertEqual(len(blocks), 2)
        self.assertEqual(len(blocks[0]), archive.CHUNK_SIZE)
        self.assertEqual(len(blocks[1]), 120)
        self.assertEqual(b"".join(blocks), b"".join(pieces))

    def test_exact_multiple_has_no_short_last(self):
        data = b"z" * (archive.CHUNK_SIZE * 3)
        blocks = list(archive.split_fixed(iter([data])))
        self.assertEqual([len(b) for b in blocks], [archive.CHUNK_SIZE] * 3)


class RoundTripTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arc-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _four_pages(self):
        tail = b"tail-remainder-" * 200  # 3000 字节
        pages_bytes = [
            H_BLOCK + M_BLOCK + tail,
            H_BLOCK + b"page2-unique-body-" * 2000,
            H_BLOCK + M_BLOCK + b"page3-tail-data" * 100,
            H_BLOCK + b"page4-body-data" * 3000,
        ]
        names = ["校对页-甲.txt", "校对页-乙.txt", "校对页-丙.txt", "校对页-丁.txt"]
        sources = [
            archive.PageSource(names[i], lambda data=d: iter([data]))
            for i, d in enumerate(pages_bytes)
        ]
        return names, pages_bytes, sources

    def test_build_validate_restore_byte_identical(self):
        names, originals, sources = self._four_pages()
        arc_path = os.path.join(self.tmp, "p.arc")
        result = archive.build_archive(arc_path, sources, cap=4)
        plan = result.plan
        # 该夹具最优为单基准第 1 页（与第 3 页同价，平局取更小页码）
        self.assertEqual(plan.baseline, (0,))
        self.assertLess(plan.direct_bytes, plan.total_bytes)

        m = archive.validate_archive(arc_path)
        self.assertEqual([p.name for p in m.pages], names)
        self.assertEqual(m.expanded_bytes, sum(len(d) for d in originals))
        # 第 2、3、4 页的首块 H 必须是引用；第 3 页第二块 M 也引用基准
        kinds = [[c.kind for c in p.chunks] for p in m.pages]
        self.assertEqual(kinds[0], [archive.KIND_DIRECT] * 3)
        self.assertEqual(kinds[1][0], archive.KIND_REF)
        self.assertEqual(kinds[2][0], archive.KIND_REF)
        self.assertEqual(kinds[2][1], archive.KIND_REF)
        self.assertEqual(kinds[3][0], archive.KIND_REF)
        # 引用目标全部指向基准页 0 的合法块
        for p in m.pages[1:]:
            for c in p.chunks:
                if c.kind == archive.KIND_REF:
                    self.assertEqual(c.ref_page, 0)
                    self.assertLess(c.ref_chunk, len(m.pages[0].chunks))

        zip_path = os.path.join(self.tmp, "restored.zip")
        archive.restore_archive(arc_path, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            self.assertEqual(z.namelist(), names)
            self.assertTrue(all(i.flag_bits & 0x0800 for i in z.infolist()))
            for name, expected in zip(names, originals):
                self.assertEqual(z.read(name), expected)

    def test_cap_one_forces_single_baseline(self):
        _names, _orig, sources = self._four_pages()
        arc_path = os.path.join(self.tmp, "p1.arc")
        result = archive.build_archive(arc_path, sources, cap=1)
        self.assertEqual(len(result.plan.baseline), 1)
        m = archive.validate_archive(arc_path)
        self.assertEqual(m.baseline, result.plan.baseline)

    def test_empty_page_supported(self):
        sources = [
            archive.PageSource("empty.txt", lambda: iter([b""])),
            archive.PageSource("full.txt", lambda: iter([H_BLOCK])),
        ]
        arc_path = os.path.join(self.tmp, "empty.arc")
        archive.build_archive(arc_path, sources, cap=1)
        m = archive.validate_archive(arc_path)
        self.assertEqual(len(m.pages[0].chunks), 0)
        zip_path = os.path.join(self.tmp, "empty.zip")
        archive.restore_archive(arc_path, zip_path)
        with zipfile.ZipFile(zip_path) as z:
            self.assertEqual(z.read("empty.txt"), b"")
            self.assertEqual(z.read("full.txt"), H_BLOCK)


class OptimizerTests(unittest.TestCase):
    @staticmethod
    def _rand_pages(seed, n):
        import random
        rnd = random.Random(seed)
        pages = []
        for p in range(n):
            chunks = []
            for _j in range(rnd.randint(0, 6)):
                key = bytes(rnd.randrange(0, 8) for _ in range(rnd.randint(1, 4)))
                length = rnd.choice([1, 100, archive.CHUNK_SIZE, archive.CHUNK_SIZE + 7])
                chunks.append(archive.ChunkInfo(length=length, crc32=0, digest=hashlib_sha(key)))
            pages.append(archive.PageIndex(name=f"p{p}", length=sum(c.length for c in chunks),
                                           crc32=0, chunks=chunks))
        return pages

    def test_matches_exhaustive_bruteforce(self):
        for seed in range(60):
            n = 1 + seed % 8
            pages = self._rand_pages(seed, n)
            total = sum(p.length for p in pages)
            for cap in range(1, 5):
                plan = archive.choose_plan(pages, cap)
                self.assertLessEqual(len(plan.baseline), min(cap, n))
                self.assertEqual(plan.total_bytes, total)
                # 独立暴力：枚举所有 1..cap 子集，按规则重算直存字节
                best = None
                for r in range(1, min(cap, n) + 1):
                    for combo in __import__("itertools").combinations(range(n), r):
                        base_keys = set()
                        cost = 0
                        for b in combo:
                            cost += pages[b].length
                            base_keys.update(c.key for c in pages[b].chunks)
                        bset = set(combo)
                        for p, page in enumerate(pages):
                            if p in bset:
                                continue
                            for c in page.chunks:
                                if c.key not in base_keys:
                                    cost += c.length
                        key = (cost, r, combo)
                        if best is None or key < best[0]:
                            best = (key, combo, cost)
                self.assertEqual(plan.baseline, best[1],
                                 f"seed={seed} cap={cap}: {plan.baseline} vs {best[1]}")
                self.assertEqual(plan.direct_bytes, best[2])
                # 规划代价必须等于写出规则的实算代价
                self.assertEqual(
                    plan.direct_bytes, archive._direct_cost(pages, plan.baseline)
                )

    def test_invalid_cap_rejected(self):
        pages = [archive.PageIndex("a", 1, 0, [])]
        for bad in (0, 5, -1, "x"):
            with self.assertRaises(archive.ArchiveError):
                archive.choose_plan(pages, bad)


def hashlib_sha(data: bytes) -> bytes:
    import hashlib
    return hashlib.sha256(data).digest()


class CorruptionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="arc-bad-")
        # 一个合法的两页小 arc 作为变异基底
        self.good = os.path.join(self.tmp, "good.arc")
        sources = [
            archive.PageSource("b0.txt", lambda: iter([b"A" * 100])),
            archive.PageSource("p1.txt", lambda: iter([b"B" * 100])),
        ]
        archive.build_archive(self.good, sources, cap=1)
        self.m = archive.read_manifest(self.good)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _copy(self, name):
        p = os.path.join(self.tmp, name)
        shutil.copyfile(self.good, p)
        return p

    def test_bad_magic(self):
        p = self._copy("magic.arc")
        with open(p, "r+b") as f:
            f.seek(0)
            f.write(b"XXXXMAGIC")
        with self.assertRaisesRegex(archive.ArchiveError, "魔数"):
            archive.validate_archive(p)

    def test_truncated(self):
        p = self._copy("trunc.arc")
        with open(p, "r+b") as f:
            f.truncate(os.path.getsize(p) - 40)
        with self.assertRaisesRegex(archive.ArchiveError, "截断"):
            archive.validate_archive(p)

    def test_block_length_mismatch(self):
        p = self._copy("len.arc")
        off = self.m.pages[0].chunks[0].length_field_offset
        with open(p, "r+b") as f:
            f.seek(off)
            f.write(struct.pack("<I", 123456))
        with self.assertRaisesRegex(archive.ArchiveError, "块长不符"):
            archive.validate_archive(p)

    def test_page_length_mismatch(self):
        p = self._copy("plen.arc")
        off = self.m.pages[0].length_field_offset
        with open(p, "r+b") as f:
            f.seek(off)
            f.write(struct.pack("<Q", 99999999))
        with self.assertRaisesRegex(archive.ArchiveError, "页长不符"):
            archive.validate_archive(p)

    def test_checksum_mismatch(self):
        p = self._copy("crc.arc")
        off = self.m.pages[0].chunks[0].payload_offset
        with open(p, "r+b") as f:
            f.seek(off)
            b = f.read(1)
            f.seek(off)
            f.write(bytes([b[0] ^ 0xFF]))
        with self.assertRaisesRegex(archive.ArchiveError, "校验不符"):
            archive.validate_archive(p)

    def test_baseline_page_contains_reference(self):
        p = os.path.join(self.tmp, "baseref.arc")
        payload = b"A" * 100
        raw_arc(p, [
            {"name": "b0.txt", "length": 100, "crc": zlib.crc32(payload) & MASK,
             "chunks": [("r", 100, 0, 0, 0)]},
            {"name": "p1.txt", "length": 100, "crc": zlib.crc32(b"B" * 100) & MASK,
             "chunks": [("d", 100, zlib.crc32(b"B" * 100) & MASK, b"B" * 100)]},
        ], baseline=[0])
        with self.assertRaisesRegex(archive.ArchiveError, "基准页含引用"):
            archive.validate_archive(p)

    def test_reference_to_non_baseline_page(self):
        p = os.path.join(self.tmp, "refnon.arc")
        raw_arc(p, [
            {"name": "b0.txt", "length": 100, "crc": zlib.crc32(b"A" * 100) & MASK,
             "chunks": [("d", 100, zlib.crc32(b"A" * 100) & MASK, b"A" * 100)]},
            {"name": "p1.txt", "length": 100, "crc": 0,
             "chunks": [("r", 100, 0, 1, 0)]},
        ], baseline=[0])
        with self.assertRaisesRegex(archive.ArchiveError, "引用非基准页"):
            archive.validate_archive(p)

    def test_reference_out_of_bounds_chunk(self):
        p = os.path.join(self.tmp, "refrange.arc")
        raw_arc(p, [
            {"name": "b0.txt", "length": 100, "crc": zlib.crc32(b"A" * 100) & MASK,
             "chunks": [("d", 100, zlib.crc32(b"A" * 100) & MASK, b"A" * 100)]},
            {"name": "p1.txt", "length": 100, "crc": 0,
             "chunks": [("r", 100, 0, 0, 9)]},
        ], baseline=[0])
        with self.assertRaisesRegex(archive.ArchiveError, "越界"):
            archive.validate_archive(p)

    def test_bad_footer_crc(self):
        p = self._copy("footer.arc")
        with open(p, "r+b") as f:
            f.seek(os.path.getsize(p) - 4)
            f.write(struct.pack("<I", 0xDEADBEEF))
        with self.assertRaisesRegex(archive.ArchiveError, "校验不符"):
            archive.validate_archive(p)


class ShippedSampleTests(unittest.TestCase):
    @unittest.skipUnless(os.path.isfile(GOOD_96), "未生成 samples/sample_archive_96MiB.arc")
    def test_shipped_96mib_sample(self):
        m = archive.validate_archive(GOOD_96)
        self.assertEqual(m.page_count, 12)
        self.assertEqual(m.expanded_bytes, 12 * 8 * 1024 * 1024)
        self.assertLess(m.direct_bytes, m.expanded_bytes)
        self.assertEqual(m.baseline, (0, 1, 2, 3))
        # 还原后逐页与共享源 ZIP 一致
        src_zip = os.path.join(SAMPLE_DIR, "sample_shared_96MiB.zip")
        out = os.path.join(self._tmp(), "from-sample.zip")
        archive.restore_archive(GOOD_96, out)
        if os.path.isfile(src_zip):
            import zipfile as zf
            with zf.ZipFile(src_zip) as zsrc, zf.ZipFile(out) as zout:
                self.assertEqual(zsrc.namelist(), zout.namelist())
                for name in zsrc.namelist():
                    self.assertEqual(zout.read(name), zsrc.read(name), name)

    @unittest.skipUnless(os.path.isfile(CORRUPT_96), "缺少损坏样包")
    def test_shipped_corrupt_sample_rejected(self):
        with self.assertRaisesRegex(archive.ArchiveError, "校验不符"):
            archive.validate_archive(CORRUPT_96)

    @unittest.skipUnless(os.path.isfile(os.path.join(SAMPLE_DIR, "sample_archive_bad_magic.arc")),
                          "缺少派生损坏样本")
    def test_shipped_variants_all_rejected(self):
        expectations = {
            "sample_archive_bad_magic.arc": "魔数",
            "sample_archive_truncated.arc": "截断",
            "sample_archive_bad_length.arc": "块长不符",
            "sample_archive_bad_checksum.arc": "校验不符",
            "sample_archive_baseline_ref.arc": "基准页含引用",
            "sample_archive_ref_nonbaseline.arc": "引用非基准页",
            "sample_archive_ref_out_of_range.arc": "越界",
        }
        for fname, keyword in expectations.items():
            with self.subTest(fname=fname):
                with self.assertRaisesRegex(archive.ArchiveError, keyword):
                    archive.validate_archive(os.path.join(SAMPLE_DIR, fname))

    @staticmethod
    def _tmp():
        d = tempfile.mkdtemp(prefix="arc-shipped-")
        return d


class WsgiArchiveFlowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="wsgi-arc-")
        self.app = Application(self.tmp)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _request(self, method, path, body=b"", content_type=None):
        if "?" in path:
            path_only, query_string = path.split("?", 1)
        else:
            path_only, query_string = path, ""
        captured = {}

        def start_response(status, headers):
            captured["status"] = status
            captured["headers"] = dict(headers)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path_only,
            "QUERY_STRING": query_string,
            "CONTENT_LENGTH": str(len(body)),
            "CONTENT_TYPE": content_type or "",
            "wsgi.input": io.BytesIO(body),
        }
        result = self.app(environ, start_response)
        data = b"".join(result)
        if hasattr(result, "close"):
            result.close()
        return captured["status"], captured["headers"], data

    @staticmethod
    def _multipart(field, filename, payload, boundary="----arc-test-boundary",
                   extra_fields=None):
        parts = []
        for k, v in (extra_fields or {}).items():
            parts.append(
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
            )
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode()
        )
        body = b"".join(parts) + payload + f"\r\n--{boundary}--\r\n".encode()
        return body, f"multipart/form-data; boundary={boundary}"

    def _shared_zip(self):
        tail = b"tail-remainder-" * 200
        pages = [
            (["校后-甲.txt"], H_BLOCK + M_BLOCK + tail),
            (["校后-乙.txt"], H_BLOCK + b"page2-unique-body-" * 2000),
            (["校后-丙.txt"], H_BLOCK + M_BLOCK + b"page3-tail-data" * 100),
            (["校后-丁.txt"], H_BLOCK + b"page4-body-data" * 3000),
        ]
        src = os.path.join(self.tmp, "shared.zip")
        make_zip(src, [{"name": names[0], "data": data} for names, data in pages])
        return src, [n[0] for n, _ in pages], [d for _, d in pages]

    def test_full_finalize_arc_download_restore_and_resilience(self):
        src, final_names, originals = self._shared_zip()
        with open(src, "rb") as fh:
            payload = fh.read()
        body, ctype = self._multipart("zipfile", "shared.zip", payload,
                                      extra_fields={"encoding": "gbk"})
        status, _h, page = self._request("POST", "/analyze", body, ctype)
        self.assertEqual(status, "200 OK", page[:400])
        sid = re.search(rb'name="id" value="([0-9a-f]{32})"', page).group(1).decode()
        self.assertIn("baseline_limit".encode(), page)

        # 提交 finalize（cap=4），页名使用校对后的新名字
        form = ("id=" + sid + "&encoding=gbk&action=finalize&baseline_limit=4"
                + "".join(f"&name_{i}=" + quote(n)
                          for i, n in enumerate(final_names))).encode()
        status, _h, result_page = self._request(
            "POST", "/convert", form, "application/x-www-form-urlencoded")
        self.assertEqual(status, "200 OK", result_page[:500])
        text = result_page.decode("utf-8")
        for phrase in ("所选基准页码", "直存块总字节数", "下载二进制留档包",
                       "基准第 1 页", "校后-甲.txt"):
            self.assertIn(phrase, text)

        # JSON 方案接口
        status, _h, api = self._request("GET", f"/api/result/{sid}?limit=4")
        self.assertEqual(status, "200 OK")
        plan_json = json_loads(api)
        self.assertEqual(plan_json["baseline"], [0])
        self.assertEqual(plan_json["baseline_pages"], [1])
        self.assertEqual(plan_json["names"], final_names)

        # 下载 cap=4 的 arc（夹具最优仍是单基准 1）
        status, headers, arc_blob = self._request("GET", f"/download/arc/{sid}?limit=4")
        self.assertEqual(status, "200 OK", arc_blob[:200])
        self.assertIn("application/x-ld-archive", headers["Content-Type"])
        arc_path = os.path.join(self.tmp, "service.arc")
        with open(arc_path, "wb") as f:
            f.write(arc_blob)
        m = archive.validate_archive(arc_path)
        self.assertEqual([p.name for p in m.pages], final_names)
        self.assertEqual(m.baseline, (0,))

        # 下载保留的校对 ZIP
        status, headers, zip_blob = self._request("GET", f"/download/zip/{sid}")
        self.assertEqual(status, "200 OK")
        self.assertEqual(headers["Content-Type"], "application/zip")
        zip_path = os.path.join(self.tmp, "final.zip")
        with open(zip_path, "wb") as f:
            f.write(zip_blob)
        with zipfile.ZipFile(zip_path) as z:
            self.assertEqual(z.namelist(), final_names)
            for n, d in zip(final_names, originals):
                self.assertEqual(z.read(n), d)

        # 单独上传该 arc 还原 ZIP，逐字节一致
        body, ctype = self._multipart("arcfile", "service.arc", arc_blob)
        status, headers, restored = self._request("POST", "/restore-arc", body, ctype)
        self.assertEqual(status, "200 OK", restored[:300])
        self.assertEqual(headers["Content-Type"], "application/zip")
        restored_path = os.path.join(self.tmp, "restored.zip")
        with open(restored_path, "wb") as f:
            f.write(restored)
        with zipfile.ZipFile(restored_path) as z:
            self.assertEqual(z.namelist(), final_names)
            for n, d in zip(final_names, originals):
                self.assertEqual(z.read(n), d)

        # 损坏包（基准页含引用）-> 400 中文原因、不出包
        bad = os.path.join(self.tmp, "bad.arc")
        raw_arc(bad, [
            {"name": "b.txt", "length": 100, "crc": 0,
             "chunks": [("r", 100, 0, 0, 0)]},
            {"name": "c.txt", "length": 100,
             "crc": zlib.crc32(b"C" * 100) & MASK,
             "chunks": [("d", 100, zlib.crc32(b"C" * 100) & MASK, b"C" * 100)]},
        ], baseline=[0])
        with open(bad, "rb") as fh:
            bad_blob = fh.read()
        body, ctype = self._multipart("arcfile", "bad.arc", bad_blob)
        status, _h, err_page = self._request("POST", "/restore-arc", body, ctype)
        self.assertEqual(status, "400 Bad Request")
        self.assertIn("基准页含引用".encode(), err_page)
        self.assertIn("不出包".encode(), err_page)

        # 进程内后续好包照常处理
        body, ctype = self._multipart("arcfile", "good.arc", arc_blob)
        status, _h, again = self._request("POST", "/restore-arc", body, ctype)
        self.assertEqual(status, "200 OK", again[:200])
        with zipfile.ZipFile(io.BytesIO(again)) as z:
            self.assertEqual(z.namelist(), final_names)

        # 字段名别名 archive 也应被接受
        body, ctype = self._multipart("archive", "good.arc", arc_blob)
        status, _h, _b = self._request("POST", "/restore-arc", body, ctype)
        self.assertEqual(status, "200 OK")

    def test_over_32_pages_keeps_editing_page(self):
        names = [f"页-{i:02d}.txt" for i in range(33)]
        src = os.path.join(self.tmp, "many.zip")
        make_zip(src, [{"name": n, "data": f"content-{i}".encode()} for i, n in enumerate(names)])
        with open(src, "rb") as fh:
            payload = fh.read()
        body, ctype = self._multipart("zipfile", "many.zip", payload)
        status, _h, page = self._request("POST", "/analyze", body, ctype)
        self.assertEqual(status, "200 OK")
        sid = re.search(rb'name="id" value="([0-9a-f]{32})"', page).group(1).decode()
        form = ("id=" + sid + "&encoding=gbk&action=finalize&baseline_limit=4"
                + "".join(f"&name_{i}=" + quote(n) for i, n in enumerate(names))).encode()
        status, _h, back = self._request("POST", "/convert", form,
                                          "application/x-www-form-urlencoded")
        self.assertEqual(status, "200 OK")
        text = back.decode("utf-8")
        self.assertIn("32", text)
        self.assertIn("超过留档包", text)
        # 校对页保留全部提交页名
        for n in names:
            self.assertIn(f'value="{n}"', text)
        # 没有产生 verified 会话结果
        self.assertFalse(os.path.isfile(
            os.path.join(self.tmp, "sessions", sid, "verified.json")))

    def test_restore_bad_magic_sample_route_and_page(self):
        # 首页可访问；样例路由在文件存在时可下载
        status, _h, home = self._request("GET", "/")
        self.assertEqual(status, "200 OK")
        self.assertIn("/restore-arc".encode(), home)
        magic_sample = os.path.join(SAMPLE_DIR, "sample_archive_bad_magic.arc")
        if os.path.isfile(magic_sample):
            with open(magic_sample, "rb") as fh:
                blob = fh.read()
            body, ctype = self._multipart("arcfile", "magic.arc", blob)
            status, _h, page = self._request("POST", "/restore-arc", body, ctype)
            self.assertEqual(status, "400 Bad Request")
            self.assertIn("魔数".encode(), page)

    def test_health(self):
        status, headers, body = self._request("GET", "/health")
        self.assertEqual(status, "200 OK")
        self.assertEqual(body, b"ok\n")


def json_loads(data: bytes):
    import json
    return json.loads(data.decode("utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
