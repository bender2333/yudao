# 质检的放行等发给产品的输入处理完（工单 #561，部门指导 docs/design/department-guidance.md「放行怎么等」、docs/design/department-guidance.md「处理结果与来源」「处理完只有一个说法」、
# docs/design/department-guidance.md「必验反例」）。等待留在步骤驱动的安全节点上：不返回模型、不写事件、不占步数，重启以后没有处置的工具调用重新执行。
# 这些用例只经命令、事件流与查询检查做成了什么（测试分层 docs/design/test-pyramid.md「测试按三环留」）：等待不写事件、不占步数、
# 工具调用先有许可、边界（取消与运行时间）照常生效守 R1；放行等到输入处理完、修订 PRD 以后拒绝并通知、
# 缺陷记录不等守 R3。

from __future__ import annotations

import json
import time
from dataclasses import asdict

from harness.adapters.base import ProviderError
from harness.adapters.fake import FakeAdapter, FakeTurn, prompt_part
from harness.event_store import run_stream
from harness.models import EventType, json_dumps
from harness.projection import saved_decisions
from harness.proposals import (
    answer_turn, ask_turn, delivery_turn, judgement_turn, product_decision, product_spec, product_spec_turn,
    review_turn,
)
from harness.providers.call import ModelStreamEvent
from harness.runtime import LoopSystem
from harness.tests.helpers import quality_turns
from harness.write_path import NewEvent

CHANGE_RECORD = {
    "changed": ["Print the argument in uppercase"],
    "retained": ["Accept one command-line argument"],
    "retired": ["Preserve original letter casing"],
    "rationale": "The user asked for uppercase output.",
}
UNAVAILABLE = "Missing configuration: provider credential"


def _events(system: LoopSystem, run_id: str):
    return system.store.list_events(run_id)


def _position(system: LoopSystem, run_id: str, predicate) -> int:
    return next(event.position for event in _events(system, run_id) if predicate(event))


def _quality_events(system: LoopSystem, run_id: str, kind: str):
    return [event for event in _events(system, run_id)
            if event.type == kind and event.department == "quality"]


def _quality_reviews(system: LoopSystem, run_id: str, kind: str):
    # 质检提交的结论（kind 是 PROPOSAL_SUBMITTED 或 PROPOSAL_REJECTED 时按成果种类过滤：
    # 独立判断的提交也走提案路径，结论的核对只看 qa_review，工单 #358）
    return [event for event in _quality_events(system, run_id, kind)
            if event.type != kind or (event.payload or {}).get("kind") == "qa_review"]


def _observe_release_wait(monkeypatch, holder, run_id):
    # 同步在执行路径的真实安全节点上；run_check 后还有基线检查，不能拿它代替 submit_review 等待。
    from harness.engine import StepDriver

    begin_tool = StepDriver._begin_tool
    wait_at_node = StepDriver._wait

    def observe_permission(self, request, call):
        permission, facts = begin_tool(self, request, call)
        if (self.scope.run_id == run_id and call.get("name") == "submit_review"
                and permission.wait_for_input):
            holder["pending_release_call"] = call.get("id")
        return permission, facts

    async def observe_wait(self, seconds):
        if self.scope.run_id == run_id and holder.get("pending_release_call") is not None:
            holder.pop("pending_release_call")
            holder["release_attempted"] = True
            events = self._writes.read(self._stream).events()
            holder["release_wait_position"] = events[-1].position if events else 0
            on_wait = holder.pop("on_release_wait", None)
            if on_wait is not None:
                on_wait()
        return await wait_at_node(self, seconds)

    monkeypatch.setattr(StepDriver, "_begin_tool", observe_permission)
    monkeypatch.setattr(StepDriver, "_wait", observe_wait)


def _wait_for_the_release_attempt(holder, run_id):
    # 产品继续工作前，等待质检确实在等待用户输入处理完再提交放行。
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if holder.get("release_attempted"):
            return
        yield ModelStreamEvent(kind="stream_event", id="evt-wait")
    raise AssertionError("质检没有进入等待用户输入的 submit_review 安全节点")


