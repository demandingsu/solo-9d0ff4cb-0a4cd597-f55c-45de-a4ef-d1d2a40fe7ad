#!/usr/bin/env python3
"""留档包功能真实 HTTP 端到端验证 + 服务进程峰值 RSS 测量（纯标准库）。

在临时数据目录启动与生产一致的 ``python -m app.server``（wsgiref 单线程流式），
依次验证：

1. 上传展开 96 MiB 的跨页共享块源 ZIP（samples/sample_shared_96MiB.zip，12 页）；
2. 校对页列出 12 页与基准上限选择器；提交 action=finalize(cap=4)；
3. 结果页显示所选基准页码（第 1～4 页）与直存总字节数（61,865,984）；
   JSON 方案接口一致；
4. GET 下载 cap=4 / cap=1 留档包，用 app.archive 独立校验结构与基准；
5. 下载保留的校对 UTF-8 ZIP，与源 ZIP 逐页逐字节一致；
6. 单独上传内置 96 MiB 合法留档包 -> 还原 ZIP，页序/页名/内容与源一致；
7. 逐一上传 8 个损坏样本（魔数/截断/块长/校验/基准含引用/引用非基准/越界/96MiB CRC），
   全部返回 400 且页面含对应中文原因；随后好包照常还原（进程不退出、后续包正常）；
8. 33 页会话提交被拦截，页面说明 32 页上限并保留校对页名；
9. 读取 /proc/<pid>/status 的 VmHWM，断言服务进程峰值 RSS ≤ 64 MiB。

用法：python3 tools/archive_e2e_check.py
"""

from __future__ import annotations

import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app import archive  # noqa: E402

SAMPLE_DIR = os.path.join(ROOT, "samples")
SHARED_ZIP = os.path.join(SAMPLE_DIR, "sample_shared_96MiB.zip")
GOOD_ARC = os.path.join(SAMPLE_DIR, "sample_archive_96MiB.arc")

PORT = int(os.environ.get("ARCHIVE_E2E_PORT", os.environ.get("TEST_PORT", "18081")))
BASE = f"http://127.0.0.1:{PORT}"
LIMIT_BYTES = 64 * 1024 * 1024
BOUNDARY = "----archive-e2e-boundary"

CORRUPT_CASES = [
    ("sample_archive_corrupt.arc", "校验不符"),
    ("sample_archive_bad_magic.arc", "魔数"),
    ("sample_archive_truncated.arc", "截断"),
    ("sample_archive_bad_length.arc", "块长"),
    ("sample_archive_bad_checksum.arc", "校验不符"),
    ("sample_archive_baseline_ref.arc", "基准页含引用"),
    ("sample_archive_ref_nonbaseline.arc", "引用非基准页"),
    ("sample_archive_ref_out_of_range.arc", "越界"),
]


def read_peak_rss(pid: int) -> int:
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return 0
    return 0


class MultipartStream(io.RawIOBase):
    """流式 multipart 请求体：文本字段 + 一个文件字段，文件分块读取不整包入内存。"""

    def __init__(self, file_path: str, file_field: str, filename: str,
                 text_fields: dict[str, str] | None = None):
        self._fh = open(file_path, "rb")
        self._file_size = os.path.getsize(file_path)
        head = b""
        for k, v in (text_fields or {}).items():
            head += (
                f"--{BOUNDARY}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n"
            ).encode("utf-8")
        head += (
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; '
            f'filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
        self._head = head
        self._tail = f"\r\n--{BOUNDARY}--\r\n".encode()
        self._head_left = head
        self._tail_left = self._tail
        self._file_done = False
        self._finished = False
        self._size = len(head) + self._file_size + len(self._tail)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer) -> int:  # type: ignore[override]
        if self._finished:
            return 0
        n = len(buffer)
        if self._head_left:
            take = min(n, len(self._head_left))
            buffer[:take] = self._head_left[:take]
            self._head_left = self._head_left[take:]
            return take
        if not self._file_done:
            chunk = self._fh.read(n)
            if chunk:
                buffer[: len(chunk)] = chunk
                return len(chunk)
            self._file_done = True  # 文件读到 EOF，进入尾部
        if self._tail_left:
            take = min(n, len(self._tail_left))
            buffer[:take] = self._tail_left[:take]
            self._tail_left = self._tail_left[take:]
            if not self._tail_left:
                self._finished = True
                self._fh.close()
            return take
        self._finished = True
        self._fh.close()
        return 0

    def __len__(self) -> int:
        return self._size


