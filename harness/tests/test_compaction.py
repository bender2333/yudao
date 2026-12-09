import json
from copy import deepcopy
from dataclasses import asdict, replace

import pytest

from harness.compaction import (
    CompactionCheckpoint,
    CompactionError,
    clear_old_tool_results,
    finish_compaction,
    plan_compaction,
    visible_history,
)
from harness.models import canonical_hash, estimate_tokens, json_dumps


PINNED = [{"role": "developer", "content": "[intend]\nKeep the original request.\n[current_work]\nInspect the evidence."}]
TOOLS = [{"type": "function", "name": "read_file", "parameters": {"type": "object"}}]


def _record(index, item, *, step=None, activation="engineering-activation"):
    return {"event_id": f"event-{index}", "seq": index, "activation_id": activation,
            "step_id": index if step is None else step, "item": item, "item_digest": canonical_hash(item)}


def _history(count=12, width=1800):
    return [_record(index, {"id": f"msg-{index}", "type": "message", "role": "assistant",
                           "content": [{"type": "output_text", "text": f"Evidence {index}: " + "x" * width}]})
            for index in range(1, count + 1)]


def _output(text="Decisions: inspect evidence. Pending: finish the required checks."):
    return [{"id": "summary", "type": "message", "role": "assistant", "status": "completed",
             "content": [{"type": "output_text", "text": text}]}]


def _complete_until_work_fits(records, *, window=4000, pinned=PINNED, checkpoint=None):
    plans = []
    for _ in range(64):
        plan = plan_compaction(records, checkpoint, window, pinned, TOOLS)
        if plan is None:
            return plans, checkpoint
        plans.append(plan)
        checkpoint = finish_compaction(plan, _output())
    raise AssertionError("compaction did not make bounded progress")


def test_below_threshold_keeps_all_history_and_does_not_call_for_a_summary():
    records = _history(2, 100)
    original = deepcopy(records)
    assert plan_compaction(records, None, 4000, PINNED, TOOLS) is None
    shown = visible_history(records)
    assert shown == [record["item"] for record in records]
    shown[0]["content"][0]["text"] = "mutated display"
    assert records == original


def test_compaction_reserves_response_room_and_retains_recent_complete_steps():
    records = _history()
    original = deepcopy(records)
    plans, checkpoint = _complete_until_work_fits(records)
    assert plans and checkpoint.boundary
    shown = visible_history(records, checkpoint)
    assert shown[0]["content"].startswith("[department_memory]\n")
    assert shown[-1] == records[-1]["item"]
    assert records == original
    for plan in plans:
        assert plan.input_items[1] == PINNED[0]
        assert plan.input_token_estimate <= 3400
        assert plan.summary_token_limit == 400
        # Without a declared model limit the summary request gets the whole remaining window.
        assert plan.max_output_tokens == 4000 - plan.input_token_estimate >= 600
        assert plan.input_token_estimate + plan.max_output_tokens <= 4000
    assert estimate_tokens(json_dumps({"input": [*PINNED, *shown], "tools": TOOLS})) <= 3400


def test_summary_source_fragments_match_exact_original_bytes_and_hashes():
    records = _history()
    plans, checkpoint = _complete_until_work_fits(records)
    pieces = {}
    for plan in plans:
        material = json.loads(plan.input_items[-1]["content"])
        assert len(material["source_fragments"]) == len(plan.source_refs)
        for fragment, reference in zip(material["source_fragments"], plan.source_refs):
            record = next(record for record in records if record["event_id"] == reference["event_id"])
            source = json_dumps(record["item"])
            assert reference["item_digest"] == canonical_hash(record["item"])
            assert reference["material_digest"] == canonical_hash(record["item"])
            assert reference["total_chars"] == len(source)
            assert fragment["text"] == source[reference["start_offset"]:reference["end_offset"]]
            assert reference["text_digest"] == canonical_hash(fragment["text"])
            pieces.setdefault(reference["event_id"], []).append(fragment)
    last = next(index for index, record in enumerate(records) if record["event_id"] == checkpoint.covered_through_event_id)
    for record in records[:last + 1]:
        fragments = pieces[record["event_id"]]
        assert fragments[0]["start_offset"] == 0
        assert all(left["end_offset"] == right["start_offset"] for left, right in zip(fragments, fragments[1:]))
        assert "".join(fragment["text"] for fragment in fragments) == json_dumps(record["item"])


