# -*- coding: utf-8 -*-
"""
harness/storage/sources.py —— 来源登记、导入与去重（S2-01/S2-05/S2-06 本地部分）

在架构中的位置：上游是 ingest 包（fetcher 抓回的网页、html_extract/pdf_extract
提取的正文都在 add_url / add_file 落地登记），下游是证据层与执行链——
usable_texts() 供给"可引用的原文清单"，segments() 给 [E-xxx] 引用提供
段落/页码定位，withdraw/expire/add_version 支撑 D3-04/05 的证据治理。
本模块与 artifacts.py 同为 storage 包"落盘唯一通道"的两个舱室：本舱室管
"证据从哪来"，artifacts 管"成果写到哪"。

一次导入的边界：
- kind=file：读用户显式给出的本地 TXT/Markdown/PDF 文件（只读原文，从不回写）；
- kind=paste：粘贴文本。
- 每个来源登记 id、获取时间、内容哈希、原始地址与最终存储位置；
- 结果分类：ok / partial / duplicate / empty / unsupported / too_large / read_failed，
  所有分类都登记进索引，供页面与评测看到明确结果；
- 全文按格式保存到 job_dir/sources/ 下，段落定位（标题+段落号+字符偏移）写入
  同名 .meta.json；sources.json 保存来源清单索引（不含段落明细）。

关键不变式：
- 失败也要登记：读取失败/不支持/超限的来源同样拿到 id 并进索引——
  页面与评测必须能看到"这份资料为什么没用"，而不是凭空消失；
- 原子写：全文与索引一律先写临时文件再 os.replace，断电/崩溃不留半个文件；
- 去重以正文哈希为准（原哈希 + 空白折叠归一哈希双口径），重复来源登记
  duplicate_of 指向先到的正本，自身不落全文文件；
- 索引是权威：索引里没有 file_name 的来源一律视为无正文（full_text 返回 None）。

限制（实用化计划 1.3 拟定值，超限明确拒绝，不静默截断）：
MAX_SOURCES=20、单来源 2MB、任务累计存储 10MB。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path

from src.harness.run_store import write_json
from src.harness.storage.paths import canonical, ensure_relative_name, resolve_under

# 限额三口径（实用化计划 1.3）：单任务来源数 / 单来源字节数 / 任务累计字节数。
# 量纲都是"正文 UTF-8 字节数"而非字符数；超限走明确失败分类或抛
# SourceImportError，绝不静默截断冒充完整导入。
MAX_SOURCES = 20
MAX_BYTES_PER_SOURCE = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 10 * 1024 * 1024

# 明确不支持的扩展名：给出可操作提示，而不是按二进制乱码导入。
_BLOCKED_EXTS = {
    "doc": "DOC 旧格式不受支持，请另存为 .txt/.md 或文本粘贴",
    "docx": "DOCX 不受首批支持，请另存为 .txt/.md 或文本粘贴",
    "xls": "表格格式不受支持", "xlsx": "表格格式不受支持",
    "ppt": "演示文稿不受支持", "pptx": "演示文稿不受支持",
    "png": "图片资料不受支持", "jpg": "图片资料不受支持", "jpeg": "图片资料不受支持",
    "gif": "图片资料不受支持", "webp": "图片资料不受支持",
    "zip": "压缩包不受支持，请先解压出文本", "rar": "压缩包不受支持，请先解压出文本",
    "7z": "压缩包不受支持，请先解压出文本", "gz": "压缩包不受支持，请先解压出文本",
    "exe": "可执行文件不受支持", "dll": "二进制文件不受支持", "bin": "二进制文件不受支持",
}
# 文本类扩展名白名单：只有这些（以及 pdf 专项、无扩展名的内容探测）能走
# 文本解码路径；其余扩展名要么在黑名单里给提示，要么按二进制拒绝。
_TEXT_EXTS = {"txt", "text", "md", "markdown"}
# ATX 标题行判定：行首 0~3 空格 + 1~6 个 # + 至少一个非空白字符（CommonMark
# 口径）；要求 \S 是为了"#单独占一行"这类装饰用法不算标题。html_extract
# 产出的 "# 标题" 行与 md 原生标题都走同一条正则，段落定位口径因此统一。
_HEADING = re.compile(r"^ {0,3}#{1,6}\s+\S", re.MULTILINE)
# 二进制嗅探只看前 1KB：二进制格式的魔数/NUL 都在文件头，读全文件纯属浪费
_BINARY_SNIFF_BYTES = 1024

# 抓取器状态 → 存储层分类（B4；见 SourceStore.add_url）。
# 归并逻辑：四类"没拿到内容"的网络失败统一折成 read_failed（对下游而言
# 都是"这份网页读不到"）；unsupported_type 独立成类（URL 合法但不是文本）；
# 其余状态一一对应。未知状态原样透传（dict.get 第二参数），新状态不静默改类。
_FETCH_TO_STORAGE = {
    "http_error": "read_failed", "timeout": "read_failed",
    "network_error": "read_failed", "redirect_limit": "read_failed",
    "unsupported_type": "unsupported",
    "too_large": "too_large", "ok": "ok", "partial": "partial", "empty": "empty",
}


@dataclass
class SourceRecord:
    """单个来源的全量元数据（同时承担"落盘 meta"与"索引摘要"两个角色）。

    生命周期：由 add_paste / add_file / add_url 构造并经 _commit 落盘；
    后续治理操作（撤回/过期/升版本）通过 _load_record 读回、改状态字段、
    _replace_record 写回。序列化形态即 meta() 的 asdict 输出，存为
    <source_id>.meta.json；索引里只保留 _index_record 挑出的白名单字段
    （segments 明细太大，只进 meta 不进索引）。纯数据类，无行为、无锁。
    """
    source_id: str
    kind: str                      # file | paste | url
    display: str                   # 原名 / “粘贴文本 N” / 网页标题或URL
    original_address: str          # 原文件规范路径 / "paste:N" / 请求的原始URL
    title: str
    content_format: str            # txt | md
    status: str                    # ok|partial|duplicate|empty|unsupported|too_large|read_failed|withdrawn|expired|superseded
    status_message: str = ""
    byte_size: int = 0
    content_hash: str = ""
    normalized_hash: str = ""
    captured_at: str = ""          # 导入时间（本机文件/网页的“获取时间”）
    published_date: str = "unknown"  # 本地文件/网页发布日期未知，不冒充
    duplicate_of: str | None = None
    file_name: str = ""            # 相对 job 目录的全文文件；失败来源为空
    encoding: str = ""
    segment_count: int = 0
    segments: list[dict] = field(default_factory=list)  # 仅写入 <id>.meta.json
    # URL 来源（S2-05）：最终URL（重定向后）、HTTP状态、内容类型；非URL来源留空
    final_url: str = ""
    http_status: int | None = None
    content_type: str = ""
    # D3-04/05：PDF 页范围、来源版本与共享来源血缘
    page_count: int = 0
    source_version: int = 1
    root_source_id: str = ""
    source_job_id: str = ""
    retrieved_at: str = ""
    withdrawn_at: str = ""
    withdrawal_reason: str = ""
    expires_at: str = ""
    superseded_by: str = ""
    supersedes: str = ""

    def meta(self) -> dict:
        """全字段字典（落盘 <id>.meta.json 的形态）；dataclass 加字段自动跟进。"""
        return asdict(self)


def _now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def _new_source_id() -> str:
    # 10 位十六进制随机段：足够避免任务内碰撞，又比完整 uuid 短，适合做文件名前缀
    return "src_" + uuid.uuid4().hex[:10]


def _sha256(data: bytes | str) -> str:
    # str 统一按 UTF-8 编码后哈希：保证同一文本的 bytes/str 两条路得到同一指纹
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _normalize(text: str) -> str:
    """空白折叠：只用来识别“转载/同文”等实质重复，不代表展示。"""
    return " ".join(text.split())


def _ext_of(path: str | Path) -> str:
    # 小写去点：.PDF/.Md 与 .pdf/.md 同判，Windows 大小写不敏感习惯
    return Path(path).suffix.lower().lstrip(".")


def detect_format(text: str, ext: str = "") -> str:
    """判定正文格式（txt|md）：扩展名优先，其次按内容探测 ATX 标题行。

    为什么"看内容"就够：Markdown 与纯文本的工程差异只在标题结构，
    正文里出现 "# 标题" 行即按 md 存，段落定位就能利用标题层级。
    """
    if ext in ("md", "markdown") or _HEADING.search(text):
        return "md"
    return "txt"


def split_segments(text: str, *, max_heading=120,
                   page_spans: list[dict] | None = None) -> list[dict]:
    """按标题与空行切分，返回可定位原文的段落。

    每条包含 heading/paragraph/start/end；PDF 来源额外包含 page 页码，
    非 PDF 来源 page=None。标题行本身不算段落。
    """
    # ---- 段落意图：单遍扫描，用字符偏移而非行号定位 ----
    # start/end 是相对全文的字符偏移（splitlines(keepends=True) 保证
    # 换行符计入 offset），配合 text[start:end] 即可精确还原段落原文，
    # 引用 [E-xxx] 的定位（第 N 段）因此可以回链到可核对的原文片段。
    segments = []
    current_heading = ""
    paragraph_index = 0
    buf_start = None
    offset = 0
    for line in text.splitlines(keepends=True):
        stripped = line.strip()
        if _HEADING.match(line):
            if buf_start is not None:  # 标题前没有空行时先收拢上一段落
                segments.append({"heading": current_heading, "paragraph": paragraph_index,
                                 "start": buf_start, "end": offset})
                paragraph_index += 1
                buf_start = None
            current_heading = stripped[:max_heading]
            offset += len(line)
            continue
        # 空行是段落边界：buf_start 从 None→偏移（开段）→回 None（收段）
        if buf_start is None and stripped:
            buf_start = offset
        elif buf_start is not None and not stripped:
            segments.append({"heading": current_heading, "paragraph": paragraph_index,
                             "start": buf_start, "end": offset})
            paragraph_index += 1
            buf_start = None
        offset += len(line)
    if buf_start is not None:
        segments.append({"heading": current_heading, "paragraph": paragraph_index,
                         "start": buf_start, "end": offset})
    # ---- 段落意图：PDF 页码回填 ----
    # PDF 原文没有空行语义，页码只能靠 pdf_extract 记录的页偏移区间反查；
    # 非 PDF 来源明确写 None（不是"不知道"的省略，是"无此维度"）。
    if page_spans:
        for segment in segments:
            segment["page"] = _page_for_offset(segment["start"], page_spans)
    else:
        for segment in segments:
            segment["page"] = None
    return segments


def _page_for_offset(offset: int, page_spans: list[dict]) -> int | None:
    """按字符偏移查所属页码；落在页间隙（不应发生）返回 None。

    start == end == offset 分支兜住"空页"边界：页区间退化成空集时，
    恰好落在该点的段落仍归此页，避免页码丢成 None。
    """
    for span in page_spans:
        start = int(span.get("start") or 0)
        end = int(span.get("end") or start)
        if start <= offset < end or (start == end == offset):
            return int(span.get("page") or 0) or None
    return None


def _title_of(text: str) -> str:
    """取正文首个非空行当标题候选（剥掉 Markdown # 前缀），截 120 字符。"""
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        s = re.sub(r"^ {0,3}#{1,6}\s+", "", s)
        return s[:120]
    return ""