def _wait_for_the_defect_record(holder, run_id):
    # 产品这一轮等质检把缺陷记录提交出去以后再结束：缺陷记录不等输入处理完
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if any(event.type == EventType.TOOL_CALLED and event.department == "quality"
               and (event.payload or {}).get("name") == "submit_review"
               for event in _events(holder["system"], run_id)):
            holder["defect_submitted"] = True
            return
        yield ModelStreamEvent(kind="stream_event", id="evt-wait")


def _rejections_without_a_delivery(system: LoopSystem, run_id: str):
    # 放行被裁决的那一次拒绝：理由写的是当时没有有效的交付。产品改了有效合同（PRD 新版本或产品决定）以后，
    # 旧交付随之失效，放行按此刻的合同重新判，被拒绝一次（部门指导 docs/design/department-guidance.md「放行怎么等」第 2 点）。
    # 预测性探索的一轮另有它自己的理由（"this work has no delivery to review"），不算在这里
    return [event for event in _quality_events(system, run_id, EventType.PROPOSAL_REJECTED)
            if ((event.payload or {}).get("errors") or [{}])[0].get("message") == "no active DeliverySpec"]


def _wait_for_the_release_rejection(holder, run_id):
    # 工程等质检的旧交付放行因当前 PRD 已变化而被拒绝；重复判断的拒绝不等价于这条因果。
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        stale_review = any(
            event.type == EventType.PROPOSAL_REJECTED and event.department == "quality"
            and (event.payload or {}).get("kind") == "qa_review"
            and any(error.get("field") == "basis_delivery_spec_hash"
                    or error.get("message") == "no active DeliverySpec"
                    for error in (event.payload or {}).get("errors", []))
            for event in _events(holder["system"], run_id)
        )
        if stale_review:
            holder["release_rejected"] = True
            return
        yield ModelStreamEvent(kind="stream_event", id="evt-wait")
    raise AssertionError("旧交付放行没有因新 ProductSpec 失效而被拒绝")


