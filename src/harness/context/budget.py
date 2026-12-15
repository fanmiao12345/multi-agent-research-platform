# -*- coding: utf-8 -*-
"""
harness/context/budget.py —— Context Budget（DEV_PLAN E3 / 步骤 57）

token 预算：不要无限拼接，按比例分配各来源（比例只是策略，可动态调）。

默认比例（文档 E3 示例）：
    instructions 10% / current task 10% / messages 20% / evidence 30% /
    memory 10% / tools 10% / reserve 10%

架构位置：被 builder.compose_context 用于切分总额、截断超限来源；estimate_tokens
同时被 compressors / 多处 stats 统计复用。本模块全部是纯函数（无状态、无 IO）。

教学要点：
- 这里的 token 是"估算"不是 tokenizer 精确值——预算只需数量级正确，
  换取零依赖与 O(len) 速度；真正发给模型前的硬限制由模型网关把关。
- reserve 份额是"留给意外的缓冲"：临时插入的内容（如 HITL 说明）从余量走，
  不至于挤压其它来源。
"""

from __future__ import annotations

import json

DEFAULT_WEIGHTS = {
    "instructions": 0.10, "task": 0.10, "messages": 0.20,
    "evidence": 0.30, "memory": 0.10, "tools": 0.10, "reserve": 0.10,
}


def estimate_tokens(text: str) -> int:
    """粗略估算：中文约 1 字/ token、英文约 4 字符/token（够预算分配用）。

    空串返回 0；非空但全是非中文时 max(1, ...) 保证至少计 1，避免"有内容却
    零预算"的除零/漏配问题。只统计 CJK 基本区（U+4E00–U+9FFF），标点混入
    other 按 1/4 折算——误差可接受，换取实现极简。
    """
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + max(1, other // 4)


def allocate(total_budget: int, weights: dict | None = None) -> dict:
    """把 total_budget 按权重切成各来源可用上限（返回 {kind: tokens}）。

    权重和不必为 1：按 scale 归一化后分配（builder 的旧行为路径正是靠这一
    点把剔除两个键后的剩余权重放大到满额）。零/负权重直接剔除。
    最后一个键走"总额减已分配"的余数法，保证各份之和恰好等于 total_budget
    ——不会因逐项 int 截断而总和超发或漏发。
    """
    weights = dict(DEFAULT_WEIGHTS if weights is None else weights)
    weights = {k: v for k, v in weights.items() if v > 0}
    scale = sum(weights.values()) or 1.0  # or 1.0：全零权重的防御，避免除零
    out: dict[str, int] = {}
    assigned = 0
    keys = list(weights)
    for i, (k, w) in enumerate(weights.items()):
        if i == len(keys) - 1:
            # 末键兜底：吃掉前面 int 截断累积的舍入误差；max(0,…) 防负数
            out[k] = max(0, total_budget - assigned)
        else:
            out[k] = int(total_budget * w / scale)
            assigned += out[k]
    return out


def truncate_to(text: str, limit_tokens: int) -> str:
    """按估算 token 截断（保留开头，超限加标记）。

    保留开头而非结尾：任务说明/标题/结论通常在开头，丢了最伤语义；结尾由
    compressors 的摘要手段兜底。追加"…（按预算截断）…"标记是刻意为之——
    压缩必须可解释，模型和审计者都要能看出"这里被截过"。
    """
    if estimate_tokens(text) <= limit_tokens:
        return text  # 未超限：原文返回，绝不无谓改动（Prompt Cache 友好）
    if limit_tokens <= 0:
        return ""
    marker = "\n…（按预算截断）…"
    if estimate_tokens(marker) >= limit_tokens:
        marker = ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if estimate_tokens(text[:middle] + marker) <= limit_tokens:
            low = middle
        else:
            high = middle - 1
    return text[:low] + marker


def estimate_payload(value) -> int:
    """估算序列化后的字段及结构开销，含工具声明和调用参数。"""
    return estimate_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
