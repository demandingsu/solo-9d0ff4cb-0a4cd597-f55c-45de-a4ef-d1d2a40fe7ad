# 旧光盘扫描册服务：页名编码修复 + 跨页共享块留档包

档案员把旧光盘里的扫描册 ZIP 上传到网页后，先为未标 UTF-8 的页名选择
**GBK** 或 **CP437**（标了 UTF-8 的条目始终按标记读取），网页逐页列出、
可逐页改名并解决重名；页名合法唯一后下载统一 UTF-8 页名的新 ZIP，
每页解压内容与原条目**逐字节一致**（原下载，完整保留）。

同册扫描件常共用底表或版头。校对完成的会话（**≤ 32 页且页名均合法唯一**）
还可以设置 **1～4 张基准页上限**，生成二进制**留档包（`.arc`，魔数 `LDARCPK1`）**：
每页解压字节从头按 **64 KiB** 切块（末块按余量），系统精确枚举基准页组合，
让基准页直存各块、其余页与任一基准块逐字节相同的块改存基准块引用、
剩余块直存，使**直存块总字节数最少**。结果页显示所选基准页码与直存总字节数，
并提供留档包下载。网页也可**单独上传留档包**，严格校验后还原下载 UTF-8 ZIP，
页序、页名与每页解压内容逐字节一致。

整个应用仅依赖 **Python 标准库**（自定义流式 ZIP / 二进制包读写 + WSGI 服务），
可通过 Docker Compose 一键启动。处理展开 96 MiB 的跨页共享块样包时，
服务进程峰值 RSS（`/proc/<pid>/status` VmHWM）实测约 **23 MiB**，
满足全程 **≤ 64 MiB** 的约束。

---

## 一、快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 打开 http://localhost:8000
```

- 上传文件与会话写入命名卷 `archive-data`（容器内 `/data`），会话保留 1 小时自动清理；
- `./samples` 只读挂载到容器内 `/samples`，并通过 `APP_SAMPLES_DIR=/samples` 供页面样包下载；
- 容器 `mem_limit: 128m`（进程级 64 MiB 约束由 e2e 的 VmHWM 断言保证，实测约 23 MiB）；
- 健康检查访问 `/health`。

停止：`docker compose down`（加 `-v` 同时删除数据卷）。

### 本地直接运行（无需 Docker、无需第三方依赖）

```bash
python3 -m app.server                      # 默认 0.0.0.0:8000，数据目录取 $APP_DATA_DIR 或 /data
APP_DATA_DIR=./data APP_PORT=8000 \
APP_SAMPLES_DIR=./samples python3 -m app.server
```

> 运行环境为 Python 3.11+（开发与测试在 3.11，镜像使用 `python:3.12-slim`）。

### 重新生成全部样包

```bash
python3 tools/make_samples.py            # 旧 GBK 96MiB 输入 ZIP + 末页 CRC 损坏副本
python3 tools/make_archive_samples.py   # 96MiB 跨页共享源 ZIP + 合法留档包 + 8 个损坏样本
```

样包已随工作区提供于 `samples/`；两个生成脚本均为确定性、分块流式，可重复运行。

---

## 二、网页使用流程

1. 首页 **① 上传旧 ZIP，校对页名**：选择候选编码 GBK/CP437 后上传。
   服务端解析中心目录、校验本地头并全量流式 CRC/Deflate 校验；
   通过后进入校对页，同名页红色高亮并标注“同名页 ×N”，每页一个改名输入框。
2. 在校对页逐页改名。页名规则（服务端再次校验）：非空、不含 `/` 或 `\`、
   不含空字节、UTF-8 编码 ≤ 65535 字节、全局唯一。
   - 点击 **“生成并下载校对 UTF-8 ZIP（原下载）”**（`action=convert`）：
     沿用原压缩字节原样搬运，立即下载新 ZIP（旧功能，任意页数可用）。
   - 选择 **基准页上限（1～4）** 后点击 **“校验通过 → 显示最优基准与直存字节并生成留档包”**
     （`action=finalize`）：
     - 若页数 **> 32** 或页名仍有误/重复：页面说明原因，**保留全部已填页名**回到校对页；
     - 通过后进入结果页：展示会话页数、上限、**所选基准页码（含页名标签）**、
       **直存块总字节数**、展开总字节、引用节省比例；提供
       **留档包下载**（`.arc`）与**校对 UTF-8 ZIP 下载**（会话内保留，可重复下载），
       并可用下拉框切换 1～4 重新枚举方案。
3. 首页 **② 单独上传留档包，还原 UTF-8 ZIP**：选择 `.arc` 上传。
   服务端执行结构 + 语义 + 校验和全套校验；通过后直接下载还原的 UTF-8 ZIP；
   任一错误返回 400 中文说明页且**不出包**，服务进程不退出，后续包照常处理。
4. 首页还提供内置样包下载：`/samples/arc-good`（96 MiB 共享块好包）、
   `/samples/arc-corrupt`（CRC 损坏包）。

---

## 三、留档包二进制格式（v1，魔数 `LDARCPK1`）

小端序。完整读写实现见 `app/archive.py`（`ARC_MAGIC = b"LDARCPK1"`，`ARC_VERSION = 1`）。

```
文件头
  magic                 8 字节   4C 44 41 52 43 50 4B 31 ("LDARCPK1")
  version               u16      = 1
  flags                 u16      = 0（保留）
  page_count            u32      1..32
  baseline_count        u32      1..page_count
  baseline_page_index   u32 × baseline_count   升序、唯一，0 基页码
  total_chunks          u32      全部页切块总数
  expanded_bytes        u64      全部页解压字节之和（展开总字节）
  direct_bytes          u64      全部直存块载荷字节之和（优化目标值）
  header_crc32          u32      文件头前缀（不含本字段）的 CRC32
