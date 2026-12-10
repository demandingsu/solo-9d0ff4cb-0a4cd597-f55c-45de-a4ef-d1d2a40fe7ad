"""档案 ZIP 页名编码修复 + 跨页共享块留档包 Web 应用（纯标准库 WSGI）。

路由：
  GET  /                     上传 ZIP 校对页名 / 单独上传留档包还原 ZIP
  POST /analyze              接收 ZIP，结构校验 + CRC 流式校验，进入改名页
  GET  /session/<id>         回看校对页（优先显示已确认的校对页名）
  POST /convert              校对提交：
                               action=convert  -> 校验后直接下载 UTF-8 新 ZIP（原下载）
                               action=finalize -> ≤32 页且名称合法唯一时生成校对会话，
                                                  返回最优基准页 / 直存字节结果页
  GET  /session/<id>/result  留档方案结果页（?limit=1..4 重算基准选择）
  GET  /download/zip/<id>   下载会话保留的校对 UTF-8 ZIP（原下载）
  GET  /download/arc/<id>   按 ?limit=1..4 生成并下载二进制留档包
  POST /make-arc             同上（urlencoded 表单 id + baseline_limit，直接回包）
  POST /restore-arc          单独上传留档包，严格校验后还原并下载 UTF-8 ZIP
  GET  /api/result/<id>     留档方案 JSON（便于脚本化核对）
  GET  /samples/arc-good     下载内置 96 MiB 跨页共享块样包
  GET  /samples/arc-corrupt 下载内置损坏留档包样本
  GET  /health               健康检查
"""

from __future__ import annotations

import html
import json
import os
import secrets
import shutil
import time
from urllib.parse import parse_qs, quote

from . import archive, zipx
from .archive import ArchiveError
from .multipart import MultipartError, parse_multipart
from .zipx import Entry, EntryErrorGroup, ZipError

MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_FORM_BYTES = 256 * 1024
SESSION_TTL_SECONDS = 3600
UPLOAD_NAME = "upload.zip"
META_NAME = "meta.json"
VERIFIED_NAME = "verified.json"
FINAL_ZIP_NAME = "final.zip"
ARC_UPLOAD_NAME = "archive.arc"

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES_DIR = os.environ.get("APP_SAMPLES_DIR") or os.path.join(_ROOT, "samples")
SAMPLE_ARC_GOOD = "sample_archive_96MiB.arc"
SAMPLE_ARC_CORRUPT = "sample_archive_corrupt.arc"

# 新路由接受的字段名别名，方便不同脚本/页面以自然命名提交
_LIMIT_FIELDS = ("baseline_limit", "limit", "base_limit", "baseline_pages")
_ARC_FILE_FIELDS = ("arcfile", "archive", "arc", "package", "file")
_FINALIZE_ACTIONS = {"finalize", "archive", "make_arc", "arc", "make-arc"}


class AppConfig:
    def __init__(self, data_dir: str):
        self.data_dir = data_dir
        self.session_dir = os.path.join(data_dir, "sessions")
        os.makedirs(self.session_dir, exist_ok=True)
        self.purge_old_sessions()

    def purge_old_sessions(self) -> None:
        now = time.time()
        try:
            for name in os.listdir(self.session_dir):
                path = os.path.join(self.session_dir, name)
                if not os.path.isdir(path):
                    continue
                try:
                    if now - os.path.getmtime(path) > SESSION_TTL_SECONDS:
                        shutil.rmtree(path, ignore_errors=True)
                except OSError:
                    pass
        except OSError:
            pass


# ---------------------------------------------------------------- 序列化辅助

def entry_to_dict(e: Entry) -> dict:
    return {
        "index": e.index,
        "raw_name": e.raw_name.hex(),
        "utf8_flagged": e.utf8_flagged,
        "method": e.method,
        "crc32": e.crc32,
        "compressed_size": e.compressed_size,
        "uncompressed_size": e.uncompressed_size,
        "local_header_offset": e.local_header_offset,
        "data_offset": e.data_offset,
    }


def entry_from_dict(d: dict) -> Entry:
    return Entry(
        index=d["index"],
        raw_name=bytes.fromhex(d["raw_name"]),
        utf8_flagged=d["utf8_flagged"],
        method=d["method"],
        crc32=d["crc32"],
        compressed_size=d["compressed_size"],
        uncompressed_size=d["uncompressed_size"],
        local_header_offset=d["local_header_offset"],
        data_offset=d["data_offset"],
    )


def save_meta(session_path: str, meta: dict) -> None:
    tmp = os.path.join(session_path, META_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(session_path, META_NAME))