def test_a_release_is_rejected_after_the_product_revises_the_prd(tmp_path, monkeypatch):
    # 验收第 1 条（3）：产品修订了 PRD，放行因交付依据的是旧版本被拒绝；质检下一步看到新版本的通知。
    # 放行与产品这一轮谁先结束不由调度决定（工单 #1441）：放行等待的结束在旧交付失效那一刻，
    # 产品这一轮的轮结束事件写在它自己的事务里，先后随调度变化；用例按因果判据查（见下面的注释）
    holder: dict[str, object] = {}
    seen: dict[str, str | None] = {}

    def revise_the_prd(request):
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        return product_spec_turn(
            requirements=["print the given argument in uppercase"],
            acceptance=["running the program with a word prints that word in uppercase"],
            change_record=CHANGE_RECORD,
        )(request)

    quality_round = quality_turns("release", "checks passed on the current delivery")[0]

    def observe_the_notification(request):
        seen["notification"] = prompt_part(request, "work_notification")
        return quality_round(request)

    adapter = FakeAdapter({
        "product": [product_spec(), revise_the_prd],
        "engineering": [delivery_turn(), delivery_turn()],
        "quality": [judgement_turn(),
                    review_turn("release", "checks passed on the current delivery"),
                    observe_the_notification]
                   + quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo", max_cycles=16)
    _observe_release_wait(monkeypatch, holder, run_id)
    system.activate_once(run_id)
    system.activate_once(run_id)
    old_delivery = system.project(run_id).delivery_spec.content_hash
    system.add_guidance(run_id, "product", "请把输出改为大写并更新验收。")
    projection = system.run_until_stop(run_id)

    assert holder.get("release_attempted")
    events = _events(system, run_id)
    # PRD 修订了一次，新版本被接纳：合同按它重算，旧交付随之不再有效。
    # 放行的拒绝与产品这一轮的轮结束事件谁先谁后随调度变化（放行的等待在旧交付失效那一刻就结束了：
    # 没有可以放行的交付时收紧检查不等，见 harness/tightening.py 的 tool），轮结束写在产品自己的事务里。
    # 所以这里认的是因果：新版本被接纳 -> 交付失效 -> 放行被拒绝，不拿轮结束事件的位置当判据
    # （测试分层 docs/design/test-pyramid.md「测试的写法」第 7 条）
    revisions = [event for event in events if event.type == EventType.SPEC_ACCEPTED]
    assert [event.payload["revision"] for event in revisions] == [1, 2], \
        [event.payload.get("revision") for event in revisions]
    rejected = _quality_events(system, run_id, EventType.PROPOSAL_REJECTED)
    stale_reviews = [event for event in rejected
                     if (event.payload or {}).get("kind") == "qa_review"
                     and any(error.get("field") == "basis_delivery_spec_hash"
                             or error.get("message") == "no active DeliverySpec"
                             for error in (event.payload or {}).get("errors", []))]
    assert len(stale_reviews) == 1, [((event.payload or {}).get("kind", "missing-kind"),
                                      (event.payload or {}).get("errors")) for event in rejected]
    [stale_review] = stale_reviews
    assert stale_review.position > revisions[-1].position, \
        "旧交付的放行拒绝须发生在新 ProductSpec 接纳以后"
    assert any(old_delivery in str(error.get("message", ""))
               for error in (stale_review.payload or {}).get("errors", [])) or \
        (stale_review.payload or {}).get("errors", [{}])[0].get("field") == "delivery_spec"
    old_delivery_releases = [event for event in _quality_events(system, run_id, EventType.QA_SUBMITTED)
                             if (event.payload or {}).get("delivery_spec_hash") == old_delivery
                             and (event.payload or {}).get("verdict") == "release"
                             and event.position > revisions[-1].position]
    assert old_delivery_releases == []
    # 质检下一步看到 PRD 新版本的通知：修订号与改动（新的交付可能同时到达，也一并通知）
    notification = json.loads(seen["notification"])
    revised = [item for item in notification if item["kind"] == "product_spec_revised"]
    assert len(revised) == 1
    assert revised[0]["revision"] == 2
    # 新交付到达以后照常核验并放行
    assert projection.status == "done", projection.error
    assert projection.last_review.verdict == "release"


def test_the_wait_writes_no_events_and_takes_no_model_steps(tmp_path, monkeypatch):
    # 验收第 3 条：等待期间质检的会话不写事件、不多用模型步数（产品自己那一轮的事件除外）；
    # 醒来以后才写下这一次调用的结果
    holder: dict[str, object] = {}

    def process_the_input(request):
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        return FakeTurn(transcript="输出保持小写，产品要求不变。")

    adapter = FakeAdapter({
        "product": [product_spec(), process_the_input],
        "engineering": [delivery_turn()],
        "quality": quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo")
    _observe_release_wait(monkeypatch, holder, run_id)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请确认输出保持小写，产品要求不变。")
    projection = system.run_until_stop(run_id)
    assert projection.status == "done"

    events = _events(system, run_id)
    checks = [event.position for event in events
              if event.type == EventType.TOOL_CALLED and event.department == "quality"
              and (event.payload or {}).get("name") == "run_check"]
    # 放行的调用排在放行检查之后：判断的检查先写，放行的检查是第二次（工单 #358）
    assert len(checks) == 2
    assert holder.get("release_attempted")
    release_wait_position = holder["release_wait_position"]
    product_end = max(event.position for event in events
                      if event.type == EventType.ACTIVATION_FINISHED and event.department == "product")
    assert checks[-1] <= release_wait_position < product_end
    during = [event for event in events if release_wait_position < event.position < product_end]
    # 等待期间质检没有任何事件：没有 tool_started、tool_called，也没有新的模型请求
    # （独立判断与它的检查都写在放行的检查以前，工单 #358）
    quality_events = [event for event in during if event.department == "quality"]
    assert quality_events == [], [(event.type, event.position, event.payload) for event in quality_events]
    steps_before = len([event for event in events
                        if event.type == EventType.MODEL_REQUESTED and event.department == "quality"
                        and event.position < release_wait_position])
    steps_during = len([event for event in events
                        if event.type == EventType.MODEL_REQUESTED and event.department == "quality"
                        and event.position < product_end])
    assert steps_before == steps_during
    # 醒来以后才写工具开始与结果
    after = [event.type for event in events
             if event.position > product_end and event.department == "quality"]
    assert after[:2] == [EventType.TOOL_STARTED, EventType.TOOL_CALLED]


def test_cancel_while_the_release_waits_cancels_the_item_without_a_release(tmp_path, monkeypatch):
    # 验收第 2 条：等待期间取消，事项取消、没有放行
    holder: dict[str, object] = {}

    def cancel_during_the_wait(request):
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        holder["system"].cancel(request.run_id)
        return FakeTurn(transcript="取消以后这段回复不改变任何结果。")

    adapter = FakeAdapter({
        "product": [product_spec(), cancel_during_the_wait],
        "engineering": [delivery_turn()],
        "quality": quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo")
    _observe_release_wait(monkeypatch, holder, run_id)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请确认输出保持小写，产品要求不变。")
    projection = system.run_until_stop(run_id)

    assert holder.get("release_attempted")
    assert projection.status == "failed"
    assert projection.stop_reason == "cancelled"
    # 没有放行，也没有提交放行的记录
    assert projection.last_review is None
    assert _quality_reviews(system, run_id, EventType.PROPOSAL_SUBMITTED) == []


def test_running_out_of_time_while_the_release_waits_ends_the_run(tmp_path, monkeypatch):
    # 验收第 2 条：运行时间用完在等待期间照常生效，事项以 time_limit 结束，没有放行。
    # 在观察器确认提交放行已进入安全节点等待时，把剩余预算设为 50 毫秒；
    # 安全节点仍通过真实运行时钟和原有停止判断结束事项，不依赖准备阶段耗时。
    holder: dict[str, object] = {}
    limit = 60

    def keep_the_round_open(request):
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        # 放行的调用已经排在检查之后，马上要在安全节点上等这一轮结束：把已用的运行时间设到只差 left_ms，
        # 剩下的这一段由这一轮与等待一起用掉。已用时间读最小投影、当前这一段由驱动记（S1e 工单 #1015），
        # 因此这里设的是驱动记的「投影还没有结算的那几段」：投影里的已结算量加上它就是已用的运行时间
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if holder["system"].project(request.run_id).status in {"done", "paused", "failed"}:
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        return FakeTurn(transcript="这一轮被运行时间用完了。")

    adapter = FakeAdapter({
        "product": [product_spec(), keep_the_round_open],
        "engineering": [delivery_turn()],
        "quality": quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo", run_time_limit_sec=limit)
    _observe_release_wait(monkeypatch, holder, run_id)
    holder["on_release_wait"] = lambda: system.orchestrator._run_segment_ms.__setitem__(
        run_id, limit * 1000 - 50)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请确认输出保持小写，产品要求不变。")
    projection = system.run_until_stop(run_id)

    assert holder.get("release_attempted")
    assert projection.status == "failed"
    assert projection.stop_reason == "time_limit"
    assert projection.last_review is None
    assert _quality_reviews(system, run_id, EventType.PROPOSAL_SUBMITTED) == []
    # 运行时间是在放行等着的安全节点上用完了：这次提交放行的调用被停下、没有执行
    # （引擎在安全节点上停止时跳过没开始的调用，理由写明是这次激活不能再开始工具）
    [skipped] = [event for event in _quality_events(system, run_id, EventType.TOOL_SKIPPED)
                 if (event.payload or {}).get("name") == "submit_review"]
    assert skipped.payload["error"] == (
        "Not executed because the current activation can no longer start tools."), \
        "放行不是在安全节点上被停下的"


def test_a_model_unavailable_stops_the_wait_without_a_release(tmp_path, monkeypatch):
    # 验收第 2 条：等待期间产品那一轮遇到模型不可用，写出阻塞整个事项的决定请求，
    # 质检的等待停下、没有放行（工单 #561 第三次分诊第 2 条，参照工单 #856 的用例）。
    # 等待用的安全节点与等待模型服务重试是同一个，停止判断读阻塞整个事项的决定请求
    # （部门指导 docs/design/department-guidance.md「放行怎么等」第 1 点）；步数上限不在等待期间判，因为等待不调用模型
    holder: dict[str, object] = {}

    def model_unavailable_while_the_release_waits(request):
        # 等质检的放行确实走进等待，这一轮再遇到模型不可用：决定请求写出时放行正在等
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        raise ProviderError(UNAVAILABLE, reason="provider_unavailable")

    adapter = FakeAdapter({
        "product": [product_spec(), model_unavailable_while_the_release_waits],
        "engineering": [delivery_turn()],
        "quality": quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo", max_cycles=16)
    _observe_release_wait(monkeypatch, holder, run_id)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请确认输出保持小写，产品要求不变。")
    projection = system.run_until_stop(run_id)

    assert holder.get("release_attempted")
    # 产品那一轮写出了阻塞整个事项的决定请求：范围是整个事项，部门的模型不可用
    _position, decisions = saved_decisions(system.store, statuses=("open",))
    assert len(decisions) == 1, [decision.decision_id for decision in decisions]
    [decision] = decisions
    assert (decision.request["kind"], decision.request["blocks"]) == ("model_unavailable", "run")
    assert decision.request["department"] == "product"
    # 等待停下：放行没有裁决、没有放行，事项也没有以取消或运行时间用完结束
    assert projection.status == "running", projection.stop_reason
    assert projection.last_review is None
    assert _quality_reviews(system, run_id, EventType.PROPOSAL_SUBMITTED) == []


def test_a_defect_record_does_not_wait_for_the_product_input(tmp_path):
    # 验收第 5 条：质检提交缺陷记录不等，输入没处理完时也能提交
    holder: dict[str, object] = {}

    def process_the_input(request):
        yield from _wait_for_the_defect_record(holder, request.run_id)
        return FakeTurn(transcript="产品的要求没有因此改变。")

    adapter = FakeAdapter({
        "product": [product_spec(), process_the_input],
        "engineering": [delivery_turn(), delivery_turn()],
        "quality": [judgement_turn(),
                    review_turn("rework_engineering", "the delivery misses the acceptance criterion",
                                defects=[{"severity": "major", "summary": "uppercase output missing"}])]
                   + quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo", max_cycles=16)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请确认输出保持小写，产品要求不变。")
    projection = system.run_until_stop(run_id)

    assert holder.get("defect_submitted")
    product_end = max(event.position for event in _events(system, run_id)
                      if event.type == EventType.ACTIVATION_FINISHED and event.department == "product")
    defect = next(event for event in _events(system, run_id) if event.type == EventType.QA_SUBMITTED)
    # 缺陷记录在产品这一轮结束以前就提交并裁决了
    assert defect.position < product_end
    assert defect.payload["verdict"] == "rework_engineering"
    assert projection.last_review.verdict == "release"


def test_a_release_that_waits_survives_a_restart(tmp_path):
    # 验收第 1 条（4）：放行在等产品这一轮结束的时候进程退出；重启以后这条没有处置的工具调用重新执行，
    # 仍然等到产品处理完，然后照常裁决
    first = LoopSystem.for_testing(tmp_path, FakeAdapter({
        "product": [product_spec()],
        "engineering": [delivery_turn()],
        "quality": [],
    }))
    run_id = first.create_run("build echo")
    first.activate_once(run_id)
    first.activate_once(run_id)
    before = first.project(run_id)
    assert before.delivery_spec is not None
    session_id = before.sessions["quality"].session_id
    # 输入在质检提交放行以前到达：放行要等产品这一轮结束
    first.add_guidance(run_id, "product", "请确认输出保持小写，产品要求不变。")
    # 中断前的状态：质检的模型响应已经保存，这条提交放行的调用既没有 tool_started 也没有结果
    item = {
        "id": "release-wait", "call_id": "release-wait", "type": "function_call",
        "name": "submit_review",
        "arguments": json_dumps({
            "verdict": "release",
            "rationale": "checks passed on the current delivery",
            "checks": {},
            "defects": [],
            "basis_delivery_spec_hash": before.delivery_spec.content_hash,
        }),
    }
    ref = first.artifacts.put(run_id, "model_message", json.dumps(item, ensure_ascii=False),
                              media_type="application/json")
    first.writes.append(run_stream(run_id), NewEvent(
        EventType.MODEL_MESSAGE, actor="department:quality", department="quality",
        state_before="running", state_after="running", session_id=session_id,
        payload={"message_ref": asdict(ref), "message_index": 1,
                 "activation_id": "act_release_wait", "step_id": 1, "purpose": "work"}))
    first.close()

    # 重启以后的质检先交独立判断再下结论（先判断后看解释的门，工单 #358）：
    # 中断的放行调用重新执行时被门拒绝一次，判断提交以后放行照常等待与裁决
    restarted = LoopSystem.for_testing(tmp_path, FakeAdapter({
        "product": [FakeTurn(transcript="输出保持小写，产品要求不变。")],
        "engineering": [],
        "quality": [judgement_turn(),
                    review_turn("release", "checks passed on the current delivery", checks={})],
    }), resume_on_startup=False)
    restarted.orchestrator.resume_incomplete_run(run_id)
    projection = restarted.run_until_stop(run_id)

    events = _events(restarted, run_id)
    product_end = max(event.position for event in events
                      if event.type == EventType.ACTIVATION_FINISHED and event.department == "product")
    [recovered] = [event for event in events
                   if event.type == EventType.TOOL_CALLED and (event.payload or {}).get("id") == "release-wait"]
    # 这条调用重新执行过：等到产品这一轮结束才写工具开始与结果
    assert recovered.payload["name"] == "submit_review"
    assert recovered.payload["ok"] is True
    assert recovered.position > product_end
    assert projection.status == "done", projection.error
    assert projection.last_review.verdict == "release"
    restarted.close()


def test_the_product_can_ask_quality_while_the_release_waits(tmp_path, monkeypatch):
    # 验收第 4 条：放行在等产品处理输入的时候，产品这一轮询问质检——询问在它的分支会话里得到回答，
    # ASK_ANSWERED 的状态是 answered，没有死锁；放行在这一轮结束以后照常裁决
    holder: dict[str, object] = {}

    def ask_while_the_release_waits(request):
        # 等质检先走进放行的等待，再提出询问：问的时候质检正在等这一轮结束
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        return ask_turn("quality", "大写输出是否覆盖了验收条件？")

    def end_the_round(request):
        return FakeTurn(transcript="大写输出已经覆盖验收条件，产品要求不变。")

    adapter = FakeAdapter({
        "product": [product_spec(), ask_while_the_release_waits, end_the_round],
        "engineering": [delivery_turn()],
        "quality": quality_turns("release", "checks passed on the current delivery"),
        "quality:ask": [answer_turn("大写输出已经覆盖验收条件，不需要修改 PRD。")],
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo")
    _observe_release_wait(monkeypatch, holder, run_id)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请确认大写输出覆盖了验收条件。")
    projection = system.run_until_stop(run_id)

    events = _events(system, run_id)
    [answered] = [event for event in events if event.type == EventType.ASK_ANSWERED]
    # 分支会话给出了回答，不是 unable：等待中的放行没有把询问挡在分支外面
    assert answered.payload["status"] == "answered"
    assert answered.payload["recipient"] == "quality"
    assert "大写输出" in answered.payload["answer"]
    product_end = max(event.position for event in events
                      if event.type == EventType.ACTIVATION_FINISHED and event.department == "product")
    [release] = _quality_reviews(system, run_id, EventType.PROPOSAL_SUBMITTED)
    assert release.position > product_end
    assert projection.department_guidance[0].status == "answered"
    assert projection.status == "done", projection.error
    assert projection.last_review.verdict == "release"


def test_input_arriving_while_quality_works_alone_starts_the_product(tmp_path):
    # 验收第 1 条（5）与反例 8 的最后一句：质检独自核验的时候输入到达，运行到停止的循环被唤醒、产品
    # 立刻开始一轮处理它；放行等这一轮结束以后裁决，不用等到运行时间用完
    holder: dict[str, object] = {}
    quality_round = quality_turns("release", "checks passed on the current delivery")[0]

    def release_after_the_input_arrives(request):
        # 质检独自工作：先交出流式片段，再让输入到达（这时产品没有被启动），然后提交放行
        yield ModelStreamEvent(kind="stream_event", id="evt-alone")
        holder["system"].add_guidance(request.run_id, "product", "请确认输出保持小写，产品要求不变。")
        holder["input_added"] = True
        return quality_round(request)

    adapter = FakeAdapter({
        "product": [product_spec(), FakeTurn(transcript="输出保持小写，产品要求不变。")],
        "engineering": [delivery_turn()],
        "quality": [release_after_the_input_arrives]
                   + quality_turns("release", "checks passed on the current delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo", run_time_limit_sec=8)
    system.activate_once(run_id)
    system.activate_once(run_id)
    projection = system.run_until_stop(run_id)

    events = _events(system, run_id)
    assert holder.get("input_added")
    [guidance] = [event for event in events if event.type == EventType.DEPARTMENT_GUIDANCE_RECEIVED]
    product_finished = [event for event in events
                        if event.type == EventType.ACTIVATION_FINISHED and event.department == "product"]
    # 产品被启动了一轮专门处理这条输入，这一轮在指导到达以后结束
    assert len(product_finished) == 2
    product_end = max(event.position for event in product_finished)
    assert guidance.position < product_end
    # 放行在这一轮结束以后才生效，事项完成：没有等到运行时间用完
    [release] = _quality_reviews(system, run_id, EventType.PROPOSAL_SUBMITTED)
    assert release.position > product_end
    assert projection.stop_reason != "time_limit"
    assert projection.status == "done", projection.error
    assert projection.last_review.verdict == "release"


def test_the_item_finishes_after_the_product_makes_a_decision(tmp_path, monkeypatch):
    # 验收第 1 条（#1079，部门指导 docs/design/department-guidance.md「放行怎么等」第 2 点、docs/design/department-guidance.md「必验反例」中「产品决定改了有效合同」）：产品决定改了
    # 有效合同，PRD 没有新版本。放行因交付不再有效被拒绝一次；工程按新合同重新交付；
    # 质检在下一步收到新增决定的通知；新交付上的放行被接纳，事项以 done 结束，
    # 不空转到循环上限。守 R3（写到设计说明里的行为）：只经事件流与投影检查做成了什么
    holder: dict[str, object] = {}
    seen: dict[str, object] = {}

    def decide_while_the_release_waits(request):
        yield from _wait_for_the_release_attempt(holder, request.run_id)
        return product_decision(
            "Uppercase all output",
            "输入要求输出大写，作为补充决定写进合同。",
        )

    quality_round = quality_turns("release", "checks passed on the current delivery")[0]

    def observe_the_decision(request):
        # 放行被拒绝以后质检开始新的轮次：这一步的上下文装配在拒绝之后，记下收到的通知。
        # 这一轮开始时有交付就核验它，没有就是预测性探索（新交付可能还没有到达）
        seen["notification"] = prompt_part(request, "work_notification")
        return quality_round(request)

    def deliver_after_the_release_is_rejected(request):
        yield from _wait_for_the_release_rejection(holder, request.run_id)
        return delivery_turn()(request)

    adapter = FakeAdapter({
        "product": [product_spec(), decide_while_the_release_waits],
        "engineering": [delivery_turn(), deliver_after_the_release_is_rejected],
        "quality": [judgement_turn(),
                    review_turn("release", "checks passed on the current delivery"),
                    observe_the_decision]
                   + quality_turns("release", "checks passed on the new delivery"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build echo", max_cycles=16)
    _observe_release_wait(monkeypatch, holder, run_id)
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请把输出改为大写，作为补充决定写下来。")
    projection = system.run_until_stop(run_id)

    events = _events(system, run_id)
    # 放行先确实发出了：放行的调用排在放行检查之后，产品这一轮是在那次检查以后才提交决定的
    assert holder.get("release_attempted")
    # 决定在收到这段输入的那一轮里被接纳，这一轮随后以正式成果结束
    [applied] = [event for event in events if event.type == EventType.DEPARTMENT_GUIDANCE_APPLIED
                 and event.department == "product"]
    [decision] = [event for event in events if event.type == EventType.PRODUCT_DECISION_ACCEPTED]
    assert applied.position < decision.position, "决定不是在收到这段输入的那一轮里提交的"
    [responded] = [event for event in events if event.type == EventType.DEPARTMENT_GUIDANCE_RESPONDED
                   and event.department == "product"]
    assert decision.position < responded.position, "这一轮没有以这条决定结束"
    # 合同按决定重算，旧交付随之不再有效。放行的拒绝与这一轮的轮结束事件谁先谁后随调度变化
    # （放行的等待在旧交付失效那一刻就结束了：没有可以放行的交付时收紧检查不等，见 harness/tightening.py 的 tool），
    # 所以这里认的是因果：决定被接纳 -> 合同重算、交付失效 -> 放行被拒绝，不拿轮结束事件的位置当判据
    # （测试分层 docs/design/test-pyramid.md「测试的写法」第 7 条）
    recomputed = [event for event in events if event.type == EventType.CONTRACT_ACCEPTED
                  and event.position > decision.position]
    assert len(recomputed) == 1, "合同没有在决定被接纳以后重算一次"
    invalidated = [event for event in events if event.type == EventType.ARTIFACT_INVALIDATED
                   and (event.payload or {}).get("artifact_kind") == "delivery_spec"
                   and event.position > decision.position]
    assert len(invalidated) == 1, "决定被接纳以后旧交付没有失效"
    # 被拒绝一次，拒绝的理由是当时没有有效的交付，不是别的（预测性探索的一轮另有它自己的理由）
    rejected = _quality_events(system, run_id, EventType.PROPOSAL_REJECTED)
    gone = _rejections_without_a_delivery(system, run_id)
    assert rejected, "放行没有被裁决：质检没有写下拒绝"
    assert len(gone) == 1, [event.payload["errors"] for event in rejected]
    assert gone[0].position > decision.position, \
        "放行在决定被接纳之前就被裁决了：裁决时依据的还是旧合同"
    assert [error["field"] for error in gone[0].payload["errors"]] == ["delivery_spec"]
    # 没有新的 PRD 版本：工程按新的有效合同重新交付，第二份交付依据当前合同
    assert projection.product_spec.revision == 1
    assert len([event for event in events if event.type == EventType.DELIVERY_ACCEPTED]) == 2
    [active] = [delivery for delivery in projection.delivery_specs if delivery.status == "active"]
    assert active.effective_contract_hash == projection.effective_contract.content_hash
    # 质检在下一步收到新增决定的通知：决定与理由都写明（新的交付可能同时到达，也一并通知）
    assert seen["notification"], "质检没有收到通知"
    notification = json.loads(seen["notification"])
    decided = [item for item in notification if item["kind"] == "product_decision_recorded"]
    assert len(decided) == 1
    assert decided[0]["statement"] == "Uppercase all output"
    assert decided[0]["rationale"] == "输入要求输出大写，作为补充决定写进合同。"
    # 新交付上的放行被接纳，事项以 done 结束，不空转到循环上限
    assert projection.status == "done", projection.error
    assert projection.stop_reason != "max_cycles"
    assert projection.last_review.verdict == "release"
