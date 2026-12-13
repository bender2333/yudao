import json
from dataclasses import asdict

from harness.adapters.fake import FakeAdapter
from harness.assembly import TARGET_KEYS, ContextAssembly, StepFrame, model_limits
from harness.watched_outputs import has_new_work
from harness.definitions import DEFINITIONS
from harness.models import ArtifactRef, DepartmentPrompt, EventType, RunProjection, hash_bytes
from harness.projection import apply_event
from harness.proposals import product_spec
from harness.runtime import LoopSystem
from harness.tests.helpers import compacted_runner as _runner, list_files_turn
from harness.tightening import WATCHED_OUTPUTS


def _rebuild_recorded_steps(system, run_id):
    # 按记录下来的事件逐步重新装配：每个请求与它之前的事件重建的结果一致，每次压缩的检查点与重建的请求加上
    # 记录下来的回答生成的检查点一致
    def artifact(ref):
        return json.loads(system.artifacts.get_for_run(run_id, ArtifactRef(**ref)))

    events = system.store.list_events(run_id)
    assembly = ContextAssembly(system.artifacts, system.store, tightening=WATCHED_OUTPUTS)
    projection = RunProjection()
    frames, steps, outputs = {}, {}, {}
    counts = {"work": 0, "compaction": 0, "recorded": 0}
    for index, event in enumerate(events):
        payload = event.payload
        if event.type == EventType.DEPARTMENT_ACTIVATED:
            # bare run 的部门 Prompt 是内置默认 Prompt（版本 0），run 内没有副本
            text = DEFINITIONS.role(event.department).prompt
            prompt = DepartmentPrompt(
                department=event.department, version=0, text=text,
                prompt_ref=ArtifactRef(kind="department_prompt",
                                       content_hash=hash_bytes(text.encode("utf-8")), path=""),
                created_event_id="")
            frames[payload["activation_id"]] = StepFrame(
                department=event.department, session_id=event.session_id, activation_id=payload["activation_id"],
                prompt=prompt,
                effective_contract_hash=payload["effective_contract_hash"],
                input_version=payload["input_version"],
                definitions=DEFINITIONS,
            )
        elif event.type == EventType.CONTEXT_ASSEMBLED:
            before = events[:index]
            limits = model_limits(payload["context_window"], payload["configured_max_output_tokens"])
            pinned = assembly.pin(projection, frames[payload["activation_id"]], limits,
                                  step_id=payload["step_id"], events=before, snapshot_hash=payload["snapshot_hash"],
                                  call_target={key: payload.get(key) for key in TARGET_KEYS})
            step = assembly.request(pinned, assembly.department_history(before, event.department))
            assert step.payload == artifact(payload["request_ref"])
            assert step.parts == artifact(payload["parts_ref"])
            assert step.context.manifest.digest == event.context_digest
            assert (step.input_token_estimate, step.output_reserve_tokens, step.admitted) == (
                payload["input_token_estimate"], payload["output_reserve_tokens"], payload["admitted"])
            steps[(payload["activation_id"], payload["step_id"])] = step
            counts[step.context.manifest.purpose] += 1
        elif event.type == EventType.MODEL_MESSAGE:
            outputs.setdefault((payload["activation_id"], payload["step_id"]), []).append(artifact(payload["message_ref"]))
        elif event.type == EventType.COMPACTION_RECORDED:
            key = (payload["activation_id"], payload["step_id"])
            result = assembly.finish_compaction(steps[key], outputs[key])
            assert asdict(result.checkpoint) == payload["checkpoint"]
            assert asdict(result.plan) == artifact(payload["plan_ref"])
            assert result.previous_compaction_event_id == payload["previous_compaction_event_id"]
            counts["recorded"] += 1
        apply_event(projection, event)
    return counts

def test_each_recorded_request_is_rebuilt_from_the_events_before_it(tmp_path):
    system = LoopSystem.for_testing(tmp_path, FakeAdapter([list_files_turn, product_spec()]))
    run_id = system.create_run("echo")
    system.activate_once(run_id)
    assert _rebuild_recorded_steps(system, run_id) == {"work": 2, "compaction": 0, "recorded": 0}

def test_compaction_requests_and_checkpoints_are_rebuilt_from_recorded_events(tmp_path):
    system, _, run_id, _ = _runner(tmp_path)
    # 产品要求已接纳：工程按关注的成果开始一轮工作（工单 #556）
    assert has_new_work(system.activate_once(run_id), "engineering")
    counts = _rebuild_recorded_steps(system, run_id)
    assert counts["compaction"] == counts["recorded"] > 1 and counts["work"] > 1