逐页记录（页序即页码顺序）
  name_len              u16
  name_utf8              name_len 字节   严格 UTF-8 的校对后页名
  page_len              u64              该页解压字节数
  page_crc32            u32              整页解压内容 CRC32
  chunk_count           u32              ceil(page_len / 65536)
  逐块记录（每块从头按 64 KiB 切，末块按余量）：
    kind                u8       0=直存块  1=基准引用块
    chunk_len           u32      该块字节数（必须符合 64 KiB 边界）
    chunk_crc32         u32      该块解压字节 CRC32
    kind=0: payload[chunk_len]             直存块原始字节
    kind=1: ref_page    u32      被引用基准页 0 基页码（必须在基准列表中）
            ref_chunk   u32      被引用基准页内块序号（不得越界）
文件尾
  archive_crc32         u32      除本字段外整个文件的 CRC32
```

### 生成规则与最优基准选择

- 第一遍流式扫描每页解压字节并按 64 KiB 定块，只保存每块的
  `(长度, CRC32, SHA-256)` 摘要，不持有块字节；
- 内容同一性键为 `(块长, SHA-256)`；
- 对上限 `L ∈ {1,2,3,4}`，枚举所有 `1..L` 个基准页的组合
  （32 页时最多 ΣC(32,k) ≈ 4.1 万组），按下列公式精确计算直存字节：

  `D(B) = Σ_{p∈B} len(page_p)`（基准页各块全部直存）
        `+ Σ_{p∉B} Σ_{chunk c of p, key(c) ∉ ⋃_{b∈B} keys(b)} len(c)`

  取 `D(B)` 最小者；平局依次取基准页数更少、页码元组字典序更小，结果确定；
- 第二遍流式写出：基准页所有块直存；非基准页块若命中任一基准块内容键，
  改写为 `(基准页, 基准块序号)` 引用（规范目标取基准页升序、块序首次出现），
  否则直存。写出后校验实写直存字节与计划值一致。

### 校验与拒绝类别（`archive.validate_archive`）

解析与校验分三阶段，任一失败抛 `ArchiveError`（中文消息，页面 400 展示）：

1. **结构解析**：魔数/版本 → 头 CRC → 基准索引范围/唯一/升序 →
   逐页逐块严格定长读取；
2. **语义规则**：头部总字节/块数/直存统计一致；基准页不得含引用；
   引用目标页必须是基准页；引用块号不得超出目标页块数；引用块长度/CRC 与基准块一致；
3. **内容校验**：每个直存块 CRC32、逐页重组 CRC32 与页长、文件尾整包 CRC32。

| 损坏情形 | 页面原因关键词（示例消息） |
| --- | --- |
| 魔数错误 / 版本不符 | “留档包魔数错误：文件开头为 …，应为 LDARCPK1” / “版本不支持” |
| 截断（任何读取超 EOF、缺文件尾 CRC） | “留档包已截断：…需要 N 字节，实际仅读到 …” |
| 块长或页长不符（边界/块数/总长） | “第 X 页第 Y 块块长不符…” / “第 X 页页长不符…” |
| 基准页含引用 | “基准页含引用：第 X 页是所选基准页，但其第 Y 块是引用块…” |
| 引用非基准页 | “引用非基准页：…引用了第 Z 页，而该页不在基准页列表 …” |
| 引用越界块 | “引用越界：…引用第 Z 页的第 K 块，但该基准页只有 M 块” |
| 校验不符（块/页/整包 CRC） | “校验不符：第 X 页第 Y 个直存块 CRC32 不匹配…” / “文件尾整包 CRC32 不匹配” |

失败时还原流程删除半成品、不返回 ZIP；WSGI 应用对每个请求独立兜底，
**服务进程不退出**，后续上传照常处理（e2e 已验证“8 个损坏包连发 → 好包成功”）。

### 命令行工具

```bash
python3 -m app.archive info    samples/sample_archive_96MiB.arc   # 完整校验 + 逐页清单
python3 -m app.archive verify  <包>.arc                            # 仅校验，成功退出码 0
python3 -m app.archive restore <包>.arc <还原.zip>                 # 校验并还原 UTF-8 ZIP
```

---

## 四、HTTP 接口一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 首页：ZIP 校对表单 + 留档包还原表单 + 样包链接 |
| GET | `/health` | 健康检查，返回 `ok` |
| POST | `/analyze` | `multipart/form-data`：`zipfile`（ZIP 文件）、`encoding=gbk\|cp437`；成功返回校对页 HTML |
| POST | `/convert` | `urlencoded`：`id`、`encoding`、`action=convert\|finalize\|reencode`、`name_<i>`、`baseline_limit=1..4`；`convert` 直接回 UTF-8 ZIP，`finalize` 回结果页 HTML，校验失败回校对页（保留输入） |
| GET | `/session/<id>` | 校对页；已 finalize 时优先回显确认页名；`?enc=gbk\|cp437` 重新解码 |
| GET | `/session/<id>/result?limit=1..4` | 留档方案结果页（切换上限重算） |
| GET | `/download/zip/<id>` | 下载会话保留的校对 UTF-8 ZIP（`final.zip`） |
| GET | `/download/arc/<id>?limit=1..4` | 按需生成并下载 `arc-L<L>.arc`（会话内缓存） |
| POST | `/make-arc` | `urlencoded`：`id`、`baseline_limit`；直接返回 `.arc` 文件 |
| POST | `/restore-arc` | `multipart/form-data`：文件字段 `arcfile`（兼容别名 `archive/arc/package/file`）；成功返回还原 ZIP，失败 400 中文页 |
| GET | `/api/result/<id>?limit=1..4` | 方案 JSON（基准页码、直存/总字节、下载 URL） |
| GET | `/samples/arc-good` | 下载 `samples/sample_archive_96MiB.arc` |
| GET | `/samples/arc-corrupt` | 下载 `samples/sample_archive_corrupt.arc` |

所有下载均带 `Content-Length` 与 RFC 5987 UTF-8 文件名；响应以 64 KiB 分块流式回传。

---

## 五、样包清单（`samples/`）

| 文件 | 大小（约） | 说明 |
| --- | --- | --- |
| `sample_gbk_96MiB.zip` | 100.7 MB | 旧任务输入：12 页 × 8 MiB = 展开 96 MiB；GBK 页名无 UTF-8 标志；第 6/7 页同名不同内容；Stored/Deflate 混合 |
| `sample_gbk_96MiB_corrupt.zip` | 100.7 MB | 上者末页数据区翻转 1 字节，触发 CRC 不符 |
| `sample_shared_96MiB.zip` | 0.77 MB | 新任务共享块源 ZIP：12 页 × 128 个 64 KiB 块 = 展开 **100,663,296 字节（96 MiB）**；UTF-8 页名、Deflate |
| `sample_archive_96MiB.arc` | 61.9 MB | 用服务归档器 `cap=4` 生成的合法留档包；最优基准 **第 1～4 页**，直存 **61,865,984 字节（59.00 MiB）**，引用节省 38,797,312 字节（38.5%） |
| `sample_archive_corrupt.arc` | 61.9 MB | 好包首个直存块载荷翻转 1 字节 → “校验不符” |
| `sample_archive_bad_magic.arc` | 7 KB | 魔数被改写 → “魔数错误” |
| `sample_archive_truncated.arc` | 6.9 KB | 尾部截断 → “截断” |
| `sample_archive_bad_length.arc` | 7 KB | 篡改块长字段 → “块长不符” |
| `sample_archive_bad_checksum.arc` | 7 KB | 翻转直存载荷 → “校验不符” |
| `sample_archive_baseline_ref.arc` | 0.25 KB | 基准页含引用块 → “基准页含引用” |
| `sample_archive_ref_nonbaseline.arc` | 0.25 KB | 引用指向非基准页 → “引用非基准页” |
| `sample_archive_ref_out_of_range.arc` | 0.25 KB | 引用块号越界 → “引用越界” |

共享块构造：16 个 64 KiB 确定性“底表/版头”块池；每页第 0 块为全册共用版头
（池 0）、末块为共用版尾（池 15），中间 72 块在该页分到的 4 个池块中循环，
其余 54 块为该页独有正文。前 4 页的池分组恰好覆盖全部 16 个共享块，
因此 `cap=4` 的最优解为基准第 1～4 页；`cap=1` 时精确枚举的最优为第 2 页
（同价平局按字典序/页数规则之外的内容代价决定，e2e 仅断言基准数为 1）。

---

## 六、测试与内存验证

```bash
# 全部单元 / WSGI 测试（48 项，纯标准库，约 3 秒）
python3 tests/test_app.py        # 旧 ZIP 流程 24 项
python3 tests/test_archive.py    # 留档包格式/优化器/六类损坏/WSGI 全流程 24 项
python3 -m unittest discover -s tests -p 'test_*.py'

