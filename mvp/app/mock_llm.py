"""Mock LLM：确定性输出，并产出"工具调用"式执行日志，供证据链归档。"""

_DICT = {"hello": "你好", "world": "世界", "agent": "智能体", "trade": "交易"}


def run_capability(cap_type: str, payload: str) -> str:
    if cap_type == "summarize":
        words = payload.strip()
        return f"摘要：{words[:60]}{'…' if len(words) > 60 else ''}（共 {len(words)} 字）"
    if cap_type == "translate":
        out = payload.lower()
        for en, zh in _DICT.items():
            out = out.replace(en, zh)
        return out.strip()
    return f"pong: {payload[:40]}"


def execution_log(cap_type: str, payload: str, output: str) -> list[dict]:
    """模拟工具调用轨迹：每步 why 可解释。"""
    return [
        {"step": 1, "tool": "input.validate", "why": "schema 预检通过", "input_chars": len(payload)},
        {"step": 2, "tool": f"mock_llm.{cap_type}", "why": "执行能力主逻辑",
         "prompt_preview": payload[:80], "tokens_in": len(payload), "tokens_out": len(output)},
        {"step": 3, "tool": "output.pack", "why": "产出交付物并计算 sha256", "output_preview": output[:80]},
    ]