def _decode_bytes(data: bytes) -> tuple[str, str, str, str]:
    """返回 (text, encoding, status, message)。UTF-8→GB18030→替换式降级。"""
    # 两级尝试顺序（utf-8-sig → gb18030）不可对调：GB18030 几乎能解任何
    # 字节序列，放前面会把损坏的 UTF-8 错误地解成天书且不报错。
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding), encoding, "ok", ""
        except UnicodeDecodeError:
            continue
    text = data.decode("utf-8", errors="replace")
    bad = text.count("\ufffd")
    # 最后一级降级是"部分可读"而非失败：统计替换字符数写进 message，
    # 用户能知道这份资料可信度打了折扣（partial 分类由此而来）
    return (text, "utf-8-replace", "partial",
            f"{bad} 处字节无法按 UTF-8/GB18030 解码，已用替换字符保留其余正文")


def _looks_binary(data: bytes) -> bool:
    """1KB 前缀嗅探是否二进制：含 NUL 字节，或控制字符占比超 30%。

    为什么不能只看扩展名：伪装成 .txt 的二进制（doc 实为 zip、损坏的
    下载文件）解码后是一屏乱码，不如在入口明确 unsupported。
    """
    sample = data[:_BINARY_SNIFF_BYTES]
    if not sample:
        return False
    if b"\x00" in sample:
        return True
    # 允许 \t(9) \n(10) \r(13) 等常见文本控制符，其余 <32 视为二进制信号
    non_text = sum(1 for b in sample if b < 9 or 13 < b < 32)
    return non_text / len(sample) > 0.3


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写文本：临时文件 + fsync + os.replace，读方只见完整旧版或完整新版。

    本函数同时被 sources 与 artifacts 复用（storage 包的落盘底层）。
    副作用：在目标目录留 .src-*.tmp 临时文件（成功后被 replace 消耗，
    失败由 finally 清理）；newline="" 禁止 Python 自动改写换行符。
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".src-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