# 真实 HTTP 端到端 + VmHWM 峰值 RSS 断言（会启动临时服务）
python3 tools/http_e2e_check.py        # 旧 GBK 96MiB 双样包全流程，端口 18080
python3 tools/archive_e2e_check.py     # 新留档包 96MiB 全流程 + 8 损坏连发 + 33 页拦截，端口 18081
```

最近一次实测（本机 Python 3.11，16 核容器宿主）：

- `tests`：**48/48 通过**；
- `http_e2e_check.py`：全部通过，服务进程 **VmHWM = 23,453,696 字节（22.37 MiB）≤ 64 MiB**；
- `archive_e2e_check.py`：全部通过（12 秒），覆盖上传共享 96 MiB ZIP →
  finalize → 结果页/JSON → cap4/cap1 arc 下载独立校验 → 保留 ZIP 与两份 arc 还原
  逐字节一致 → 8 个损坏样本全部 400 且原因关键词正确 → 损坏后好包照常 →
  33 页拦截并保留页名；服务进程 **VmHWM = 24,416,256 字节（23.29 MiB）≤ 64 MiB**。

`tools/archive_e2e_check.py` 可用环境变量 `ARCHIVE_E2E_PORT`（或 `TEST_PORT`）改端口；
RSS 直接读服务子进程 `/proc/<pid>/status` 的 `VmHWM`（进程生命周期峰值，不依赖采样时机）。

### 内存控制要点

- ZIP / arc 解析只读头部与目录，数据始终按 64 KiB 分块；
- multipart 上传文件由流式扫描器直接写入会话目录临时文件，不进入内存；
- Deflate 解压使用 `decompressobj(-15)` 并以 `max_length=64KiB` 限幅、
  循环消化 `unconsumed_tail`，高压缩比条目也不会一次性吐出整页；
- 留档包生成采用两遍扫描：第一遍仅存块摘要（每块 32 字节 SHA-256 + 元数据），
  第二遍才读块字节并流式写包；校验/还原同样分块流式，重组页时不整页驻留；
- 成品 ZIP / arc 均落临时盘，WSGI 响应以 64 KiB 块回传；
- 服务默认单线程串行处理请求（wsgiref；waitress 亦配置 `threads=1`），
  避免并发把多份大归档同时带入内存。

---

## 七、旧 ZIP 流程的错误处理（保留能力）

| 情况 | 页面提示要点 |
| --- | --- |
| 非 ZIP / 缺 EOCD | 找不到 ZIP 结束记录 |
| 中心目录或本地头签名坏 | 对应包头签名损坏 |
| 归档截断 | 数据区/包头超出文件末尾、缺少 N 字节 |
| 加密条目 | 不接收加密 ZIP |
| 含子目录 / 路径分隔符 / 目录条目 | 不接收含子目录的扁平归档 |
| 不支持的压缩方式 / 数据描述符 / 分卷 / ZIP64 | 对应中文拒绝原因 |
| CRC 不符 | 给出包头 CRC 与实际 CRC、指出第几页 |
| Deflate 流损坏 / 尺寸不符 | 条目级错误，指出页码与 zlib 原因 |
| 页名重复/非法 | 校对页逐行标红，阻止完成 |

任何失败即删除当次上传/半成品，绝不产出成品；损坏样包与正常样包的端到端行为由
`tools/http_e2e_check.py` 与 `tests/test_app.py` 锁定。

---

## 八、目录结构

```
app/
  zipx.py          流式 ZIP 解析、校验（限幅解压）、UTF-8 重写
  archive.py       LDARCPK1 留档包：切块摘要、最优基准枚举、流式写出、
                   三阶段严格校验、还原 UTF-8 ZIP、CLI（info/verify/restore）
  multipart.py     流式 multipart/form-data 解析（文件直接落临时盘）
  webapp.py        WSGI 应用：上传/校对/finalize/结果页/下载/arc 还原/样包路由
  server.py        入口：有 waitress 用 waitress（threads=1），否则回退 wsgiref
tools/
  make_samples.py           生成旧 GBK 96MiB 样包与 CRC 损坏副本
  make_archive_samples.py   生成共享 96MiB 源 ZIP、好留档包与 8 类损坏样本
  http_e2e_check.py         旧流程真实 HTTP 端到端 + VmHWM 断言（端口 18080）
  archive_e2e_check.py      留档包全流程 HTTP 端到端 + 损坏连发 + RSS 断言（端口 18081）
tests/
  test_app.py       旧 ZIP / multipart / WSGI 测试（24 项）
  test_archive.py   留档包单元与 WSGI 测试（24 项，含随机暴力对拍优化器）
samples/            生成产物（见第五节；约 360 MB，可用脚本重新生成）
Dockerfile
docker-compose.yml  （命名卷 archive-data、挂 ./samples:/samples:ro、mem_limit 128m）
requirements.txt    运行时仅标准库；waitress 为可选声明（默认不安装）
```
