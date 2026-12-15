# -*- coding: utf-8 -*-
"""
harness/tools/result_processor.py —— Tool Result Processing（步骤 48）

对工具输出做进入上下文前的处理：超长截断、连续重复行去重、文本化。
Executable 统一经 process() 后再写回 role=tool 消息，防止大输出撑爆上下文。

截断策略：超出 max_chars 时按 3:1 分给头尾，中间留截断标记，保证总量 ≈ max_chars。

设计动机：工具输出对模型是"参考信息"而非"必须逐字保留的数据"，
上下文预算安全比完整性重要。头部通常是结论/摘要，尾部常含错误信息
或收尾日志，中段多为重复细节（目录列表、逐行日志），因此 3:1 保头
保尾、牺牲中段是信息性价比最高的切法。max_chars 默认 4000，量纲是
字符而非 token——经验上 4000 字符约折合 1k~2k token，单个工具结果
占这个量级对上下文是可控的。
"""

from __future__ import annotations

import re

_SECRET_KEY = (r"password|passphrase|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|"
               r"session[-_ ]?token|token|authorization|set-cookie|cookie|secret|"
               r"private[-_ ]?key|密码|口令|令牌|密钥|私钥")
_SECRET_LINE = re.compile(rf"(?im)^.*(?<![\w-])['\"]?(?:{_SECRET_KEY})['\"]?\s*[:=].*$")
_SECRET_VALUE = re.compile(
    r"(?i)\bbearer\s+[^\s,;\"']+|(?<=://)[^\s/@]+:[^\s/@]+@|"
    r"\b(?:sk-[\w-]{8,}|gh[pousr]_[\w-]{8,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b")
_PRIVATE_KEY = re.compile(r"-----BEGIN [^-\r\n]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-\r\n]*PRIVATE KEY-----|\Z)")


def redact_tool_payload(value):
    """屏蔽常见凭据字段和文本格式，保留其余审批预览和工具结果。"""
    if isinstance(value, dict):
        return {key: ("<REDACTED>" if re.fullmatch(_SECRET_KEY, str(key), re.IGNORECASE)
                      else redact_tool_payload(item)) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_tool_payload(item) for item in value]
    if isinstance(value, str):
        value = _PRIVATE_KEY.sub("<REDACTED>", value)
        return _SECRET_VALUE.sub("<REDACTED>", _SECRET_LINE.sub("<REDACTED>", value))
    return value


def process(name: str, raw: object, max_chars: int = 4000,
            head_keep: int | None = None, tail_keep: int | None = None) -> str:
    """把任意工具返回值压成安全长度的文本（Executor 成功路径的最后一环）。

    参数：
        raw：工具原始返回值，任意类型（先 str() 文本化）。
        max_chars：截断阈值（字符）；恰好等于时不截断。
        head_keep / tail_keep：自定义头/尾保留量（字符）；未成对给出、
            或两者加标记超出预算时，回退到默认 3:1 切分。
    副作用：无（纯函数）。
    失败模式：无抛错路径；极端小的 max_chars（扣掉标记后不足 40
        字符）走硬切兜底，保证返回总长仍 ≈ max_chars。
    """
    # ---- 段落意图：文本化 + 连续重复行去重 ----
    # 典型受益者是循环输出的日志/表格：连续重复行对模型几乎零信息
    # 量，却按字符实打实消耗预算。只压"相邻重复"——隔行重复可能
    # 是有意的结构（如交替表头），不该误伤。
    text = str(redact_tool_payload(raw))
    lines = text.splitlines()
    deduped: list[str] = []
    for line in lines:
        if deduped and line == deduped[-1]:
            continue                    # 连续重复行只留一行
        deduped.append(line)
    text = "\n".join(deduped)

    # ---- 段落意图：超长截断（头 : 尾 = 3 : 1）----
    # 标记本身计入总预算（keep = max_chars - 标记长），保证截断后
    # 总长不超标；标记里写明原始长度，模型能意识到信息被裁过。
    if len(text) > max_chars:
        marker = f"\n…（结果过长已截断：原 {len(text)} 字符）…\n"
        keep = max_chars - len(marker)
        if keep < 40:  # 极端小阈值兜底：头尾切分已无意义，直接硬切+标记
            return text[:max_chars] + marker
        if head_keep is None or head_keep + (tail_keep or 0) + len(marker) > max_chars:
            head_keep = int(keep * 3 / 4)
            tail_keep = keep - head_keep
        head = text[:head_keep]
        tail = text[-tail_keep:]
        text = f"{head}{marker}{tail}"
    return text