def test_ask_branch_and_main_session_isolate_compaction_checkpoints(tmp_path):
    # 守 R3（并发询问分支与主线压缩隔离）：
    # 1. 主线会话不复用询问分支写下的检查点；
    # 2. 询问分支遇到与自身过滤后 replay_history 摘要不兼容的主线检查点时安全回退，不抛 CompactionError。
    from harness.assembly import PinnedStep, model_limits
    from harness.kernel_events import Event

    system = LoopSystem.for_testing(tmp_path, FakeAdapter([product_spec()]))
    run_id = system.create_run("echo")
    assembly = ContextAssembly(system.artifacts, system.store, tightening=WATCHED_OUTPUTS)
    summary_text = "compact summary"
    summary_ref = system.artifacts.put(run_id, "compaction_summary", summary_text.encode("utf-8"))
    prompt_text = DEFINITIONS.role("engineering").prompt
    prompt = DepartmentPrompt(
        department="engineering", version=0, text=prompt_text,
        prompt_ref=ArtifactRef(kind="department_prompt", content_hash=hash_bytes(prompt_text.encode("utf-8")), path=""),
        created_event_id="",
    )

    def _ev(eid: str, sv: int, etype: EventType, ses: str, payload: dict) -> Event:
        return Event(
            event_id=eid, run_id=run_id, type=etype, role=None, parent_event_id=None,
            state_before="running", state_after="running", payload=payload, artifact_hashes=[],
            session_id=ses, provider=None, model=None, context_digest=None, stop_reason=None,
            error=None, created_at="2026-12-09T00:00:00Z", position=sv, stream=f"run:{run_id}",
            stream_version=sv, project_id=None, work_item_id=None, department="engineering",
        )

    ask_ev = _ev("evt_ask", 10, EventType.ASK_STARTED, "ses_qua", {"branch_session_id": "ses_branch_1"})
    main_comp_ev = _ev("evt_main_comp", 5, EventType.COMPACTION_RECORDED, "ses_main", {})
    branch_comp_ev = _ev("evt_branch_comp", 15, EventType.COMPACTION_RECORDED, "ses_branch_1", {})
    events = [main_comp_ev, ask_ev, branch_comp_ev]

    def _comp_record(source_event_id: str, covered_digest: str) -> dict:
        return {
            "run_id": run_id, "department": "engineering",
            "effective_contract_hash": "c1", "input_version": 1,
            "prompt_version": 0, "prompt_hash": prompt.prompt_ref.content_hash,
            "source_event_id": source_event_id,
            "summary_ref": asdict(summary_ref),
            "checkpoint": {
                "summary": summary_text, "covered_through_event_id": "evt_1",
                "covered_digest": covered_digest, "partial_event_id": None,
                "partial_offset": 0, "boundary": True,
            },
        }

    proj = RunProjection(
        run_id=run_id,
        compactions=[
            _comp_record("evt_main_comp", "sha256:mismatch"),
            _comp_record("evt_branch_comp", "sha256:branch"),
        ],
    )
    limits = model_limits(100_000, 4096)
    # 主线必须跳过 evt_branch_comp，选中 evt_main_comp
    main_frame = StepFrame(department="engineering", session_id="ses_main", activation_id="act_m",
                           prompt=prompt, effective_contract_hash="c1", input_version=1, definitions=DEFINITIONS)
    pinned_main = PinnedStep(proj, main_frame, limits, 1, [], events, "snap", ("text",), None)  # type: ignore[arg-type]
    ckpt_m, eid_m = assembly._checkpoint(pinned_main)
    assert ckpt_m is not None and eid_m == "evt_main_comp"

    # 新分支 ses_branch_2：跳过兄弟分支 evt_branch_comp，遇到不兼容主线检查点 evt_main_comp 时安全回退为 None
    ask2_ev = _ev("evt_ask2", 20, EventType.ASK_STARTED, "ses_qua", {"branch_session_id": "ses_branch_2"})
    branch_frame = StepFrame(department="engineering", session_id="ses_branch_2", activation_id="act_b2",
                             prompt=prompt, effective_contract_hash="c1", input_version=1, definitions=DEFINITIONS)
    pinned_branch = PinnedStep(proj, branch_frame, limits, 1, [], [*events, ask2_ev], "snap", ("text",), None)  # type: ignore[arg-type]
    branch_history = [{"event_id": "evt_1", "seq": 1, "activation_id": "act_m", "step_id": 1,
                       "item": {"role": "user", "content": "hi"}, "item_digest": "sha256:other"}]
    ckpt_b, eid_b = assembly._checkpoint(pinned_branch, branch_history)
    assert ckpt_b is None and eid_b is None