def test_oversized_tool_result_is_summarized_in_contiguous_chunks_without_cutting_the_work_view():
    call = {"id": "call-item", "type": "function_call", "name": "read_file", "call_id": "call-1", "arguments": '{}'}
    result = {"type": "function_call_output", "call_id": "call-1", "output": "BEGIN-" + "z" * 45000 + "-END"}
    records = [_record(1, call, step=1), _record(2, result, step=1), *_history(1, 300)]
    records[-1] = _record(3, records[-1]["item"], step=2)
    plans, checkpoint = _complete_until_work_fits(records)
    assert len(plans) >= 1
    assert checkpoint.boundary
    assert visible_history(records, checkpoint)[-1] == records[-1]["item"]
    # 工具输出保持原始字节：超大结果按窗口预算分片，连续且拼合后与原始事件一致（不再截断）
    MAX_FRAGMENT_CHARS = 14000  # 4000-token 窗口下单个分片的经验上限
    source = json_dumps(records[1]["item"])
    fragments = [part for plan in plans
                 for part in json.loads(plan.input_items[-1]["content"])["source_fragments"]
                 if part["event_id"] == "event-2"]
    assert fragments
    assert fragments[0]["start_offset"] == 0
    assert all(left["end_offset"] == right["start_offset"] for left, right in zip(fragments, fragments[1:]))
    assert "".join(part["text"] for part in fragments) == source
    for part in fragments:
        assert 0 < len(part["text"]) <= MAX_FRAGMENT_CHARS


def test_a_long_history_uses_incremental_summary_requests_that_all_fit():
    records = _history(45, 2300)
    plans, checkpoint = _complete_until_work_fits(records)
    assert len(plans) > 5
    for index, plan in enumerate(plans):
        assert plan.input_token_estimate <= 3400
        assert plan.previous_summary_digest == (None if index == 0 else canonical_hash(_output()[0]["content"][0]["text"]))
    assert checkpoint.boundary and records[-1]["item"] in visible_history(records, checkpoint)


def test_checkpoint_reloads_from_json_and_covers_a_stable_prefix_after_appending_history():
    records = _history()
    _, checkpoint = _complete_until_work_fits(records)
    restored = CompactionCheckpoint(**json.loads(json_dumps(asdict(checkpoint))))
    assert visible_history(records, restored) == visible_history(records, checkpoint)
    appended = _record(13, {"role": "user", "content": "A new request from product"}, activation="next-activation", step=0)
    records.append(appended)
    assert visible_history(records, restored)[-1] == appended["item"]


@pytest.mark.parametrize("mutation", ["item", "digest", "order", "duplicate", "foreign_prefix"])
def test_changed_source_history_cannot_reuse_a_checkpoint(mutation):
    records = _history()
    _, checkpoint = _complete_until_work_fits(records)
    altered = deepcopy(records)
    if mutation == "item":
        altered[0]["item"]["content"][0]["text"] = "tampered"
    elif mutation == "digest":
        altered[0]["item_digest"] = "sha256:wrong"
    elif mutation == "order":
        altered[0], altered[1] = altered[1], altered[0]
    elif mutation == "duplicate":
        altered[1]["event_id"] = altered[0]["event_id"]
    else:
        altered[0] = _record(1, {"role": "user", "content": "another department"})
    with pytest.raises(CompactionError):
        visible_history(altered, checkpoint)


def test_partial_offset_cannot_skip_unseen_original_text():
    records = _history(1, 60000)
    plan = plan_compaction(records, None, 4000, PINNED, TOOLS)
    checkpoint = finish_compaction(plan, _output())
    assert checkpoint.partial_offset > 0
    with pytest.raises(CompactionError, match="digest"):
        plan_compaction(records, replace(checkpoint, partial_offset=checkpoint.partial_offset + 1), 4000, PINNED, TOOLS)


@pytest.mark.parametrize("pinned, output_limit, message", [
    ([{"role": "developer", "content": "[intend]\n" + "p" * 13300}], None, "insufficient room"),
    (PINNED, 16, "insufficient room"),
])
def test_window_left_below_the_summary_limit_still_fails_before_any_request(pinned, output_limit, message):
    with pytest.raises(CompactionError, match=message):
        plan_compaction(_history(), None, 4000, pinned, TOOLS, output_limit=output_limit)