class SourceImportError(ValueError):
    """导入结果里没有可用来源：任务必须在此停止并明确提示。"""


class SourceStore:
    """一个 job 目录内的来源存储与索引：job_dir/sources/ + sources.json。

    目录契约：每个来源正文存 sources/<source_id>.<format>，全量元数据存
    sources/<source_id>.meta.json，清单索引存 sources.json（不含段落明细）。
    生命周期：按 job 构造；导入期（import_texts_and_files / add_url）写入，
    引用与治理期只读或做状态变更。与 artifacts 同理，索引每次操作重新
    加载，实例不缓存状态。线程安全性：未加锁，按"单 job 单执行流"使用；
    写路径不是原子序列，并发写可能触发 id 冲突类错误（宁可失败不覆盖）。

    字段含义：
    - job_dir：受控根目录（sources/ 与 sources.json 都经 paths 定位）；
    - directory：来源正文目录 job_dir/sources/；
    - index_path：来源清单索引 sources.json。
    """

    def __init__(self, job_dir: Path):
        self.job_dir = Path(job_dir)
        self.directory = resolve_under(job_dir, "sources")
        self.directory.mkdir(parents=True, exist_ok=True)
        self.index_path = resolve_under(job_dir, "sources.json")

    # ---- 索引读写 -------------------------------------------------------
    def load_index(self) -> list[dict]:
        """加载来源清单索引；文件缺失视为空库，损坏则拒绝继续导入。

        为什么损坏不"修复"或重建：索引是"哪些来源存在过"的唯一事实源，
        带病重建会静默丢来源——抛错让人介入才是诚实口径。
        """
        if not self.index_path.exists():
            return []
        try:
            with self.index_path.open(encoding="utf-8") as f:
                data = json.load(f)
            return data.get("sources", []) if isinstance(data, dict) else []
        except Exception:
            raise SourceImportError("sources.json 无法解析，拒绝覆盖未知历史索引") from None

    @staticmethod
    def _index_record(meta: dict) -> dict:
        """索引白名单投影：全量 meta 里挑稳定字段进 sources.json。

        segments 明细只留在 <id>.meta.json——索引保持轻量，页面列清单
        一次性读它也不至于撑爆内存。
        """
        return {k: meta.get(k) for k in (
            "source_id", "kind", "display", "original_address", "title",
            "content_format", "status", "status_message", "byte_size",
            "content_hash", "normalized_hash", "captured_at", "published_date",
            "duplicate_of", "file_name", "encoding", "segment_count",
            "final_url", "http_status", "content_type", "page_count",
            "source_version", "root_source_id", "source_job_id", "retrieved_at",
            "withdrawn_at", "withdrawal_reason", "expires_at", "superseded_by",
            "supersedes")}

    def _replace_record(self, record: SourceRecord) -> None:
        """覆盖同一来源的 meta 与索引摘要；用于版本、撤回和过期状态。

        与 _commit 的区别：只允许"已有来源"的原位更新，找不到同 id 条目
        直接抛错（新增必须走 _commit 的去重检查）。副作用：重写 meta
        文件与 sources.json。
        """
        meta = record.meta()
        write_json(self.directory / f"{record.source_id}.meta.json", meta)
        index = self.load_index()
        found = False
        for position, item in enumerate(index):
            if item.get("source_id") == record.source_id:
                index[position] = self._index_record(meta)
                found = True
                break
        if not found:
            raise SourceImportError(f"来源不存在：{record.source_id}")
        write_json(self.index_path, {"schema_version": 1, "sources": index})

    def _commit(self, record: SourceRecord, text: str | None) -> None:
        """持久化一个来源：有全文先原子写全文，再写 meta 与索引。

        text=None 表示无正文的登记（失败分类/重复来源/空粘贴）——只写
        meta 与索引，file_name 保持为空。写入顺序"全文 → meta → 索引"：
        索引是下游发现的入口，它最后写意味着中途失败最多留下孤儿文件，
        不会出现"索引有记录但全文缺失"的半登记状态。失败模式：id 与
        索引既有条目冲突时抛 SourceImportError。
        """
        if text is not None:
            safe_name = ensure_relative_name(record.file_name)
            text_path = self.directory / safe_name
            _atomic_write_text(text_path, text)
            record.file_name = f"sources/{safe_name}"
        meta = record.meta()
        write_json(self.directory / f"{record.source_id}.meta.json", meta)
        index = self.load_index()
        if any(item.get("source_id") == record.source_id for item in index):
            raise SourceImportError(f"来源 id 冲突：{record.source_id}")
        index.append(self._index_record(meta))
        write_json(self.index_path, {"schema_version": 1, "sources": index})

    # ---- 重复识别 -------------------------------------------------------
    def find_duplicate(self, content_hash: str, normalized: str) -> tuple[str, str] | None:
        """返回 (source_id, 说明)；同哈希或实质同文（空白折叠一致）视为重复。

        只与 status=ok 的正本比对：partial 是"打折的可用"，duplicate/
        失败类来源自己就不是正本，不参与重复判定（避免重复指向重复）。
        双哈希口径：content_hash 逐字节一致；normalized_hash 是空白折叠后
        的 SHA-256，抓"同一篇文章两种排版"的转载。索引按插入序扫描，
        先登记者为正本（duplicate_of 指向它）。
        """
        for record in self.load_index():
            if record.get("status") != "ok":
                continue
            if record.get("content_hash") == content_hash:
                return record["source_id"], "与现有来源内容完全相同"
            if record.get("normalized_hash") == normalized:
                return record["source_id"], "与现有来源实质相同（仅空白/换行差异），视为转载"
        return None

    # ---- 导入入口 -------------------------------------------------------
    def add_paste(self, text: str, *, display_index: int) -> SourceRecord:
        """登记一段粘贴文本；空粘贴也登记（empty 分类），不静默丢弃。"""
        if not text.strip():
            record = SourceRecord(
                source_id=_new_source_id(), kind="paste",
                display=f"粘贴文本 {display_index}",
                original_address=f"paste:{display_index}", title="",
                content_format="txt", status="empty",
                status_message="粘贴内容为空", captured_at=_now(),
                published_date="unknown")
            self._commit(record, None)
            return record
        return self._add(text=text, kind="paste",
                         display=f"粘贴文本 {display_index}",
                         original_address=f"paste:{display_index}")

    def add_file(self, path: str | Path) -> SourceRecord:
        """导入一个本地文件（用户显式给出路径；只读原文，从不回写）。

        分诊顺序即失败优先级：存在性 → 普通文件 → 扩展名白/黑名单 →
        大小限额 → PDF 专项 → 二进制嗅探 → 文本解码。每一步失败都产出
        带明确分类的登记条目（read_failed/unsupported/too_large），
        全部失败形态都进索引可查。副作用：只读源文件；成功时经 _commit
        落盘全文。PDF 走 extract_pdf，页码区间透传给段落定位。
        """
        original = canonical(path)
        display = Path(path).name or "文件"

        def failed(message: str) -> SourceRecord:
            # 失败来源也要登记进索引，页面才能显示“读取失败/不支持”
            now = _now()
            return SourceRecord(
                source_id=_new_source_id(), kind="file", display=display,
                original_address=str(original), title="", content_format="txt",
                status="read_failed", status_message=message,
                captured_at=now, retrieved_at=now)

        # ---- 段落意图：存在性与类型检查 ----
        if not original.exists():
            record = failed(f"文件不存在或不可读：{display}")
            self._commit(record, None)
            return record
        if not original.is_file():
            record = failed(f"不是普通文件：{display}")
            self._commit(record, None)
            return record
        # ---- 段落意图：扩展名黑名单（可操作提示）----
        ext = _ext_of(original)
        if ext in _BLOCKED_EXTS:
            record = SourceRecord(source_id=_new_source_id(), kind="file",
                                  display=display, original_address=str(original),
                                  title="", content_format="txt", status="unsupported",
                                  status_message=_BLOCKED_EXTS[ext])
            self._commit(record, None)
            return record
        # ---- 段落意图：读取与单来源限额 ----
        try:
            data = original.read_bytes()
        except OSError as e:
            record = failed(f"读取失败：{type(e).__name__}")
            self._commit(record, None)
            return record
        if len(data) > MAX_BYTES_PER_SOURCE:
            record = SourceRecord(source_id=_new_source_id(), kind="file",
                                  display=display, original_address=str(original),
                                  title="", content_format="txt", status="too_large",
                                  status_message=(f"超过单来源 "
                                                  f"{MAX_BYTES_PER_SOURCE // (1024 * 1024)}MB 上限，"
                                                  "请拆分或缩小范围，不会静默截断"))
            self._commit(record, None)
            return record
        # ---- 段落意图：PDF 专项（页数/耗时限额在 extract_pdf 内）----
        if ext == "pdf":
            from src.harness.ingest.pdf_extract import extract_pdf
            extracted = extract_pdf(data)
            pdf_status = extracted.get("status") or "read_failed"
            if pdf_status not in ("ok", "partial"):
                record = SourceRecord(
                    source_id=_new_source_id(), kind="file", display=display,
                    original_address=str(original), title="", content_format="txt",
                    status=pdf_status, status_message=extracted.get("message") or "PDF 不可读取",
                    page_count=int(extracted.get("page_count") or 0),
                    captured_at=_now(), retrieved_at=_now())
                self._commit(record, None)
                return record
            return self._add(
                text=extracted.get("text") or "", kind="file", display=display,
                original_address=str(original), ext="txt", encoding="utf-8",
                base_status=pdf_status, base_message=extracted.get("message") or "",
                page_count=int(extracted.get("page_count") or 0),
                page_spans=extracted.get("pages") or [])
        # ---- 段落意图：文本路径（嗅探 → 解码 → 空文判定）----
        # 二进制嗅探先于文本解码：NUL/控制字符占比高的“文本扩展名”文件仍是二进制
        if _looks_binary(data):
            record = SourceRecord(source_id=_new_source_id(), kind="file",
                                  display=display, original_address=str(original),
                                  title="", content_format="txt", status="unsupported",
                                  status_message="检测为二进制/非文本文件，不受支持")
            self._commit(record, None)
            return record
        if ext not in _TEXT_EXTS:
            ext = ""  # 无扩展名/未知文本扩展名：按内容探测
        text, encoding, status, message = _decode_bytes(data)
        if not text.strip():
            status, message = "empty", "文件没有可提取的文本内容"
        return self._add(text=text, kind="file", display=display,
                         original_address=str(original), ext=ext,
                         encoding=encoding, base_status=status, base_message=message)

    def _merge_url_fields(self, record: SourceRecord, url_fields: dict | None) -> SourceRecord:
        """把抓取层的 URL 字段（最终URL/HTTP状态/类型/标题）合并进记录。

        只合并白名单键且"键存在才写"：非 URL 来源（file/paste）传 None
        直接跳过，字段保持默认空值。
        """
        if url_fields:
            for key in ("final_url", "http_status", "content_type", "title"):
                if key in url_fields:
                    setattr(record, key, url_fields[key])
        return record

    def add_url(self, *, url: str, text: str | None = None, title: str = "",
                final_url: str = "", http_status: int | None = None,
                content_type: str = "", encoding: str = "", status: str = "ok",
                message: str = "", content_format: str | None = None) -> SourceRecord:
        """登记一个网页来源（S2-02/05 URL 侧）。

        url=原始请求URL；final_url=重定向后的最终URL（无则同 url）；
        status 为 fetcher/extractor 给出的分类，这里映射为存储层分类：
        http_error/timeout/network_error/redirect_limit→read_failed，
        unsupported_type→unsupported，too_large/ok/partial/empty 原样保留。
        ok/partial 需要 text（已提取正文）。

        失败模式：任何失败分类都产出登记条目（fail_record 内部提交），
        不抛异常——调用方按返回的 record.status 分发；单来源超限返回
        too_large 条目，绝不截断正文冒充完整。
        """
        storage_status = _FETCH_TO_STORAGE.get(status, status)
        url_fields = {"final_url": final_url or url,
                      "http_status": http_status, "content_type": content_type or "",
                      "title": (title or "")[:200]}
        # 展示名三级降级：网页标题 → 最终URL → 请求URL（截 200 字符防超长炸版面）
        display = (title or final_url or url)[:200] or url[:200]

        def fail_record(reason_status: str, reason_message: str) -> SourceRecord:
            record = SourceRecord(source_id=_new_source_id(), kind="url", display=display,
                                  original_address=url, title=url_fields["title"],
                                  content_format="txt", status=reason_status,
                                  status_message=reason_message, captured_at=_now(),
                                  published_date="unknown")
            self._merge_url_fields(record, url_fields)
            self._commit(record, None)
            return record

        if storage_status not in ("ok", "partial"):
            return fail_record(storage_status, message or status)
        if text is None or not text.strip():
            return fail_record("empty", "网页没有可提取的文本内容")
        if len(text.encode("utf-8")) > MAX_BYTES_PER_SOURCE:
            return fail_record("too_large",
                               f"提取正文超过 {MAX_BYTES_PER_SOURCE // (1024 * 1024)}MB 上限，"
                               "不会静默截断")
        return self._add(text=text, kind="url", display=display,
                         original_address=url, ext="md" if content_format == "md" else "",
                         encoding=encoding or "utf-8", base_status=storage_status,
                         base_message=message, url_fields=url_fields)

    def _add(self, text: str, *, kind: str, display: str, original_address: str,
             ext: str = "", encoding: str = "utf-8",
             base_status: str = "ok", base_message: str = "",
             url_fields: dict | None = None, page_count: int = 0,
             page_spans: list[dict] | None = None) -> SourceRecord:
        """三类导入入口共用的"正文落地"管线：切段落 → 分诊 → 去重 → 提交。

        参数 base_status/base_message 承载入口分诊结论（如 PDF 的 partial）；
        page_spans 仅 PDF 来源携带，用于段落页码回填。返回的 record 已提交
        （全文落盘 + 进索引），或为失败/重复分类条目。
        """
        byte_size = len(text.encode("utf-8"))
        content_format = detect_format(text, ext)
        segments = split_segments(text, page_spans=page_spans)
        now = _now()
        # ---- 段落意图：入口已判定的失败分类直接登记 ----
        if base_status not in ("ok", "partial"):
            record = SourceRecord(
                source_id=_new_source_id(), kind=kind, display=display,
                original_address=original_address, title=_title_of(text),
                content_format=content_format, status=base_status,
                status_message=base_message, byte_size=0, captured_at=now,
                retrieved_at=now, published_date="unknown", encoding=encoding,
                page_count=page_count)
            self._merge_url_fields(record, url_fields)
            self._commit(record, None)
            return record
        # ---- 段落意图：单来源限额（正文口径复检）----
        if byte_size > MAX_BYTES_PER_SOURCE:
            record = SourceRecord(
                source_id=_new_source_id(), kind=kind, display=display,
                original_address=original_address, title="",
                content_format="txt", status="too_large",
                status_message=(f"超过单来源 {MAX_BYTES_PER_SOURCE // (1024 * 1024)}MB 上限，"
                                "请拆分或缩小范围，不会静默截断"), captured_at=now,
                retrieved_at=now, published_date="unknown", page_count=page_count)
            self._merge_url_fields(record, url_fields)
            self._commit(record, None)
            return record
        # ---- 段落意图：构造正本记录并做重复判定 ----
        record = SourceRecord(
            source_id=_new_source_id(), kind=kind, display=display,
            original_address=original_address, title=_title_of(text),
            content_format=content_format, status=base_status,
            status_message=base_message, byte_size=byte_size,
            content_hash=_sha256(text), normalized_hash=_sha256(_normalize(text)),
            captured_at=now, retrieved_at=now, published_date="unknown",
            encoding=encoding, page_count=page_count,
            segment_count=len(segments), segments=segments)
        self._merge_url_fields(record, url_fields)
        duplicate = self.find_duplicate(record.content_hash, record.normalized_hash)
        if duplicate:
            # 重复来源：登记 duplicate_of 指向正本，但丢弃段落明细、不落全文
            # （全文与正本相同，磁盘上留一份就够）
            record.status = "duplicate"
            record.status_message = duplicate[1]
            record.duplicate_of = duplicate[0]
            record.segments = []
            record.segment_count = 0
            self._commit(record, None)
            return record
        # ---- 段落意图：正本落盘 ----
        file_name = f"{record.source_id}.{content_format}"
        record.file_name = file_name  # _commit 校验裸文件名后补 sources/ 前缀
        self._commit(record, text)
        return record

    # ---- D3-05：版本、撤回、过期与共享血缘 -------------------------------
    def _load_record(self, source_id: str) -> SourceRecord:
        """从 <id>.meta.json 读回完整 SourceRecord；不存在/损坏抛错。

        只接受白名单字段构造（防 meta 文件被塞入未知键炸掉 dataclass），
        兼容"索引加字段后旧 meta 缺键"的形态——缺的键取 dataclass 默认值。
        """
        safe_name = ensure_relative_name(source_id)
        path = self.directory / f"{safe_name}.meta.json"
        if not path.exists():
            raise SourceImportError(f"来源不存在：{source_id}")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            fields = SourceRecord.__dataclass_fields__
            return SourceRecord(**{k: v for k, v in data.items() if k in fields})
        except Exception:  # noqa: BLE001
            raise SourceImportError(f"来源元数据无法解析：{source_id}") from None

    def usable_texts(self) -> list[tuple[dict, str]]:
        """返回可用来源的索引记录与全文；消费者不得把失败/撤回来源当证据。

        "可用"口径：status ∈ {ok, partial} 且索引登记了 file_name 且全文
        实际可读——三者缺一都跳过（partial 照样可用，但要带着 status_message
        的折扣说明被引用）。
        """
        result = []
        for record in self.load_index():
            if record.get("status") not in ("ok", "partial") or not record.get("file_name"):
                continue
            # 二次确认全文实际可读：索引在而文件被外部删除时跳过而非抛错
            text = self.full_text(record["source_id"])
            if text is not None:
                result.append((record, text))
        return result

    def attach_source_library(self, library: "SourceStore", *, source_job_id: str) -> None:
        """在空任务库复用已导入正文，并保留原始元数据和定位。"""
        if self.index_path.exists():
            raise SourceImportError("来源库已初始化，不能接入共享来源")
        index = []
        for item in library.load_index():
            record = library._load_record(item["source_id"])
            if record.file_name:
                original = resolve_under(library.job_dir, record.file_name)
                target = resolve_under(self.job_dir, record.file_name)
                try:
                    os.link(original, target)
                except OSError:
                    shutil.copyfile(original, target)
            record.root_source_id = record.root_source_id or record.source_id
            record.source_job_id = source_job_id
            meta = record.meta()
            write_json(self.directory / f"{record.source_id}.meta.json", meta)
            index.append(self._index_record(meta))
        write_json(self.index_path, {"schema_version": 1, "sources": index})

    def link_source_library(self, library: "SourceStore", *, source_job_id: str = "") -> int:
        """按正文哈希把本地来源关联到根共享库；不复制全文，不改变原始证据。

        参数 library 是共享库 job（shared_sources）的 SourceStore。本方法
        只写血缘字段（root_source_id / source_version / source_job_id），
        全文留在各自 job 内——撤回共享来源时，靠血缘能追到所有引用方。
        返回成功建立关联的条数。哈希表双口径登记：content_hash 优先，
        normalized_hash 用 setdefault 补位（同一正本两种哈希都能命中）。
        """
        by_hash = {}
        for record in library.load_index():
            if record.get("content_hash"):
                by_hash[record["content_hash"]] = record
            if record.get("normalized_hash"):
                by_hash.setdefault(record["normalized_hash"], record)
        linked = 0
        for item in self.load_index():
            if item.get("status") not in ("ok", "partial"):
                continue
            root = (by_hash.get(item.get("content_hash"))
                    or by_hash.get(item.get("normalized_hash")))
            if not root:
                continue
            record = self._load_record(item["source_id"])
            record.root_source_id = root.get("source_id") or ""
            record.source_version = int(root.get("source_version") or 1)
            record.source_job_id = source_job_id or root.get("source_job_id") or ""
            record.retrieved_at = (root.get("retrieved_at")
                                   or root.get("captured_at") or record.retrieved_at)
            self._replace_record(record)
            linked += 1
        return linked

    def withdraw(self, source_id: str, reason: str) -> dict:
        """撤回来源并返回其下游引用；状态改为 withdrawn，后续不得继续作为证据。

        幂等：已处于 withdrawn/expired 的来源不再重复改写（但依然返回
        依赖清单，供上层提示）。副作用：重写该来源 meta 与索引。
        """
        record = self._load_record(source_id)
        dependents = self.find_dependents(source_id)
        if record.status not in ("withdrawn", "expired"):
            record.status = "withdrawn"
            record.withdrawn_at = _now()
            record.withdrawal_reason = (reason or "用户撤回来源").strip()
            record.status_message = f"来源已撤回：{record.withdrawal_reason}"
            self._replace_record(record)
        return {"source": record.meta(), "dependents": dependents}

    def set_expiry(self, source_id: str, expires_at: str) -> SourceRecord:
        """登记来源失效时间；到期后由 expire_due 统一标记，不静默继续引用。"""
        if not expires_at or not expires_at.strip():
            raise SourceImportError("expires_at不能为空")
        record = self._load_record(source_id)
        record.expires_at = expires_at.strip()
        self._replace_record(record)
        return record

    def expire_due(self, *, now: str = "") -> list[dict]:
        """把已到 expires_at 的来源标为 expired，并返回状态变化清单。

        参数 now 可注入假时钟（离线测试确定性）。字符串比较成立的前提：
        expires_at 全部为 ISO 时间戳（同格式字典序即时间序）。只处理仍是
        ok/partial 的来源——已撤回/已被替代的不需要再标过期。
        """
        current = now or datetime.datetime.now().isoformat(timespec="seconds")
        changed = []
        for item in self.load_index():
            expires_at = (item.get("expires_at") or "").strip()
            if not expires_at or item.get("status") not in ("ok", "partial"):
                continue
            if expires_at <= current:
                record = self._load_record(item["source_id"])
                record.status = "expired"
                record.withdrawn_at = current
                record.withdrawal_reason = f"来源于 {expires_at} 过期"
                record.status_message = record.withdrawal_reason
                self._replace_record(record)
                changed.append(record.meta())
        return changed

    def add_version(self, source_id: str, text: str, *, title: str = "",
                    published_date: str = "unknown") -> SourceRecord:
        """新增来源版本：旧版标 superseded，新版保留来源血缘和递增版本号。

        执行顺序：新版先走 _add 正常落地（复用去重/限额/段落定位；与库内
        其他来源完全相同时拒绝——"新版本"必须有实质差异）；随后补写血缘
        （version+1、supersedes=旧id、root_source_id 沿袭链头），最后把
        旧版标 superseded。两步都完成后，全文与新旧行链均一致可追溯。
        """
        old = self._load_record(source_id)
        new = self._add(text=text, kind=old.kind, display=old.display,
                        original_address=old.original_address,
                        ext=old.content_format, encoding=old.encoding,
                        base_status="ok", base_message="", page_count=old.page_count)
        if new.status == "duplicate":
            raise SourceImportError("新版本正文与库内其他来源相同，不能作为独立版本")
        now = _now()
        new.title = (title or _title_of(text))[:200]
        new.published_date = published_date or "unknown"
        new.source_version = int(old.source_version or 1) + 1
        # root_source_id 沿袭链头（旧版自己就是链头时取旧版 id），血缘不断链
        new.root_source_id = old.root_source_id or old.source_id
        new.source_job_id = old.source_job_id
        new.supersedes = old.source_id
        new.retrieved_at = now
        self._replace_record(new)
        old.status = "superseded"
        old.superseded_by = new.source_id
        old.status_message = f"已被新版本 {new.source_id} 替代"
        self._replace_record(old)
        return new

    def find_dependents(self, source_id: str) -> list[dict]:
        """扫描任务 JSON 产物，找引用该来源或其共享根来源的下游文件。

        文本子串匹配（含血缘 id 的文件都会命中），是"宁可多报不可漏报"
        的口径：撤回提示要让用户看到全部可能受影响的产物。
        jobs_root 的特判：共享库 job 位于 jobs/shared_sources/，其上游
        任务根要多上一层。
        """
        if not source_id:
            return []
        jobs_root = (self.job_dir.parent.parent
                     if self.job_dir.name == "shared_sources"
                     else self.job_dir.parent)
        refs = []
        for path in jobs_root.rglob("*.json"):
            try:
                raw = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if source_id not in raw:
                continue
            refs.append({"path": path.relative_to(jobs_root).as_posix(),
                         "kind": path.stem})
        return sorted(refs, key=lambda item: item["path"])

    # ---- 读取 -----------------------------------------------------------
    def segments(self, source_id: str) -> list[dict]:
        """返回来源段落定位；PDF 记录的 page 字段用于生成页码定位。

        读的是 <id>.meta.json（segments 全量明细只存 meta，不在索引）。
        """
        return list(self._load_record(source_id).segments)

    def full_text(self, source_id: str) -> str | None:
        """按 source_id 返回全文；失败/重复来源没有全文（返回 None）。

        None 是明确的"无正文"信号（与空串区分）：调用方不得把 None
        当成空文档继续处理。文件被外部删掉也返回 None 而非抛错——
        上层按"不可用来源"口径处理即可。
        """
        for record in self.load_index():
            if record.get("source_id") == source_id:
                if not record.get("file_name"):
                    return None
                path = resolve_under(self.job_dir, record["file_name"])
                try:
                    with path.open(encoding="utf-8", newline="") as source:
                        return source.read()
                except OSError:
                    return None
        return None

    def summary(self) -> dict:
        """来源库统计快照：总数/可用数/分类计数/累计字节数 + 全量索引。

        供页面展示与限额判定（import_texts_and_files、check_total_limit
        都以这里的 usable / stored_bytes 为准）。
        """
        index = self.load_index()
        counts: dict[str, int] = {}
        usable = 0
        total_bytes = 0
        for record in index:
            counts[record["status"]] = counts.get(record["status"], 0) + 1
            if record["status"] in ("ok", "partial"):
                usable += 1
                total_bytes += int(record.get("byte_size") or 0)
        return {"schema_version": 1, "total": len(index), "usable": usable,
                "statuses": counts, "stored_bytes": total_bytes,
                "sources": index}