def load_meta(cfg: AppConfig, session_id: str) -> dict | None:
    if not session_id or not all(c in "0123456789abcdef" for c in session_id):
        return None
    path = os.path.join(cfg.session_dir, session_id, META_NAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def save_verified(session_path: str, verified: dict) -> None:
    tmp = os.path.join(session_path, VERIFIED_NAME + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(verified, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(session_path, VERIFIED_NAME))


def load_verified(cfg: AppConfig, session_id: str) -> dict | None:
    if not session_id or not all(c in "0123456789abcdef" for c in session_id):
        return None
    path = os.path.join(cfg.session_dir, session_id, VERIFIED_NAME)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return None


def read_urlencoded_form(environ, max_bytes: int = MAX_FORM_BYTES) -> dict[str, str]:
    """读取小型 urlencoded 表单为 {字段: 首值}。"""
    try:
        length = int(environ.get("CONTENT_LENGTH", "0") or 0)
    except ValueError:
        raise _FormError("Content-Length 非法")
    if length <= 0:
        raise _FormError("表单内容为空")
    if length > max_bytes:
        raise _FormError(f"表单内容超出 {max_bytes} 字节限制")
    raw = environ["wsgi.input"].read(length)
    if len(raw) != length:
        raise _FormError("表单数据被截断")
    try:
        decoded = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _FormError("表单必须使用 UTF-8 编码") from exc
    return {k: v[0] for k, v in parse_qs(decoded, keep_blank_values=True).items()}


class _FormError(Exception):
    """表单读取/解析错误，消息可直接展示。"""


def parse_limit(form_or_query: dict[str, str], default: int = 4) -> int:
    for field in _LIMIT_FIELDS:
        if field in form_or_query and str(form_or_query[field]).strip() != "":
            try:
                value = int(str(form_or_query[field]).strip())
            except ValueError:
                raise ArchiveError(
                    f"基准页上限必须是 1～{archive.MAX_BASELINE_LIMIT} 的整数"
                )
            if not (archive.MIN_BASELINE_LIMIT <= value <= archive.MAX_BASELINE_LIMIT):
                raise ArchiveError(
                    f"基准页上限只能设为 "
                    f"{archive.MIN_BASELINE_LIMIT}～{archive.MAX_BASELINE_LIMIT} 张"
                )
            return value
    return default


def human_bytes(n: int) -> str:
    if n >= 1024 * 1024:
        return f"{n:,} 字节（{n / 1024 / 1024:.2f} MiB）"
    if n >= 1024:
        return f"{n:,} 字节（{n / 1024:.2f} KiB）"
    return f"{n:,} 字节"


# ---------------------------------------------------------------- HTML 模板

_BASE_CSS = """
body{font-family:"Noto Sans CJK SC","Microsoft YaHei",sans-serif;margin:0;background:#f4f6f8;color:#1f2933}
.wrap{max-width:980px;margin:32px auto;background:#fff;border:1px solid #e4e7eb;border-radius:10px;padding:28px 34px}
h1{font-size:22px;margin:0 0 6px} h2{font-size:18px;margin:24px 0 10px}
.muted{color:#7b8794;font-size:13px}
table{border-collapse:collapse;width:100%;margin-top:10px;font-size:14px}
th,td{border:1px solid #d9e2ec;padding:8px 10px;text-align:left;vertical-align:top}
th{background:#f0f4f8}
tr.dup td{background:#fff3f3}
.tag{display:inline-block;padding:1px 8px;border-radius:10px;font-size:12px;background:#e1ecf7;color:#244b6e}
.tag.stored{background:#e6f4ea;color:#1e6b37}
.tag.utf8{background:#f3e8fd;color:#5b2a86}
.err{background:#fdecea;border:1px solid #f5c2c0;color:#a02622;border-radius:8px;padding:12px 16px;margin:14px 0;white-space:pre-wrap}
.ok{background:#e8f5ee;border:1px solid #b7e0c6;color:#1e6b37;border-radius:8px;padding:12px 16px;margin:14px 0}
input[type=text]{width:100%;box-sizing:border-box;padding:6px 8px;border:1px solid #bcccdc;border-radius:6px;font-size:14px}
select,button{padding:7px 14px;border-radius:6px;border:1px solid #bcccdc;background:#fff;font-size:14px}
button.primary{background:#1f6feb;border-color:#1f6feb;color:#fff}
button.primary:hover{background:#1858c4}
form.inline{display:inline}
.pill{font-size:12px;color:#a02622;font-weight:600}
code{background:#f0f4f8;padding:1px 5px;border-radius:4px}
.card{border:1px solid #d9e2ec;border-radius:10px;padding:18px 22px;margin:18px 0;background:#fbfdff}
.statgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin:14px 0}
.stat{border:1px solid #d9e2ec;border-radius:8px;padding:12px 14px;background:#f8fafc}
.stat .k{font-size:12px;color:#7b8794;margin-bottom:4px}
.stat .v{font-size:17px;font-weight:700;color:#102a43;word-break:break-all}
.tag.base{background:#fff4e0;color:#9a5b00;border:1px solid #f0d29a;font-weight:600}
.btn-download{display:inline-block;padding:9px 18px;border-radius:6px;border:1px solid #1e6b37;background:#1e6b37;color:#fff!important;text-decoration:none;font-size:14px}
.btn-download:hover{background:#17542b}
.btn-arc{display:inline-block;padding:9px 18px;border-radius:6px;border:1px solid #7a3ff0;background:#7a3ff0;color:#fff!important;text-decoration:none;font-size:14px}
.btn-arc:hover{background:#632fd0}
.btn-ghost{display:inline-block;padding:9px 18px;border-radius:6px;border:1px solid #bcccdc;background:#fff;color:#1f2933!important;text-decoration:none;font-size:14px}
.btn-ghost:hover{background:#f0f4f8}
.small{font-size:12.5px}
"""


def _page(title: str, body: str, status: str = "200 OK") -> tuple[str, list[tuple[str, str]], bytes]:
    doc = (
        "<!doctype html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
        f"<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{html.escape(title)}</title><style>{_BASE_CSS}</style></head>"
        f"<body><div class=\"wrap\">{body}</div></body></html>"
    )
    return status, [("Content-Type", "text/html; charset=utf-8")], doc.encode("utf-8")


def _error_page(message: str, details: list[str] | None = None, status: str = "400 Bad Request"):
    body = ["<h1>无法处理该归档</h1>", f'<div class="err">{html.escape(message)}</div>']
    if details:
        body.append("<h2>条目级详情</h2><ul>")
        for d in details:
            body.append(f"<li>{html.escape(d)}</li>")
        body.append("</ul>")
    body.append('<p><a href="/">← 返回上传新的 ZIP</a></p>')
    body.append('<p class="muted">按要求，本次不会产出任何成品 ZIP。</p>')
    return _page("处理失败", "".join(body), status)


def _index_page():
    good_sample = os.path.join(SAMPLES_DIR, SAMPLE_ARC_GOOD)
    corrupt_sample = os.path.join(SAMPLES_DIR, SAMPLE_ARC_CORRUPT)
    sample_links = []
    if os.path.isfile(good_sample):
        sample_links.append(
            f'<a href="/samples/arc-good">下载 96 MiB 跨页共享块样留档包</a>'
            f'（{os.path.getsize(good_sample):,} 字节）'
        )
    if os.path.isfile(corrupt_sample):
        sample_links.append(
            f'<a href="/samples/arc-corrupt">下载损坏留档包样本</a>'
            f'（{os.path.getsize(corrupt_sample):,} 字节）'
        )
    sample_html = ""
    if sample_links:
        sample_html = (
            '<p class="muted">本地样包（也可用 <code>python3 tools/make_archive_samples.py</code> 重新生成）：<br>'
            + "；".join(sample_links) + "</p>"
        )
    body = f"""
<h1>旧光盘扫描册：页名校对 + 跨页共享块留档</h1>
<p class="muted">同册扫描件常共用底表或版头。上传旧光盘 ZIP 后，先为未标 UTF-8 的页名选择
<strong>GBK</strong> 或 <strong>CP437</strong>（标了 UTF-8 的条目始终按标记读取），
逐页校对、解决重名；页名合法唯一且不超过 32 页的会话，既可下载统一 UTF-8 页名的新 ZIP（原下载，
每页解压内容逐字节一致），也可设置 1～4 张基准页上限，生成按 64 KiB 切块、跨页相同块引用去重的
<strong>二进制留档包</strong>。</p>

<div class="card">
  <h2 style="margin-top:0">① 上传旧 ZIP，校对页名</h2>
  <form method="post" action="/analyze" enctype="multipart/form-data">
    <p><input type="file" name="zipfile" accept=".zip,application/zip" required></p>
    <p>未标 UTF-8 页名的候选编码：
      <select name="encoding">
        <option value="gbk" selected>GBK（简体中文 Windows / 常见光盘乱码）</option>
        <option value="cp437">CP437（DOS / 西文光盘）</option>
      </select>
    </p>
    <p class="muted small">带 UTF-8 标记（语言标志位 0x0800）的条目始终按其标记读取，不受此选择影响。
      仅接收未加密、无子目录、Stored/Deflate 的扁平 ZIP。</p>
    <p><button class="primary" type="submit">上传并校验页名</button></p>
  </form>
</div>

<div class="card">
  <h2 style="margin-top:0">② 单独上传留档包，还原 UTF-8 ZIP</h2>
  <p class="muted small">上传本服务生成的 <code>.arc</code> 二进制留档包（魔数 <code>LDARCPK1</code>），
  服务会完整校验魔数、截断、块长/页长、基准页引用规则、引用目标与越界、块/页/整包校验和；
  校验通过后还原下载 UTF-8 ZIP，页序、页名与每页解压内容逐字节一致。
  任何损坏都会页面报明原因且不出包，服务进程不退出，后续包照常处理。</p>
  <form method="post" action="/restore-arc" enctype="multipart/form-data">
    <p><input type="file" name="arcfile" accept=".arc,application/octet-stream" required></p>
    <p><button class="primary" type="submit">校验留档包并还原 ZIP</button></p>
  </form>
  {sample_html}
</div>

<h2>留档包规则</h2>
<ul class="muted small">
  <li>会话页数 ≤ {archive.MAX_PAGES} 且页名非空、无路径分隔符/空字节、UTF-8 长度合法且全部唯一，才能生成留档包；否则页面说明原因并保留已校对页名。</li>
  <li>每页解压字节从头按 {archive.CHUNK_SIZE // 1024} KiB 切块，末块按余量；基准页上限可取 {archive.MIN_BASELINE_LIMIT}～{archive.MAX_BASELINE_LIMIT} 张，系统在不超过上限的前提下枚举最优基准页，使直存块总字节数最少。</li>
  <li>基准页各块直存；其余页中与任一基准页某块逐字节相同的块改存基准块引用，剩余块直存。结果页显示所选基准页码与直存总字节数，并提供留档包下载。</li>
  <li>上传上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB，全流程 64 KiB 分块、文件落临时盘、内存不持整包；会话保留 {SESSION_TTL_SECONDS // 60} 分钟后自动清理。</li>
  <li>服务可通过 <code>docker compose up --build</code> 启动，处理 96 MiB 展开样包时进程峰值 RSS 实测 ≤ 64 MiB。</li>
</ul>
"""
    return _page("旧光盘扫描册：页名校对与留档", body)


def _edit_page(meta: dict, encoding: str, names: list[str], errors: list[str] | None = None,
               notice: str | None = None, general_errors: list[str] | None = None,
               cap: int = 4, has_result: bool = False):
    entries = meta["entries"]
    counts: dict[str, int] = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1
    dup_names = {n for n, c in counts.items() if c > 1}

    rows = []
    for e_dict, current_name in zip(entries, names):
        idx = e_dict["index"]
        is_dup = current_name in dup_names
        cls = ' class="dup"' if is_dup else ""
        tags = []
        if e_dict["utf8_flagged"]:
            tags.append('<span class="tag utf8">UTF-8 标记</span>')
        method = e_dict["method"]
        tags.append(
            '<span class="tag stored">Stored</span>' if method == zipx.METHOD_STORED
            else '<span class="tag">Deflate</span>'
        )
        if is_dup:
            tags.append('<span class="pill">同名页 ×%d</span>' % counts[current_name])
        err_html = ""
        if errors and idx < len(errors) and errors[idx]:
            err_html = f'<div class="err" style="margin:6px 0 0">{html.escape(errors[idx])}</div>'
        rows.append(
            f"<tr{cls}><td>{idx + 1}</td><td>{''.join(tags)}</td>"
            f"<td>{e_dict['uncompressed_size']:,} 字节 / CRC 0x{e_dict['crc32']:08X}</td>"
            f"<td><input type=\"text\" name=\"name_{idx}\" value=\"{html.escape(current_name)}\">"
            f"{err_html}</td></tr>"
        )

    dup_banner = ""
    if dup_names:
        listing = "、".join(sorted(dup_names))
        dup_banner = (
            '<div class="err">以下页名仍存在重复，必须逐页改名后才能完成校对：'
            f"{html.escape(listing)}</div>"
        )
    general_banner = ""
    if general_errors:
        general_banner = '<div class="err">%s</div>' % html.escape(
            "\n".join(dict.fromkeys(x for x in general_errors if x))
        )
    notice_html = f'<div class="ok">{html.escape(notice)}</div>' if notice else ""
    err_banner = ""
    if errors:
        general = [x for x in errors if x]
        if general and not dup_banner:
            err_banner = '<div class="err">%s</div>' % html.escape("\n".join(dict.fromkeys(general)))

    over_limit_banner = ""
    if len(entries) > archive.MAX_PAGES:
        over_limit_banner = (
            f'<div class="err">当前共 <strong>{len(entries)}</strong> 页，'
            f'超过留档包与校对完成流程的 {archive.MAX_PAGES} 页上限。'
            "可继续使用“生成并下载校对 UTF-8 ZIP（原下载）”；"
            f"若要生成留档包，请把归档拆分为每包不超过 {archive.MAX_PAGES} 页后重新上传。"
            "你填写的页名已保留在本页。</div>"
        )

    cap_options = "".join(
        f'<option value="{l}"{" selected" if l == cap else ""}>{l} 张基准页上限</option>'
        for l in range(archive.MIN_BASELINE_LIMIT, archive.MAX_BASELINE_LIMIT + 1)
    )
    result_link = (
        f'<p><a class="btn-ghost" href="/session/{html.escape(meta["id"])}/result">查看本会话已生成的留档方案 →</a></p>'
        if has_result else ""
    )

    body = f"""
<h1>校对页名（会话 {html.escape(meta['id'][:12])}…）</h1>
{notice_html}{general_banner}{err_banner}{dup_banner}{over_limit_banner}
<form method="post" action="/convert">
  <input type="hidden" name="id" value="{html.escape(meta['id'])}">
  <h2>候选编码（切换后按新编码重新解码未标记条目）</h2>
  <p><select name="encoding" onchange="this.form.submit()">
    <option value="gbk"{' selected' if encoding == 'gbk' else ''}>GBK</option>
    <option value="cp437"{' selected' if encoding == 'cp437' else ''}>CP437</option>
  </select>
  <button type="submit" name="action" value="reencode">按所选编码重新解码</button></p>
  <h2>页名列表（共 {len(entries)} 页；留档包要求 ≤ {archive.MAX_PAGES} 页且页名合法唯一）</h2>
  <table>
    <tr><th>#</th><th>属性</th><th>原始尺寸 / CRC</th><th>校对后页名（UTF-8）</th></tr>
    {''.join(rows)}
  </table>
  <h2>留档包基准页上限</h2>
  <p><select name="baseline_limit">{cap_options}</select>
    <span class="muted small">每页按 {archive.CHUNK_SIZE // 1024} KiB 从头切块、末块按余量；
    系统在不超过上限的前提下枚举选择基准页，使直存块总字节数最少。</span></p>
  <p style="margin-top:18px">
    <button class="primary" type="submit" name="action" value="convert">生成并下载校对 UTF-8 ZIP（原下载）</button>
    <button class="btn-arc" type="submit" name="action" value="finalize">校验通过 → 显示最优基准与直存字节并生成留档包</button>
    <a class="muted" href="/">放弃并上传新包</a>
  </p>
</form>
{result_link}
"""
    return _page("校对页名", body)


def _result_page(meta: dict, verified: dict, plan: Plan, cap: int) -> tuple[str, list, bytes]:
    """校对通过后的留档方案结果页：基准页码、直存字节数、两个下载入口。"""
    sid = meta["id"]
    name_by_index = verified.get("names", [])
    base_tags = []
    for p1 in plan.baseline_pages_1based:
        page_name = name_by_index[p1 - 1] if p1 - 1 < len(name_by_index) else ""
        base_tags.append(
            f'<span class="tag base">基准第 {p1} 页'
            f"{('（' + html.escape(page_name) + '）') if page_name else ''}</span>"
        )
    cap_options = "".join(
        f'<option value="{l}"{" selected" if l == cap else ""}>{l}</option>'
        for l in range(archive.MIN_BASELINE_LIMIT, archive.MAX_BASELINE_LIMIT + 1)
    )
    body = f"""
<h1>校对完成，留档方案已生成（会话 {html.escape(sid[:12])}…）</h1>
<div class="ok">页名共 {len(name_by_index)} 页，均合法且唯一（≤ {archive.MAX_PAGES} 页）；
校对后的 UTF-8 ZIP 已作为“原下载”保留，可随时重复下载。</div>

<div class="statgrid">
  <div class="stat"><div class="k">会话页数</div><div class="v">{len(name_by_index)} 页</div></div>
  <div class="stat"><div class="k">基准页上限（本次）</div><div class="v">{cap} 张</div></div>
  <div class="stat"><div class="k">所选基准页码（1 基）</div><div class="v" style="font-size:14px">{' '.join(base_tags)}</div></div>
  <div class="stat"><div class="k">直存块总字节数（优化目标，最少）</div><div class="v">{human_bytes(plan.direct_bytes)}</div></div>
  <div class="stat"><div class="k">全部页展开总字节</div><div class="v">{human_bytes(plan.total_bytes)}</div></div>
  <div class="stat"><div class="k">跨页相同块引用节省</div><div class="v">{human_bytes(plan.saved_bytes)}
    <span class="small muted">（{plan.saved_bytes / max(1, plan.total_bytes) * 100:.1f}%）</span></div></div>
</div>

<div class="card">
  <h2 style="margin-top:0">调整基准页上限重新计算</h2>
  <form method="get" action="/session/{html.escape(sid)}/result">
    <label>上限 <select name="limit">{cap_options}</select> 张基准页</label>
    <button type="submit">重新枚举最优基准</button>
    <span class="muted small">枚举 1～上限的全部基准页组合（最多 4 张），取直存字节最少者；平局取基准页更少、页码更小者。</span>
  </form>
</div>

<p style="margin:18px 0">
  <a class="btn-arc" href="/download/arc/{html.escape(sid)}?limit={cap}">⬇ 下载二进制留档包（.arc，上限 {cap}）</a>
  <a class="btn-download" href="/download/zip/{html.escape(sid)}">⬇ 下载校对 UTF-8 ZIP（原下载）</a>
  <a class="btn-ghost" href="/session/{html.escape(sid)}">返回修改页名</a>
</p>
<p class="muted small">留档包可在首页“单独上传留档包”处重新上传，校验通过后还原为 UTF-8 ZIP；
页序、页名与每页解压内容逐字节一致。也可用 <code>python3 -m app.archive info &lt;包&gt;.arc</code> 查看清单。</p>
"""
    return _page("留档方案与下载", body)


# ---------------------------------------------------------------- 业务流程

def _decode_all(entries: list[Entry], encoding: str) -> list[str]:
    return [zipx.decode_name(e, encoding) for e in entries]


def _create_session(cfg: AppConfig) -> str:
    sid = secrets.token_hex(16)
    path = os.path.join(cfg.session_dir, sid)
    os.makedirs(path, mode=0o700)
    return sid


def handle_analyze(cfg: AppConfig, environ) -> tuple[str, list, bytes]:
    length = int(environ.get("CONTENT_LENGTH", "0") or 0)
    if length > MAX_UPLOAD_BYTES:
        return _error_page(f"上传文件过大：上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")

    sid = _create_session(cfg)
    session_path = os.path.join(cfg.session_dir, sid)
    try:
        try:
            fields, files = parse_multipart(environ, session_path)
        except MultipartError as exc:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page(f"上传内容无法解析：{exc}")

        if "zipfile" not in files:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page("请求中缺少 ZIP 文件字段（name=zipfile）")
        tmp_upload, original_filename = files["zipfile"]
        encoding = fields.get("encoding", "gbk").lower()
        if encoding not in zipx.SUPPORTED_ENCODINGS:
            encoding = "gbk"

        upload_path = os.path.join(session_path, UPLOAD_NAME)
        os.replace(tmp_upload, upload_path)

        try:
            entries = zipx.parse_zip(upload_path)
            names = _decode_all(entries, encoding)
        except UnicodeDecodeError as exc:
            os.unlink(upload_path)
            alt = "cp437" if encoding == "gbk" else "gbk"
            return _error_page(
                f"按 {encoding.upper()} 解码页名失败：{exc}。"
                f"请返回改用 {alt.upper()} 重新上传。"
            )
        except ZipError as exc:
            os.unlink(upload_path)
            return _error_page(str(exc))

        # CRC / Deflate 全量流式校验：任何一页失败，当次无成品
        try:
            zipx.verify_entries(upload_path, entries, encoding)
        except EntryErrorGroup as group:
            os.unlink(upload_path)
            details = [
                f"第 {x.entry_index + 1} 页「{x.name}」：{x}" for x in group.failures
            ]
            return _error_page("一个或多个页条目数据校验未通过（CRC 不符或数据流损坏）。", details)
        except ZipError as exc:
            os.unlink(upload_path)
            return _error_page(str(exc))

        meta = {
            "id": sid,
            "created": time.time(),
            "encoding": encoding,
            "original_filename": original_filename,
            "entries": [entry_to_dict(e) for e in entries],
        }
        save_meta(session_path, meta)
        return _edit_page(meta, encoding, names)
    except Exception as exc:  # 兜底：保证不泄露堆栈，且清理半成品
        shutil.rmtree(session_path, ignore_errors=True)
        return _error_page(f"服务器内部错误：{exc}", status="500 Internal Server Error")


def _collect_names(entries: list[Entry], form: dict[str, str]) -> tuple[list[str], list[str]]:
    """收集逐页改名并做单条合法性 + 全局唯一性校验。"""
    names: list[str] = []
    row_errors: list[str] = []
    for e in entries:
        value = form.get(f"name_{e.index}", "")
        names.append(value)
        row_errors.append(zipx.validate_new_name(value, e.index) or "")

    seen: dict[str, int] = {}
    for i, name in enumerate(names):
        if row_errors[i]:
            continue
        if name in seen:
            row_errors[i] = f"页名「{name}」与第 {seen[name] + 1} 页重复"
        else:
            seen[name] = i
    return names, row_errors


def _session_paths(cfg: AppConfig, sid: str) -> tuple[str, str]:
    session_path = os.path.join(cfg.session_dir, sid)
    return session_path, os.path.join(session_path, UPLOAD_NAME)


def _compute_plan(cfg: AppConfig, meta: dict, names: list[str], cap: int) -> Plan:
    sid = meta["id"]
    _session_path, upload_path = _session_paths(cfg, sid)
    if not os.path.isfile(upload_path):
        raise ZipError("原上传文件已被清理，请重新上传。")
    entries = [entry_from_dict(d) for d in meta["entries"]]
    if len(names) != len(entries):
        raise ArchiveError("校对页名数量与页数不一致，请重新校对。")
    sources = archive.sources_from_zip(upload_path, entries, names)
    indexes = archive.index_sources(sources)
    return archive.choose_plan(indexes, cap)


def handle_convert(cfg: AppConfig, environ) -> tuple[str, list, bytes] | _FileStream:
    try:
        form = read_urlencoded_form(environ)
    except _FormError as exc:
        return _error_page(str(exc))

    sid = form.get("id", "")
    meta = load_meta(cfg, sid)
    if meta is None:
        return _error_page("会话不存在或已过期（会话保留 1 小时），请重新上传。",
                           status="404 Not Found")
    session_path, upload_path = _session_paths(cfg, sid)
    if not os.path.isfile(upload_path):
        return _error_page("原上传文件已被清理，请重新上传。", status="404 Not Found")

    encoding = form.get("encoding", "gbk").lower()
    if encoding not in zipx.SUPPORTED_ENCODINGS:
        return _error_page(f"不支持的编码：{encoding}")
    entries = [entry_from_dict(d) for d in meta["entries"]]
    action = form.get("action", "")

    try:
        cap = parse_limit(form, default=4)
    except ArchiveError as exc:
        cap = 4
        cap_error = [str(exc)]
    else:
        cap_error = None

    # 编码切换：重新解码并回到编辑页，忽略本轮手工改名
    completion_actions = {"convert"} | _FINALIZE_ACTIONS
    if action not in completion_actions or encoding != meta.get("encoding"):
        try:
            names = _decode_all(entries, encoding)
        except UnicodeDecodeError as exc:
            return _error_page(f"按 {encoding.upper()} 解码失败：{exc}，请改回原编码。")
        meta["encoding"] = encoding
        save_meta(session_path, meta)
        return _edit_page(meta, encoding, names, cap=cap,
                          notice=f"已按 {encoding.upper()} 重新解码未标 UTF-8 的页名，请确认后再生成。")

    # 收集用户提交的页名并校验
    names, row_errors = _collect_names(entries, form)
    general_errors = list(cap_error or [])
    if any(row_errors):
        return _edit_page(meta, encoding, names, errors=row_errors,
                          general_errors=general_errors, cap=cap)

    # 新流程：校对完成 -> 持久化确认页名 + 计算最优基准 -> 结果页
    if action in _FINALIZE_ACTIONS:
        if len(entries) > archive.MAX_PAGES:
            general_errors.append(
                f"当前会话共 {len(entries)} 页，超过留档包 {archive.MAX_PAGES} 页上限；"
                "请把归档拆分为每包不超过 32 页后重新上传。已保留你填写的全部页名。"
            )
            return _edit_page(meta, encoding, names, general_errors=general_errors, cap=cap)
        try:
            plan = _compute_plan(cfg, meta, names, cap)
        except (ArchiveError, ZipError) as exc:
            return _error_page(f"留档方案计算失败：{exc}")

        verified = {
            "id": sid,
            "created": time.time(),
            "encoding": encoding,
            "names": names,
            "baseline_limit": cap,
            "plan": plan.to_dict(),
        }
        save_verified(session_path, verified)
        # 页名可能被再次修改：清理旧的按上限缓存留档包，避免下载到旧方案
        for old in os.listdir(session_path):
            if old.startswith("arc-L") and old.endswith(".arc"):
                try:
                    os.unlink(os.path.join(session_path, old))
                except OSError:
                    pass

        # 保留“原下载”：校对后的 UTF-8 ZIP 落盘供结果页重复下载
        final_path = os.path.join(session_path, FINAL_ZIP_NAME)
        try:
            zipx.write_utf8_zip(upload_path, entries, names, final_path)
        except ZipError as exc:
            if os.path.exists(final_path):
                os.unlink(final_path)
            return _error_page(f"校对 ZIP 生成失败：{exc}")
        return _result_page(meta, verified, plan, cap)

    # 原流程：生成 UTF-8 新 ZIP 并直接下载（流式复制压缩字节，发送后清理）
    output_path = os.path.join(session_path, "converted.zip")
    try:
        zipx.write_utf8_zip(upload_path, entries, names, output_path)
    except ZipError as exc:
        if os.path.exists(output_path):
            os.unlink(output_path)
        return _error_page(str(exc))

    download_name = "converted-" + sid[:8] + ".zip"
    return _file_response(output_path, download_name, delete_after=True)


def handle_result_page(cfg: AppConfig, sid: str, query_string: str):
    meta = load_meta(cfg, sid)
    if meta is None:
        return _error_page("会话不存在或已过期（会话保留 1 小时），请重新上传。",
                           status="404 Not Found")
    verified = load_verified(cfg, sid)
    if verified is None:
        return _error_page("本会话尚未完成页名校对，请先在校对页提交“生成留档方案”。",
                           status="404 Not Found")
    qform = {k: v[0] for k, v in parse_qs(query_string or "", keep_blank_values=True).items()}
    try:
        cap = parse_limit(qform, default=int(verified.get("baseline_limit", 4)))
    except ArchiveError as exc:
        return _error_page(str(exc))

    stored = verified.get("plan") if cap == int(verified.get("baseline_limit", -1)) else None
    if stored is not None:
        plan = archive.Plan.from_dict(stored)
    else:
        try:
            plan = _compute_plan(cfg, meta, verified["names"], cap)
        except (ArchiveError, ZipError) as exc:
            return _error_page(f"留档方案计算失败：{exc}")
    return _result_page(meta, verified, plan, cap)


def handle_download_zip(cfg: AppConfig, sid: str) -> tuple[str, list, bytes] | _FileStream:
    meta = load_meta(cfg, sid)
    verified = load_verified(cfg, sid)
    if meta is None or verified is None:
        return _error_page("校对会话不存在或尚未完成，请重新上传并校对。",
                           status="404 Not Found")
    session_path, upload_path = _session_paths(cfg, sid)
    final_path = os.path.join(session_path, FINAL_ZIP_NAME)
    if not os.path.isfile(final_path):
        try:
            entries = [entry_from_dict(d) for d in meta["entries"]]
            zipx.write_utf8_zip(upload_path, entries, verified["names"], final_path)
        except (ZipError, ArchiveError) as exc:
            return _error_page(f"校对 ZIP 生成失败：{exc}")
    return _file_response(
        final_path, f"校对UTF8-ZIP-{sid[:8]}.zip",
        content_type="application/zip", delete_after=False,
        fallback_name=f"corrected-{sid[:8]}.zip",
    )


def serve_arc(cfg: AppConfig, sid: str, cap: int) -> tuple[str, list, bytes] | _FileStream:
    meta = load_meta(cfg, sid)
    verified = load_verified(cfg, sid)
    if meta is None or verified is None:
        return _error_page("校对会话不存在或尚未完成留档方案，请先提交校对。",
                           status="404 Not Found")
    if not (archive.MIN_BASELINE_LIMIT <= cap <= archive.MAX_BASELINE_LIMIT):
        return _error_page(
            f"基准页上限只能为 {archive.MIN_BASELINE_LIMIT}～{archive.MAX_BASELINE_LIMIT} 的整数",
            status="400 Bad Request",
        )
    session_path, upload_path = _session_paths(cfg, sid)
    arc_path = os.path.join(session_path, f"arc-L{cap}.arc")
    if not os.path.isfile(arc_path):
        try:
            entries = [entry_from_dict(d) for d in meta["entries"]]
            sources = archive.sources_from_zip(upload_path, entries, verified["names"])
            archive.build_archive(arc_path, sources, cap)
        except ArchiveError as exc:
            if os.path.exists(arc_path):
                try:
                    os.unlink(arc_path)
                except OSError:
                    pass
            return _error_page(f"留档包生成失败：{exc}")
    return _file_response(
        arc_path, f"留档包-基准上限{cap}-{sid[:8]}.arc",
        content_type="application/x-ld-archive", delete_after=False,
        fallback_name=f"archive-L{cap}-{sid[:8]}.arc",
    )


def handle_download_arc(cfg: AppConfig, sid: str, query_string: str):
    qform = {k: v[0] for k, v in parse_qs(query_string or "", keep_blank_values=True).items()}
    try:
        cap = parse_limit(qform, default=4)
    except ArchiveError as exc:
        return _error_page(str(exc))
    return serve_arc(cfg, sid, cap)


def handle_make_arc(cfg: AppConfig, environ):
    try:
        form = read_urlencoded_form(environ)
    except _FormError as exc:
        return _error_page(str(exc))
    sid = form.get("id", "")
    try:
        cap = parse_limit(form, default=4)
    except ArchiveError as exc:
        return _error_page(str(exc))
    return serve_arc(cfg, sid, cap)


def handle_restore_arc(cfg: AppConfig, environ):
    length = int(environ.get("CONTENT_LENGTH", "0") or 0)
    if length > MAX_UPLOAD_BYTES:
        return _error_page(f"留档包过大：上传上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MiB")

    sid = _create_session(cfg)
    session_path = os.path.join(cfg.session_dir, sid)
    try:
        try:
            fields, files = parse_multipart(environ, session_path)
        except MultipartError as exc:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page(f"上传内容无法解析：{exc}")

        field_name = next((name for name in _ARC_FILE_FIELDS if name in files), None)
        if field_name is None:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page(
                "请求中缺少留档包文件字段（表单文件字段名应为 arcfile）"
            )
        tmp_upload, _original = files[field_name]
        arc_path = os.path.join(session_path, ARC_UPLOAD_NAME)
        os.replace(tmp_upload, arc_path)

        # 完整严格校验：任一类别错误都在此抛出，绝不产出 ZIP
        try:
            manifest = archive.validate_archive(arc_path)
            zip_path = os.path.join(session_path, "restored.zip")
            archive.write_restored_zip(arc_path, manifest, zip_path)
        except ArchiveError as exc:
            shutil.rmtree(session_path, ignore_errors=True)
            return _error_page(
                f"留档包校验未通过，已拒绝还原，本次不出包：{exc}"
            )

        return _file_response(
            zip_path, f"还原UTF8-ZIP-{sid[:8]}.zip",
            content_type="application/zip", delete_after=True,
            fallback_name=f"restored-{sid[:8]}.zip",
        )
    except Exception as exc:  # 兜底：进程不退出，清理半成品并返回说明页
        shutil.rmtree(session_path, ignore_errors=True)
        return _error_page(f"留档包还原时发生服务器内部错误：{exc}",
                           status="500 Internal Server Error")


def handle_sample_arc(name: str):
    mapping = {
        "arc-good": SAMPLE_ARC_GOOD,
        "arc-corrupt": SAMPLE_ARC_CORRUPT,
    }
    fname = mapping.get(name)
    if fname is None:
        return _error_page("样包不存在", status="404 Not Found")
    path = os.path.join(SAMPLES_DIR, fname)
    if not os.path.isfile(path):
        return _error_page(
            "样包文件尚未生成。请在仓库根目录运行 "
            "`python3 tools/make_archive_samples.py` 后生成本地样包。",
            status="404 Not Found",
        )
    return _file_response(
        path, fname, content_type="application/x-ld-archive", delete_after=False,
    )


def _json_response(obj: dict, status: str = "200 OK"):
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    return status, [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
    ], body


def handle_api_result(cfg: AppConfig, sid: str, query_string: str):
    meta = load_meta(cfg, sid)
    verified = load_verified(cfg, sid)
    if meta is None or verified is None:
        return _json_response({"error": "session not found or not finalized"},
                              status="404 Not Found")
    qform = {k: v[0] for k, v in parse_qs(query_string or "", keep_blank_values=True).items()}
    try:
        cap = parse_limit(qform, default=int(verified.get("baseline_limit", 4)))
    except ArchiveError as exc:
        return _json_response({"error": str(exc)}, status="400 Bad Request")
    stored = verified.get("plan") if cap == int(verified.get("baseline_limit", -1)) else None
    if stored is not None:
        plan = archive.Plan.from_dict(stored)
    else:
        try:
            plan = _compute_plan(cfg, meta, verified["names"], cap)
        except (ArchiveError, ZipError) as exc:
            return _json_response({"error": str(exc)}, status="400 Bad Request")
    return _json_response({
        "session": sid,
        "pages": len(verified["names"]),
        "names": verified["names"],
        **plan.to_dict(),
        "arc_url": f"/download/arc/{sid}?limit={cap}",
        "zip_url": f"/download/zip/{sid}",
    })


class _FileStream:
    """WSGI 流式文件响应载体，区别于普通 HTML 字节响应。"""

    def __init__(self, path: str, download_name: str,
                 content_type: str = "application/zip", delete_after: bool = False,
                 fallback_name: str | None = None):
        self.path = path
        self.download_name = download_name
        self.delete_after = delete_after
        self.size = os.path.getsize(path)
        ascii_name = fallback_name or download_name.encode("ascii", "ignore").decode("ascii")
        if not ascii_name or not all(32 <= ord(c) < 127 for c in ascii_name):
            ascii_name = "download.bin"
        self.headers = [
            ("Content-Type", content_type),
            ("Content-Length", str(self.size)),
            ("Content-Disposition",
             f"attachment; filename*=UTF-8''{quote(download_name)}; "
             f'filename="{ascii_name}"'),
            ("X-Content-Type-Options", "nosniff"),
        ]

    def __iter__(self):
        try:
            with open(self.path, "rb") as f:
                while True:
                    chunk = f.read(zipx.CHUNK_SIZE)
                    if not chunk:
                        break
                    yield chunk
        finally:
            # 仅一次性成品（如还原 ZIP / 旧 /convert 产物）发送后清理；
            # 会话内保留的 final.zip 与按上限缓存的 .arc 由会话 TTL 统一清理。
            if self.delete_after:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass


def _file_response(path: str, download_name: str, **kwargs) -> "_FileStream":
    return _FileStream(path, download_name, **kwargs)


# ---------------------------------------------------------------- WSGI 入口

class Application:
    def __init__(self, data_dir: str):
        self.cfg = AppConfig(data_dir)

    def _respond(self, result, start_response):
        if isinstance(result, _FileStream):
            start_response("200 OK", result.headers)
            return result
        status, headers, body = result
        start_response(status, headers)
        return [body]

    def __call__(self, environ, start_response):
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        query = environ.get("QUERY_STRING", "")
        #  opportunistic TTL 清理（服务单线程串行，无并发竞态；
        #  会话目录 mtime 在每次写入/替换文件时更新，活动会话不会被误删）
        try:
            self.cfg.purge_old_sessions()
        except Exception:
            pass
        try:
            if path == "/health":
                start_response("200 OK", [("Content-Type", "text/plain; charset=utf-8")])
                return [b"ok\n"]

            if path == "/" and method == "GET":
                result = _index_page()

            elif path == "/analyze" and method == "POST":
                result = handle_analyze(self.cfg, environ)

            elif path == "/convert" and method == "POST":
                result = handle_convert(self.cfg, environ)

            elif path == "/restore-arc" and method == "POST":
                result = handle_restore_arc(self.cfg, environ)

            elif path == "/make-arc" and method == "POST":
                result = handle_make_arc(self.cfg, environ)

            elif path.startswith("/session/") and method == "GET":
                rest = path[len("/session/"):]
                suffix = "/result"
                if rest.endswith(suffix) and len(rest) > len(suffix):
                    sid = rest[: -len(suffix)]
                    result = handle_result_page(self.cfg, sid, query)
                else:
                    sid = rest
                    result = self._edit_session_page(sid, query)

            elif path.startswith("/download/zip/") and method == "GET":
                sid = path[len("/download/zip/"):]
                result = handle_download_zip(self.cfg, sid)

            elif path.startswith("/download/arc/") and method == "GET":
                sid = path[len("/download/arc/"):]
                result = handle_download_arc(self.cfg, sid, query)

            elif path.startswith("/api/result/") and method == "GET":
                sid = path[len("/api/result/"):]
                result = handle_api_result(self.cfg, sid, query)

            elif path.startswith("/samples/") and method == "GET":
                result = handle_sample_arc(path[len("/samples/"):])

            else:
                result = _error_page("页面不存在", status="404 Not Found")

            return self._respond(result, start_response)

        except MultipartError as exc:
            status, headers, body = _error_page(f"上传内容无法解析：{exc}")
            start_response(status, headers)
            return [body]
        except ArchiveError as exc:
            # 路由层兜底：任何留档包错误都只返回说明页，进程继续服务后续请求
            status, headers, body = _error_page(str(exc), status="400 Bad Request")
            start_response(status, headers)
            return [body]
        except Exception as exc:  # 最终兜底：不向客户端泄露堆栈，进程不退出
            status, headers, body = _error_page(f"服务器内部错误：{exc}",
                                                status="500 Internal Server Error")
            start_response(status, headers)
            return [body]

    def _edit_session_page(self, sid: str, query_string: str):
        meta = load_meta(self.cfg, sid)
        if meta is None:
            return _error_page("会话不存在或已过期。", status="404 Not Found")
        qs = parse_qs(query_string or "")
        encoding = qs.get("enc", [meta.get("encoding", "gbk")])[0].lower()
        if encoding not in zipx.SUPPORTED_ENCODINGS:
            encoding = meta.get("encoding", "gbk")
        entries = [entry_from_dict(d) for d in meta["entries"]]
        verified = load_verified(self.cfg, sid)
        has_result = verified is not None
        cap = int(verified.get("baseline_limit", 4)) if verified else 4
        if verified is not None and len(verified.get("names", [])) == len(entries):
            # 优先回显已确认的校对页名，方便在结果页返回后继续修改
            names = list(verified["names"])
        else:
            try:
                names = _decode_all(entries, encoding)
            except UnicodeDecodeError:
                names = _decode_all(entries, meta.get("encoding", "gbk"))
                encoding = meta.get("encoding", "gbk")
        return _edit_page(meta, encoding, names, cap=cap, has_result=has_result)