def test_fixed_intend_and_current_work_cannot_be_compressed_away():
    with pytest.raises(CompactionError, match="Pinned"):
        plan_compaction(_history(), None, 4000, [{"role": "developer", "content": "x" * 16000}], TOOLS)


def test_no_history_to_summarize_cannot_trigger_an_infinite_summary_loop():
    records = _history(1, 7000)
    _, checkpoint = _complete_until_work_fits(records, window=1600)
    assert checkpoint.covered_through_event_id == records[-1]["event_id"]
    with pytest.raises(CompactionError):
        plan_compaction(records, replace(checkpoint, summary="x" * 7000), 1600, PINNED, TOOLS)


@pytest.mark.parametrize("output", [
    [{"type": "function_call", "name": "submit_delivery", "arguments": "{}"}],
    [{"type": "message", "role": "assistant", "content": [{"type": "refusal", "refusal": "No"}]}],
])
def test_malformed_summary_response_is_rejected_without_committing_a_checkpoint(output):
    plan = plan_compaction(_history(), None, 4000, PINNED, TOOLS)
    with pytest.raises(CompactionError):
        finish_compaction(plan, output)
    assert plan.next_checkpoint.summary == ""


@pytest.mark.parametrize("output", [[], _output(""), _output("x" * 1700),
    [{"type": "message", "role": "assistant", "status": "incomplete", "content": []}],
])
def test_empty_or_oversized_summary_returns_none_instead_of_failing(output):
    plan = plan_compaction(_history(), None, 4000, PINNED, TOOLS)
    assert finish_compaction(plan, output) is None
    assert plan.next_checkpoint.summary == ""


@pytest.mark.parametrize("items", [
    [{"type": "function_call", "call_id": "unfinished", "name": "read_file", "arguments": "{}"}],
    [{"type": "function_call_output", "call_id": "orphan", "output": "result"}],
])
def test_unpaired_tool_history_has_no_valid_compaction_boundary(items):
    with pytest.raises(CompactionError, match="tool"):
        plan_compaction([_record(index, item, step=1) for index, item in enumerate(items, 1)], None, 4000, PINNED, TOOLS)


def test_summary_is_taken_from_visible_text_only_reasoning_ignored():
    """只有可见文本成为摘要；reasoning 类型的输出被忽略。"""
    plan = plan_compaction(_history(), None, 4000, PINNED, TOOLS)
    # reasoning 输出不包含 output_text，不会成为摘要
    reasoning_only = [{"id": "reason", "type": "reasoning", "summary": [{"type": "summary_text", "text": "thinking"}],
                       "encrypted_content": "opaque", "content": None}]
    assert finish_compaction(plan, reasoning_only) is None
    # reasoning + 有效文本：只有文本部分成为摘要
    mixed = [{"type": "reasoning", "content": None, "encrypted_content": "opaque"},
             *_output("Decisions: inspect evidence. Pending: finish checks.")]
    checkpoint = finish_compaction(plan, mixed)
    assert checkpoint is not None
    assert checkpoint.summary == "Decisions: inspect evidence. Pending: finish checks."
    assert "opaque" not in checkpoint.summary
    assert "thinking" not in checkpoint.summary


def _local_tokens(records, pinned=PINNED, tools=TOOLS):
    # 本地估算：固定材料加这段历史的序列化字节数
    return estimate_tokens(json_dumps({"input": [*pinned, *[record["item"] for record in records]], "tools": tools}))


@pytest.mark.parametrize("work_limit, compacts", [(100_000, True), (200_000, False)])
def test_a_million_token_window_compacts_at_the_work_limit(work_limit, compacts):
    """窗口 1,000,000 的模型在工作上限处压缩：用量约 105000 token，上限 100000 时压缩、200000 时不压缩
    （docs/design/model-management.md「预留与阈值」）。"""
    records = _history(52, 8000)
    tokens = _local_tokens(records)
    assert 100_000 < tokens < 200_000
    assert (plan_compaction(records, None, 1_000_000, PINNED, TOOLS,
                            work_limit_tokens=work_limit) is not None) is compacts


