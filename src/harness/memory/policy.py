# -*- coding: utf-8 -*-
"""
harness/memory/policy.py —— Memory Write Policy（DEV_PLAN F4 / 步骤 71）

长期记忆不允许“全量自动记录”。只有命中条件才允许写：
    用户明确要求 / 稳定偏好 / 已验证的重要事实 / 可复用经验
任何自动提取的候选必须显式过一遍这里，返回 (允许与否, 原因)。
"""

from __future__ import annotations

import re

# 命中条件 → 人类可读理由的映射；key 同时是 should_write 的开关名
WRITE_RULES = {
    "explicit": "用户明确要求记住",
    "stable": "长期偏好或约定",
    "verified": "已验证的重要事实（带来源/置信度高）",
    "reusable": "可复用经验（成功策略/操作方法）",
}


RESEARCH_REPAIR_SOURCE = "research-repair:"

_CREDENTIAL = re.compile(
    r"密码|口令|密钥|令牌|私钥|pass(?:word|phrase)|api[ _-]?key|secret|"
    r"token|authorization|bearer\s|cookie|-----BEGIN|\bsk-[\w-]+|"
    r"\bgh[pousr]_|\beyJ[\w-]+\.[\w-]+\.[\w-]+|://[^\s/@]+:[^\s/@]+@",
    re.IGNORECASE,
)


def contains_credentials(text: str) -> bool:
    return bool(_CREDENTIAL.search(text))


def should_write(kind: str, *, explicit: bool = False, stable: bool = False,
                 verified: bool = False, reusable: bool = False) -> tuple[bool, str]:
    reasons = []
    if explicit:
        reasons.append(WRITE_RULES["explicit"])
    if kind in ("semantic",) and stable:
        reasons.append(WRITE_RULES["stable"])
    if verified:
        reasons.append(WRITE_RULES["verified"])
    if kind == "procedural" and reusable:
        reasons.append(WRITE_RULES["reusable"])
    if kind == "episodic":
        # 历史任务只保留“值得借鉴”的：失败/成功经验默认不自动沉淀为长期
        # 注意：这里在 reasons 判定之前返回——即便 explicit=True 也拒，
        # 显式沉淀必须由调用方走带确认的专用入口，而不是伪装成普通候选
        return False, "episodic 只能经专用审核入口写入长期库"
    if reasons:
        return True, "；".join(reasons)
    return False, "未命中任何写入条件（不允许自动全量记录）"