def import_texts_and_files(job_dir: Path, texts: tuple[str, ...],
                           files: tuple[str, ...]) -> SourceStore:
    """执行整批本地导入（S2-01 分类、S2-05 登记、S2-06 去重与定位）。

    抛出 SourceImportError（带全部条目说明）当且仅当一个可用来源都没有；
    部分失败会登记进索引并由调用方展示，不静默吞掉。
    """
    # ---- 段落意图：入口先卡单任务来源数上限 ----
    if len(texts) + len(files) > MAX_SOURCES:
        raise SourceImportError(
            f"资料超过单任务 {MAX_SOURCES} 个来源的上限，请缩小导入范围")
    store = SourceStore(job_dir)
    # ---- 段落意图：逐条导入并逐条复检累计限额 ----
    # 每条导完就 _check_total：超限当场抛错，绝不把超额资料默默全收
    for index, text in enumerate(texts, start=1):
        store.add_paste(text, display_index=index)
        _check_total(store)
    for path in files:
        store.add_file(path)
        _check_total(store)
    # ---- 段落意图：终检——一个可用来源都没有则整体失败 ----
    summary = store.summary()
    if summary["usable"] == 0:
        notes = []
        for record in summary["sources"]:
            label = record.get("display") or record.get("source_id")
            if record["status"] == "duplicate":
                notes.append(f"{label}：{record.get('status_message')}")
            else:
                notes.append(f"{label}：{record.get('status_message') or record['status']}")
        detail = "；".join(notes) if notes else "没有可用资料"
        raise SourceImportError(f"导入后没有可用资料：{detail}")
    return store


def check_total_limit(store: SourceStore) -> None:
    """累计正文超过10MB时明确拒绝，不静默继续导入。"""
    if store.summary()["stored_bytes"] > MAX_TOTAL_BYTES:
        raise SourceImportError(
            f"任务累计正文超过 {MAX_TOTAL_BYTES // (1024 * 1024)}MB 上限，请缩小导入范围")


def _check_total(store: SourceStore) -> None:
    """check_total_limit 的私有别名：导入循环内的每条后复检入口。"""
    check_total_limit(store)