# 压缩以后的失败清单（工单 #1405）：摘要放在历史开头，失败清单接在它后面；没有压缩过的会话没有这一段。
# 这一段由调用方从事件生成（harness/failure_list.py），这里核对它在历史里的位置与有无。
FAILURE_SECTION = {"role": "user", "content": '[failure_list]\n{"failures": []}'}


def test_the_failure_list_comes_right_after_the_summary_and_never_without_a_checkpoint():
    # 守 R3（压缩保留失败的尝试）：失败清单接在摘要之后、近期回合之前；没有压缩过的会话不生成这一段，
    # 历史与改动前逐字节相同
    records = _history()
    _, checkpoint = _complete_until_work_fits(records)
    shown = visible_history(records, checkpoint, failure_list=FAILURE_SECTION)
    assert shown[0]["content"].startswith("[department_memory]\n")
    assert shown[1] == FAILURE_SECTION
    assert shown[2:] == visible_history(records, checkpoint)[1:]
    # 没有失败时（调用方交来 None）历史与改动前相同
    assert visible_history(records, checkpoint) == visible_history(records, checkpoint, failure_list=None)
    # 没有压缩过的会话：历史就是各条原文，没有摘要也没有这一段
    plain = visible_history(records)
    assert plain == [record["item"] for record in records]
    assert all(item != FAILURE_SECTION for item in plain)


def test_million_token_window_compaction_reclaims_headroom_instead_of_looping_every_step():
    # 守 R3（1M 窗口 + 100k 工作上限）：压缩后按 threshold//5 与 history_keep_tokens 保留尾部，
    # 一次压缩就释放大块缓冲，后续追加多步不再每步触发压缩。
    records = _history(52, 8000)
    plan = plan_compaction(records, None, 1_048_576, PINNED, TOOLS,
                           output_limit=65_536, work_limit_tokens=100_000,
                           history_keep_tokens=20_000)
    assert plan is not None
    checkpoint = finish_compaction(plan, _output("Compact summary of earlier 40 steps."))
    assert checkpoint is not None and checkpoint.boundary
    shown = visible_history(records, checkpoint)
    after_tokens = estimate_tokens(json_dumps({"input": [*PINNED, *shown], "tools": TOOLS}))
    # 压完后必须明显低于 100k（保留 <= 20k 历史 + 摘要 + pinned）
    assert after_tokens < 35_000
    # 再追加 10 步（约 20k tokens），仍不应立刻再触发压缩
    extended = [*records, *[_record(52 + i, {"id": f"msg-{52 + i}", "type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": "y" * 8000}]})
                            for i in range(1, 11)]]
    assert plan_compaction(extended, checkpoint, 1_048_576, PINNED, TOOLS,
                           output_limit=65_536, work_limit_tokens=100_000,
                           history_keep_tokens=20_000) is None


def test_old_tool_results_are_cleared_before_triggering_llm_compaction():
    # 守 R3（旧工具输出零成本折叠）：超过 tool_result_keep_tokens 的旧工具输出被折叠后，
    # 若节省 >= tool_result_clear_min_tokens 且回落到阈值以下，不发 LLM 压缩请求；原始 records 不变。
    records = []
    for step in range(1, 16):
        call_id = f"call-{step}"
        records.append(_record(step * 2 - 1, {"id": f"c-{step}", "type": "function_call",
                                              "name": "read_file", "call_id": call_id, "arguments": "{}"}, step=step))
        records.append(_record(step * 2, {"type": "function_call_output", "call_id": call_id,
                                          "output": f"step-{step}-" + "A" * 32_000}, step=step))
    original = deepcopy(records)
    assert _local_tokens(records) > 100_000
    # 开启旧工具输出折叠：保留最近 40k，至少省 20k → 折叠后低于 100k，跳过 LLM 压缩
    assert plan_compaction(records, None, 1_048_576, PINNED, TOOLS,
                           output_limit=65_536, work_limit_tokens=100_000,
                           history_keep_tokens=20_000,
                           tool_result_keep_tokens=40_000,
                           tool_result_clear_min_tokens=20_000) is None
    assert records == original
    cleared, saved = clear_old_tool_results([r["item"] for r in records],
                                            keep_tokens=40_000, clear_min_tokens=20_000)
    assert saved >= 20_000
    assert cleared[-1]["output"].startswith("step-15-")
    assert cleared[1]["output"].startswith("[cleared older tool output;")


