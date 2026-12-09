# 单步工具调用爆仓与复读保护（harness/engine.py._bound_tool_calls）：
# 防止模型单步响应陷入复读（例如吐出数千个相同 update_plan）灌爆事件库并阻塞查询通道。
#
# 层：单元层（纯内存函数测试）。
# 守 R3（保留非工具项与正常不同调用，去重同参数复读调用并限制单步工具调用总数）。

from __future__ import annotations

from harness.engine import MAX_TOOL_CALLS_PER_STEP, _bound_tool_calls
from harness.providers.call import ModelResponse


def _call(idx: int, name: str, args: str) -> dict[str, str]:
    return {"id": f"fc-{idx}", "type": "function_call", "call_id": f"c-{idx}", "name": name, "arguments": args}


def test_bound_tool_calls_collapses_identical_repeated_calls_and_preserves_messages():
    msg = {"id": "m-1", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "hi"}]}
    calls = [_call(i, "update_plan", '{"plan": [{"content": "same", "status": "in_progress"}]}') for i in range(500)]
    resp = ModelResponse(output=[msg, *calls])
    bounded = _bound_tool_calls(resp)
    assert len(bounded.output) == 2
    assert bounded.output[0] == msg
    assert bounded.output[1]["id"] == "fc-0"


def test_bound_tool_calls_caps_distinct_calls_per_step():
    calls = [_call(i, "read_file", f'{{"path": "f{i}.py"}}') for i in range(MAX_TOOL_CALLS_PER_STEP + 20)]
    resp = ModelResponse(output=calls)
    bounded = _bound_tool_calls(resp)
    assert len(bounded.output) == MAX_TOOL_CALLS_PER_STEP
    assert [item["id"] for item in bounded.output] == [f"fc-{i}" for i in range(MAX_TOOL_CALLS_PER_STEP)]
