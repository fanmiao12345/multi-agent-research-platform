# -*- coding: utf-8 -*-
"""
llm/mock.py —— MockLLM Adapter（DEV_PLAN A0.5 / D-003 Mock First）

没有 API Key 也能驱动整个 Harness：用确定性关键词规则“假装思考”。
规则 = 一个极简模型：命中规则就请求工具，否则返回文本。
Unit Test 因此不依赖真实模型与 token。

Mock First（D-003）的教学目的：把「大脑」降级成确定性规则后，Agent 的
其余部分（循环、工具执行、护栏、Trace、预算）都能离线开发与测试；接
真实模型时只换 Adapter，图与 Harness 一行不改。这依赖两条纪律：
1. 规则输入取「最后一条 user 消息」，与真实模型的注意力入口保持一致；
2. 工具结果回合必须收尾（不再要工具），否则 Loop 永不终止——真实模型
   靠提示词约束，Mock 靠 chat() 第 0 步的硬规则保证。
"""

from __future__ import annotations

import re

from src.llm.base import ChatResult, LLMAdapter, ToolCall

_TIME_WORDS = ("几点了", "几点", "时间", "日期", "今天星期")
_WEB_WORDS = ("搜索", "查资料", "调研", "联网", "检索", "查一下")


class MockLLM(LLMAdapter):
    """确定性 Mock 大脑。model_name 固定便于 Trace 识别。

    无状态、无 IO：同一输入永远同一输出，天然线程安全，可跨 Run 复用。
    run_mode / provider 固定为 "mock"，供预算账本把这类调用记为
    「已知零成本」（区别于真实调用的真金白银）。
    """

    model_name = "mock-rule-v1"
    run_mode = "mock"
    provider = "mock"

    def chat(self, messages: list[dict], tools: list | None = None) -> ChatResult:
        """按确定性规则决定回复文本或工具请求。

        参数遵循 base.LLMAdapter 约定；本实现是纯函数，无副作用、永不抛错。
        判定顺序（先到先得）：工具结果收尾 → 长文本保护 → 时间词 →
        算式 → 搜索词（需 tools 已注册）→ 兜底回声。顺序即优先级：
        收尾最优先保证 Loop 一定能终止。
        """
        # 0) 上一条是工具结果 -> 扮演"看完结果收尾"的模型（与规则触发同等重要）
        # ---- 段落意图：工具结果回合，收集本轮全部结果后直接收尾 ----
        # 倒序聚合连续的 tool 消息、遇到上一条 tool_calls 就停，只汇总
        # 「当前这轮」的结果，避免把历史轮次的结果重复念一遍。
        if messages and messages[-1].get("role") == "tool":
            results = []
            for m in reversed(messages):
                if m.get("role") == "tool":
                    content = m["content"]
                    if content.startswith("[tool-error] 工具 calculator 执行失败"):
                        content = "无法计算该表达式。"
                    results.append(content)
                elif m.get("tool_calls"):
                    break
            summary = "\n".join(f"- {r}" for r in reversed(results))
            return ChatResult(content=f"工具已返回内容：\n{summary}")

        # ---- 段落意图：提取规则判断的输入（最近一条 user 消息）----
        # 最近一条用户消息是规则判断的输入
        text = ""
        for m in reversed(messages):
            if m.get("role") == "user" and m.get("content"):
                text = m["content"]
                break
        # Context Builder 的附加块不能改变规则大脑对原始用户请求的判断。
        if text.startswith("<<CONTEXT>>\n"):
            _, separator, question = text.rpartition("\n\n[本轮问题]\n")
            text = question if separator else ""
        else:
            text = text.split("<<CONTEXT>>", 1)[0]
        text = text.replace("，", " ").replace("？", " ")

        # ---- 段落意图：长文本保护 ----
        # 长文本保护：>200 字不做逐词路由（模拟"长输入交给真实模型"的语义，
        # 避免长文里的零散关键词误触发工具）。阈值 200 量纲为中文字符，
        # 是教学经验值：普通一句话任务远低于它，长调研输入必然超过。
        if len(text) > 200:
            return ChatResult(content="（模拟大脑）这是一段较长的输入，离线模式不做逐词路由。"
                                      "配置 API Key 后由真实模型处理。")

        # ---- 段落意图：关键词路由（时间 → 算式 → 搜索 → 回声兜底）----
        def tool(name: str, arguments: dict) -> ChatResult:
            # id 固定为 "mock_1"：确定性 Mock 不需要唯一 id，只要能被
            # tools_node 按 tool_call_id 配对回填即可。
            return ChatResult(tool_calls=[ToolCall(id="mock_1", name=name,
                                                   arguments=arguments)])

        if any(k in text for k in _TIME_WORDS):
            return tool("current_time", {})
        expr = self._find_expression(text)
        if expr:
            return tool("calculator", {"expression": expr})
        # 未注册工具时不要乱请求：`and tools` 模拟真实模型「只请求本轮
        # 可见工具」的行为；query 截断 40 字符防超长查询。
        if any(k in text for k in _WEB_WORDS) and tools:  # 未注册工具时不要乱请求
            return tool("web_search", {"query": text[:40] or "mock"})
        # 兜底回声：截断 80 字符，既给出可见反馈又避免 Trace 膨胀。
        return ChatResult(content=f"（mock）收到：{text[:80] or '（空）'}")

    @staticmethod
    def _find_expression(text: str) -> str | None:
        """取出含数字与运算符的最长片段（含中文算符翻译）。

        返回最长的「像算式」片段；无数字片段、或用户没有表达计算意图
        （缺少 计算/算/等于/多少 等触发词）时返回 None——意图门槛防止把
        电话号、日期等普通数字串误当算式。纯函数，无副作用。
        """
        # 中文算符先翻译成 ASCII，与 calculator.py 的归一表保持同一约定，
        # 这样「27 乘以 43」在本层就能被识别为算式。
        for zh, en in (("乘以", "*"), ("除以", "/"), ("加上", "+"), ("减去", "-")):
            text = text.replace(zh, en)
        candidates = re.findall(r"[0-9+\-*/%.()\s]+", text)
        # 过滤：必须含数字（纯运算符串不算）、去首尾空白、长度 ≤30——
        # 30 是防误吞阈值：正常心算式远短于此，超长的多半是非算式数字串。
        candidates = [c.strip() for c in candidates
                      if c.strip() and any(ch.isdigit() for ch in c) and len(c.strip()) <= 30]
        if candidates and any(k in text for k in ("计算", "算", "等于", "多少")):
            return max(candidates, key=len)  # 取最长片段：最可能是完整算式
        return None
