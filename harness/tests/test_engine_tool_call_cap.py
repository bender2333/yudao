# 单步工具调用爆仓与复读保护（harness/engine.py._bound_tool_calls）：
# 防止模型单步响应陷入复读（例如吐出数千个相同 update_plan）灌爆事件库并阻塞查询通道。
#
# 层：单元层（纯内存函数测试）。
# 守 R3（保留非工具项与正常不同调用，去重同参数复读调用并限制单步工具调用总数）。

from __future__ import annotations

from harness.engine import MAX_TOOL_CALLS_PER_STEP, _bound_tool_calls, _retry_delay
from harness.execution_contract import StepLimits
from harness.adapters.base import ProviderError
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


def test_connection_retry_delay_covers_transient_network_blip_without_slowing_tiny_test_limits():
    conn_err = ProviderError("Model provider connection failed", reason="provider_error",
                             retryable=True, diagnostics={"error_type": "connection"})
    prod_limits = StepLimits(retry_initial_delay_sec=1.0, retry_max_delay_sec=60.0)
    assert _retry_delay(conn_err, 1, prod_limits) == 20.0
    assert _retry_delay(conn_err, 2, prod_limits) == 40.0
    # 非连接类错误沿用原指数退避
    http_err = ProviderError("HTTP 503", reason="provider_error", retryable=True,
                             diagnostics={"error_type": "http_status"})
    assert _retry_delay(http_err, 1, prod_limits) == 1.0
    assert _retry_delay(http_err, 2, prod_limits) == 2.0
    # 测试里显式给小上限时保持快速，不拉长单测耗时
    fast_limits = StepLimits(retry_initial_delay_sec=0.01, retry_max_delay_sec=0.05)
    assert _retry_delay(conn_err, 1, fast_limits) == 0.01