def _request(method: str, path: str, data=None, headers: dict | None = None,
             timeout: int = 600):
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers=headers or {})
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.status, resp.headers, resp
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc


def post_multipart(path: str, file_path: str, file_field: str = "arcfile",
                   text_fields: dict[str, str] | None = None):
    stream = MultipartStream(file_path, file_field, os.path.basename(file_path), text_fields)
    headers = {
        "Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
        "Content-Length": str(len(stream)),
    }
    status, hdrs, resp = _request("POST", path, data=stream, headers=headers)
    body = resp.read()
    if hasattr(resp, "close"):
        resp.close()
    return status, hdrs, body


def post_form(path: str, form: dict[str, str]):
    data = urllib.parse.urlencode(form).encode("utf-8")
    status, hdrs, resp = _request(
        "POST", path, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Content-Length": str(len(data))})
    body = resp.read()
    resp.close()
    return status, hdrs, body


def download_to(path: str, dest: str):
    status, hdrs, resp = _request("GET", path)
    if status != 200:
        body = resp.read()
        resp.close()
        raise AssertionError(f"GET {path} -> {status}: {body[:300]!r}")
    with open(dest, "wb") as out:
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            out.write(chunk)
    resp.close()
    return hdrs


def wait_ready(timeout: float = 25.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _h, resp = _request("GET", "/health", timeout=5)
            resp.read()
            resp.close()
            if status == 200:
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("服务未在规定时间内就绪")


def verify_zip_matches_source(zip_path: str, source_zip: str, label: str) -> None:
    with zipfile.ZipFile(source_zip) as src, zipfile.ZipFile(zip_path) as out:
        assert out.testzip() is None, f"{label}: 还原 ZIP CRC 失败"
        assert src.namelist() == out.namelist(), f"{label}: 页序/页名不一致"
        for name in src.namelist():
            assert out.read(name) == src.read(name), f"{label}: 第 {name} 内容不一致"
        count = len(src.namelist())
    print(f"[e2e] {label}：{count} 页页序/页名/内容逐字节一致")


def build_33page_zip(path: str) -> list[str]:
    names = [f"超页测试-{i:02d}.txt" for i in range(33)]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as z:
        for i, n in enumerate(names):
            z.writestr(n, f"page-{i}-" + "x" * 200)
    return names


def main() -> int:
    workdir = tempfile.mkdtemp(prefix="archive-e2e-data-")
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT
    env["APP_DATA_DIR"] = workdir
    env["APP_PORT"] = str(PORT)
    env["APP_SAMPLES_DIR"] = SAMPLE_DIR
    env["PYTHONUNBUFFERED"] = "1"

    proc = subprocess.Popen(
        [sys.executable, "-m", "app.server"], cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    failures: list[str] = []
    try:
        wait_ready()
        print(f"[e2e] 服务就绪 pid={proc.pid} port={PORT} data={workdir}")

        if not (os.path.isfile(SHARED_ZIP) and os.path.isfile(GOOD_ARC)):
            raise RuntimeError("缺少 96 MiB 样包，请先运行 python3 tools/make_archive_samples.py")

        # ---------- 1. 上传 96 MiB 共享源 ZIP ----------
        print("[e2e] 1) 上传 sample_shared_96MiB.zip（展开 96 MiB，跨页共享块）…")
        status, _h, page = post_multipart(
            "/analyze", SHARED_ZIP, file_field="zipfile",
            text_fields={"encoding": "gbk"})
        assert status == 200, f"analyze 状态 {status}: {page[:400]!r}"
        sid_m = re.search(rb'name="id" value="([0-9a-f]{32})"', page)
        assert sid_m, "校对页缺少会话 id"
        sid = sid_m.group(1).decode()
        names = [n.decode("utf-8") for _i, n in
                 re.findall(rb'name="name_(\d+)" value="([^"]+)"', page)]
        assert len(names) == 12, f"应有 12 页，实际 {len(names)}"
        assert b'name="baseline_limit"' in page, "校对页缺少基准上限选择器"
        print(f"[e2e]    会话 {sid[:12]}…，12 页名已列出")

        # ---------- 2/3. finalize cap=4，结果页 + JSON ----------
        print("[e2e] 2) 提交 action=finalize, baseline_limit=4 …")
        form = {"id": sid, "encoding": "gbk", "action": "finalize",
                "baseline_limit": "4"}
        for i, n in enumerate(names):
            form[f"name_{i}"] = n
        status, _h, result_page = post_form("/convert", form)
        assert status == 200, f"finalize 状态 {status}: {result_page[:400]!r}"
        text = result_page.decode("utf-8")
        for phrase in ("所选基准页码", "直存块总字节数", "下载二进制留档包",
                       "校对完成"):
            assert phrase in text, f"结果页缺少要素：{phrase}"
        bases = re.findall(r"基准第\s*(\d+)\s*页", text)
        assert bases == ["1", "2", "3", "4"], f"cap=4 最优基准应为 1..4，实际 {bases}"
        assert "61,865,984" in text, "结果页直存总字节数应为 61,865,984"
        print(f"[e2e]    结果页：基准页码 {bases}，直存 61,865,984 字节（59.00 MiB）")

        status, _h, api_body = _request_get_json(f"/api/result/{sid}?limit=4")
        plan_json = json.loads(api_body)
        assert plan_json["baseline_pages"] == [1, 2, 3, 4], plan_json
        assert plan_json["direct_bytes"] == 61_865_984, plan_json
        assert plan_json["saved_bytes"] == 38_797_312, plan_json
        print("[e2e]    /api/result 方案 JSON 与页面一致")

        # ---------- 4. 下载服务生成的 arc 并独立校验 ----------
        arc4_path = os.path.join(workdir, "service-L4.arc")
        hdrs = download_to(f"/download/arc/{sid}?limit=4", arc4_path)
        assert "x-ld-archive" in hdrs.get_content_type(), hdrs.get_content_type()
        m4 = archive.validate_archive(arc4_path)
        assert m4.baseline == (0, 1, 2, 3), m4.baseline
        assert m4.expanded_bytes == 12 * 8 * 1024 * 1024
        assert m4.direct_bytes == 61_865_984
        print(f"[e2e] 3) 服务留档包 cap=4 校验通过：{os.path.getsize(arc4_path):,} 字节，"
              f"基准 {[b + 1 for b in m4.baseline]}")

        arc1_path = os.path.join(workdir, "service-L1.arc")
        download_to(f"/download/arc/{sid}?limit=1", arc1_path)
        m1 = archive.validate_archive(arc1_path)
        assert len(m1.baseline) == 1, m1.baseline
        print(f"[e2e]    cap=1 留档包校验通过，唯一基准第 {m1.baseline[0] + 1} 页")

        # 非法上限应返回说明页（400），进程不受影响
        status, _h, resp = _request("GET", f"/download/arc/{sid}?limit=9")
        body9 = resp.read()
        resp.close()
        assert status == 400, f"limit=9 应返回 400，实际 {status}"
        assert "基准页上限".encode("utf-8") in body9
        assert "1～4".encode("utf-8") in body9
        print("[e2e]    非法基准上限 9 被 400 拒绝并说明范围（1～4）")

        # ---------- 5. 保留的校对 ZIP 与源逐字节一致 ----------
        final_zip = os.path.join(workdir, "final.zip")
        download_to(f"/download/zip/{sid}", final_zip)
        verify_zip_matches_source(final_zip, SHARED_ZIP, "会话保留的校对 UTF-8 ZIP")

        # ---------- 6. 上传内置 96MiB 合法 arc 还原（响应流式落盘） ----------
        restored_sample = stream_restore_to_file(
            GOOD_ARC, os.path.join(workdir, "restored-sample.zip"))
        verify_zip_matches_source(restored_sample, SHARED_ZIP, "内置 96MiB 样包还原 ZIP")

        # 服务生成的 arc 也走一次还原接口
        restored_service = stream_restore_to_file(
            arc4_path, os.path.join(workdir, "restored-service.zip"))
        verify_zip_matches_source(restored_service, SHARED_ZIP, "服务生成 arc 的还原 ZIP")

        # ---------- 7. 全部损坏样本：400 + 中文原因，且好包随后可用 ----------
        print("[e2e] 4) 逐一上传 8 个损坏留档包 …")
        for fname, keyword in CORRUPT_CASES:
            fpath = os.path.join(SAMPLE_DIR, fname)
            if not os.path.isfile(fpath):
                failures.append(f"缺少损坏样本 {fname}")
                continue
            status, _h, body = post_multipart("/restore-arc", fpath, "arcfile")
            assert status == 400, f"{fname} 应 400，实际 {status}: {body[:200]!r}"
            assert keyword.encode("utf-8") in body, (
                f"{fname} 页面未说明 {keyword}：{body[:300]!r}")
            assert "不出包".encode("utf-8") in body, f"{fname} 页面应声明不出包"
            print(f"[e2e]    {fname:42s} -> 400，原因含「{keyword}」 ✔")

        # 损坏批次后好包照常
        restored_after = os.path.join(workdir, "restored-after-corrupt.zip")
        stream_restore_to_file(GOOD_ARC, restored_after)
        verify_zip_matches_source(restored_after, SHARED_ZIP, "损坏批次后的好包还原")
        status, _h, hb = _request("GET", "/health")
        hb.read(); hb.close()
        assert status == 200
        print("[e2e]    全部损坏请求后服务健康，后续好包正常处理")

        # ---------- 8. 33 页拦截并保留校对页 ----------
        print("[e2e] 5) 33 页会话应被 32 页上限拦截 …")
        many_zip = os.path.join(workdir, "many33.zip")
        many_names = build_33page_zip(many_zip)
        status, _h, page33 = post_multipart(
            "/analyze", many_zip, "zipfile", {"encoding": "gbk"})
        assert status == 200, page33[:300]
        sid33 = re.search(rb'name="id" value="([0-9a-f]{32})"', page33).group(1).decode()
        form33 = {"id": sid33, "encoding": "gbk", "action": "finalize",
                  "baseline_limit": "4"}
        for i, n in enumerate(many_names):
            form33[f"name_{i}"] = n
        status, _h, back = post_form("/convert", form33)
        assert status == 200
        btext = back.decode("utf-8")
        assert "32" in btext and "超过留档包" in btext, "应说明 32 页上限原因"
        for n in many_names:
            assert f'value="{n}"' in btext, f"校对页未保留页名 {n}"
        assert not os.path.isfile(os.path.join(workdir, "sessions", sid33, "verified.json"))
        print("[e2e]    33 页提交被拦截，原因明确且 33 个校对页名全部保留")

    except AssertionError as exc:
        import traceback
        traceback.print_exc()
        failures.append(str(exc) or "(assertion)")
    except Exception as exc:  # noqa: BLE001
        import traceback
        traceback.print_exc()
        failures.append(f"未预期异常：{exc}")
    finally:
        time.sleep(0.3)
        peak = read_peak_rss(proc.pid)
        proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if proc.stdout:
            log = proc.stdout.read()
            if log.strip():
                print("[server log]\n" + log)

    print(f"[e2e] 服务进程峰值 RSS（VmHWM）= {peak:,} 字节 "
          f"({peak / 1024 / 1024:.2f} MiB)，上限 64 MiB")
    if peak > LIMIT_BYTES:
        failures.append(f"峰值 RSS {peak} 超过 64 MiB 限制")
    if failures:
        print("[e2e] 失败：")
        for f in failures:
            print("  -", f)
        return 1
    print("[e2e] 归档留档包全流程全部通过 ✔")
    return 0


def _request_get_json(path: str):
    status, _h, resp = _request("GET", path)
    body = resp.read()
    resp.close()
    assert status == 200, f"{path} -> {status}: {body[:200]!r}"
    return status, _h, body


def stream_restore_to_file(arc_path: str, dest_zip: str) -> str:
    """以流式 multipart 上传 arc 到 /restore-arc，并把 ZIP 响应落盘。"""
    stream = MultipartStream(arc_path, "arcfile", os.path.basename(arc_path))
    req = urllib.request.Request(
        BASE + "/restore-arc", data=stream, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={BOUNDARY}",
                 "Content-Length": str(len(stream))})
    try:
        resp = urllib.request.urlopen(req, timeout=600)
    except urllib.error.HTTPError as exc:
        body = exc.read()
        raise AssertionError(f"restore {arc_path} -> {exc.code}: {body[:300]!r}")
    assert resp.status == 200
    with open(dest_zip, "wb") as out:
        while True:
            chunk = resp.read(64 * 1024)
            if not chunk:
                break
            out.write(chunk)
    resp.close()
    return dest_zip


if __name__ == "__main__":
    sys.exit(main())
