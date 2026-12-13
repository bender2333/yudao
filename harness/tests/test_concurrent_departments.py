# 故障矩阵第 6 行（并行的一项失败）：不同项目并行的独立事项按设计说明属于「对应能力存在时验收」；
# 这里只核对同一个事项里多个会话同时运行，这一条不写成通过
# （恢复契约与故障矩阵 docs/design/recovery-contract-and-fault-matrix.md「故障矩阵」）。
# 一个事项里多个会话同时运行（工单 #557）：PRD 被接纳以后工程与质检各开始一轮工作，各自一个会话；
# 质检在预测性探索里按 PRD 起草测试用例，交付到达以后开始新一轮工作，核验并放行。
# 取消与暂停作用于事项的全部会话。

import asyncio
import json
import uuid
from collections.abc import Callable
from pathlib import Path

from harness.adapters.fake import FakeAdapter, FakeTurn, prompt_part
from harness.environment import QA_TESTS_DIR, inspection_root
from harness.event_store import Command
from harness.models import ArtifactRef, Event, EventType, json_dumps
from harness.projection import saved_decisions
from harness.proposals import (
    answer_turn,
    ask_turn,
    delivery_turn,
    judgement_turn,
    product_decision,
    product_spec,
    product_spec_turn,
    review,
    review_turn,
)
from harness.providers.call import ModelResponse, ModelStreamEvent
from harness.runtime import LoopSystem
from harness.tests import process_kill as killed
from harness.tests.helpers import (department_history, guidance_reply, python_command, python_snippet,
                                   quality_turns)
from harness.tests.signals import Signals, SignallingAdapter

CHECKS = {"smoke": {"command": python_snippet("print('smoke ok')")}}
ECHO = "import sys\nprint(sys.argv[1])\n"
TEST_FILE = f"{QA_TESTS_DIR}/test_echo.py"
TEST_CONTENT = "import sys\nprint('QA_TEST_DRAFTED')\nsys.exit(0)\n"

# 同时进行的部门之间谁先谁后由事件决定（工单 #1431，测试分层设计说明「测试的写法」）：假模型的某次调用
# 可以标上「先等一个信号」，信号来自本次运行提交的事件；发信号与等信号的做法见 harness/tests/signals.py。
_SIGNAL_DESCRIPTIONS = {
    "departments_working": "工程与质检各自进入一轮工作（两条 model_requested 事件）",
    "decision_recorded": "产品的补充决定记下（product_decision_accepted 事件）",
}


def _signalling(signals: Signals) -> Callable[[Event], None]:
    """这两个信号各由哪些提交决定：工程与质检都进入一轮工作，产品的补充决定被接纳（工单 #1431）。"""
    started: set[str] = set()

    def committed(event: Event) -> None:
        # 订阅方在提交这条事件的一方所在的线程里被调用
        department = getattr(event, "department", None)
        if event.type == EventType.MODEL_REQUESTED and department in ("engineering", "quality"):
            started.add(department)
            if {"engineering", "quality"} <= started:
                signals.fire("departments_working")
        elif event.type == EventType.PRODUCT_DECISION_ACCEPTED:
            signals.fire("decision_recorded")

    return committed

def _call(identity: str, name: str, arguments: dict) -> dict:
    return {"id": identity, "call_id": identity, "type": "function_call", "name": name,
            "arguments": json_dumps(arguments)}


def _explore() -> FakeTurn:
    # 质检的预测性探索：按 PRD 起草测试用例，写进质检自己的测试材料；
    # 这一轮没有交付可以核验，提交的结论被拒绝
    return FakeTurn(
        writes={TEST_FILE: TEST_CONTENT},
        proposal=review("release", "按 PRD 起草了测试用例；还没有交付可以核验"),
    )


def _release():
    # 放行按请求里装配好的当前交付声明依据版本（工单 #471）
    return review_turn("release", "checks passed on the current snapshot", checks=CHECKS)


def _events(system: LoopSystem, run_id: str) -> list:
    return system.store.list_events(run_id)


def _position(events: list, event_type: str, department: str, *, name: str | None = None) -> int:
    for event in events:
        if event.type != event_type or event.department != department:
            continue
        if name is not None and (event.payload or {}).get("name") != name:
            continue
        return event.position
    raise AssertionError(f"no {event_type} event for {department}")


def test_engineering_and_quality_work_at_the_same_time(tmp_path: Path) -> None:
    # 事件信号固定工程先写、质检完成预测性探索、工程再交付；三步之间没有调度时长假设
    signals = Signals({
        "engineering_write": "工程的 write_file 已记入事件",
        "quality_exploration_submitted": "质检的预测性探索已提交",
        "delivery_accepted": "工程的交付已接纳",
    })

    def committed(event: Event) -> None:
        payload = event.payload or {}
        if event.type == EventType.TOOL_CALLED and payload.get("name") == "write_file":
            if event.department == "engineering":
                signals.fire("engineering_write")
        elif event.type == EventType.TOOL_CALLED and event.department == "quality" \
                and payload.get("name") == "submit_review":
            signals.fire("quality_exploration_submitted")
        elif event.type == EventType.DELIVERY_ACCEPTED and event.department == "engineering":
            signals.fire("delivery_accepted")

    adapter = SignallingAdapter({
        "product": [product_spec()],
        "engineering": [
            FakeTurn(writes={"src/echo.py": ECHO}),
            delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS),
        ],
        "quality": [_explore(), judgement_turn(checks=CHECKS), _release()],
    }, waits={
        ("quality", 0): "engineering_write",
        ("engineering", 1): "quality_exploration_submitted",
        ("quality", 1): "delivery_accepted",
    }, signals=signals)
    system = LoopSystem.for_testing(tmp_path, adapter)
    adapter.watch(system, committed)
    run_id = system.create_run("build an echo CLI")
    projection = system.run_until_stop(run_id)
    assert not adapter.wait_failures, adapter.wait_failures
    assert projection.status == "done"

    events = _events(system, run_id)
    sessions = {event.session_id for event in events if event.type == EventType.DEPARTMENT_ACTIVATED}
    # 三个部门各有一个会话
    assert len(sessions) == 3
    # 质检预测性探索发生在工程写入以后、交付以前
    engineering_write = _position(events, EventType.TOOL_CALLED, "engineering", name="write_file")
    quality_write = _position(events, EventType.TOOL_CALLED, "quality", name="write_file")
    quality_exploration = _position(events, EventType.TOOL_CALLED, "quality", name="submit_review")
    delivery = _position(events, EventType.DELIVERY_ACCEPTED, "engineering")
    assert engineering_write < quality_write < quality_exploration < delivery
    # 交付到达以后质检开始新一轮工作：质检有三个激活（预测性探索、独立判断与核验；工单 #358）
    quality_activations = [event for event in events
                            if event.type == EventType.DEPARTMENT_ACTIVATED and event.department == "quality"]
    assert len(quality_activations) == 3
    # 质检核验并放行
    assert [event.type for event in events if event.type == EventType.QA_SUBMITTED]
    assert projection.stop_reason == "released"

def test_pause_and_continue_recovers_pending_calls_after_an_action_starts(tmp_path: Path) -> None:
    # 真实 bash 写入 run 工作区标记后等 release 文件；工程由质检 TOOL_STARTED 事件放行，
    # 连续四次纯文字触发 RUN_PAUSED，父进程确认 started、文件内容和 pause 后才杀进程。
    signals = tmp_path / "signals"
    signals.mkdir()
    code = (
        "import os,pathlib,sys,time; "
        "signals=pathlib.Path(sys.argv[1]); "
        "workspace=pathlib.Path(os.environ['YUDAO_TEST_RUN_WORKSPACE']); "
        "(signals/'started').write_text('running'); "
        "(signals/'child.pid').write_text(str(os.getpid())); "
        "(workspace/'quality-marker.txt').write_text('ready'); "
        "(signals/'quality-ready').write_text('ready'); "
        "[time.sleep(0.05) for _ in iter(lambda: not (signals/'release').exists(), False)]"
    )
    bash = python_command("-c", f'"{code}"', f'"{signals.as_posix()}"')
    script = {
        "__event_signals__": {
            "stream_gap_sec": 0.01,
            "departments": {
                "product": [{"proposal": product_spec()}],
                "engineering": [
                    {"wait_for_file": str(signals / "quality-ready"), "transcript": "我先想想。"},
                    *[{"transcript": "我先想想。"} for _ in range(3)],
                ],
                "quality": [{"output": [
                    _call("quality-bash", "bash", {"command": bash}),
                    _call("quality-list", "list_files", {}),
                    _call("quality-submit", "submit_review",
                          review("release", "checks passed on the current snapshot")),
                ]}],
            },
            "waits": [{"department": "engineering", "call": 0,
                       "signal": "quality_action_started"}],
            "events": [{"signal": "quality_action_started", "type": EventType.TOOL_STARTED,
                        "department": "quality", "name": "bash",
                        "description": "质检的真实 bash 动作已经开始"}],
        }
    }
    tail = {
        "engineering": [delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS)],
        "quality": [{"proposal": {"kind": "quality_auto"}}],
    }
    with killed.interrupted(data_dir=tmp_path / "data", script=script, tail=tail,
                            started=signals / "started",
                            await_workspace_file=("quality-marker.txt", "ready"),
                            hold_after=EventType.RUN_PAUSED) as run:
        assert (signals / "started").read_text(encoding="utf-8") == "running"
        assert (signals / "quality-ready").read_text(encoding="utf-8") == "ready"
        assert (signals / "child.pid").is_file()
        assert not (signals / "release").exists(), "real bash must remain blocked until process_kill terminates it"
        workspace_marker = tmp_path / "data" / "workspaces" / run.run_id / "quality-marker.txt"
        assert workspace_marker.read_text(encoding="utf-8") == "ready"
        before = run.before_events
        bash_started = next(event for event in before
                            if event.type == EventType.TOOL_STARTED and event.department == "quality"
                            and (event.payload or {}).get("id") == "quality-bash")
        paused = next(event for event in before if event.type == EventType.RUN_PAUSED)
        assert bash_started.position < paused.position
        engineering_messages = [event for event in before
                                if event.type == EventType.MODEL_MESSAGE
                                and event.department == "engineering"
                                and event.position < paused.position]
        assert len(engineering_messages) == 4, f"预期暂停前工程有四次纯文字回答：{len(engineering_messages)}"
        assert not [event for event in before if event.type == EventType.TOOL_STARTED
                    and event.department == "engineering" and event.position < paused.position], \
            "四次工程回答应均为纯文字，不应启动工具"
        assert not any(event.type in (EventType.TOOL_CALLED, EventType.TOOL_SKIPPED,
                                      EventType.ACTION_VERIFIED)
                       and (event.payload or {}).get("id") == "quality-bash" for event in before), \
            "暂停时质检 bash 已开始，但真实工具回执尚未提交"
        assert not [event for event in before if event.type == EventType.TOOL_STARTED
                    and (event.payload or {}).get("id") in {"quality-list", "quality-submit"}], \
            "完整模型响应里的两个后续调用仍未开始"
        assert not [event for event in run.after.store.list_events(run.run_id)
                    if event.type == EventType.ACTION_VERIFIED
                    and (event.payload or {}).get("id") == "quality-bash"], \
            "run 仍等待用户继续时不应先处理暂停中的调用"

        _position, decisions = saved_decisions(run.after.store, statuses=("open",))
        [decision] = [item for item in decisions if item.request.get("kind") == "no_tool_call"]
        command = Command(str(uuid.uuid4()), "decision.answer", "sha256:continue:1870", "user:local")
        run.after.orchestrator.answer_decision(decision.decision_id, "continue", None,
                                               base_version=decision.version, command=command)
        projection = run.after.run_until_stop(run.run_id)
        assert projection.status == "done", projection.stop_reason

        events = run.after.store.list_events(run.run_id)
        continued = next(event for event in events if event.type == EventType.RUN_CONTINUED)
        [bash_result] = [event for event in events if event.type == EventType.ACTION_VERIFIED
                         and (event.payload or {}).get("id") == "quality-bash"]
        assert bash_result.parent_event_id == bash_started.event_id
        assert bash_result.position > continued.position
        assert bash_result.payload["id"] == (bash_started.payload or {}).get("id") == "quality-bash"
        assert bash_result.payload["activation_id"] == (bash_started.payload or {}).get("activation_id")
        assert bash_result.payload["step_id"] == (bash_started.payload or {}).get("step_id")
        assert bash_result.payload["resolution"] == "handed_back"
        [list_started] = [event for event in events if event.type == EventType.TOOL_STARTED
                          and (event.payload or {}).get("id") == "quality-list"]
        [list_result] = [event for event in events if event.type == EventType.TOOL_CALLED
                         and (event.payload or {}).get("id") == "quality-list"]
        [submit_started] = [event for event in events if event.type == EventType.TOOL_STARTED
                            and (event.payload or {}).get("id") == "quality-submit"]
        [submit_result] = [event for event in events if event.type == EventType.TOOL_CALLED
                           and (event.payload or {}).get("id") == "quality-submit"]
        assert (continued.position < bash_result.position < list_started.position < list_result.position
                < submit_started.position < submit_result.position)

        history = department_history(run.after, run.run_id, "quality")
        calls = {record["item"].get("call_id") for record in history
                 if isinstance(record.get("item"), dict) and record["item"].get("type") == "function_call"}
        outputs = {record["item"].get("call_id") for record in history
                   if isinstance(record.get("item"), dict)
                   and record["item"].get("type") == "function_call_output"}
        assert {"quality-bash", "quality-list", "quality-submit"} <= calls & outputs
        released = [event for event in events if event.type == EventType.QA_SUBMITTED]
        assert released and released[-1].payload.get("verdict") == "release"
        assert run.after.project(run.run_id).canonical_state() == run.after.replay(run.run_id).canonical_state()

def test_an_ask_branch_receives_the_new_prd_version_and_answers(tmp_path: Path) -> None:
    # 另一个会话修订了 PRD，进行中的询问分支在下一步收到 PRD 新版本的通知并接着回答，
    # 提问方拿到回答（工单 #558：删除「工作依据一变化就结束激活」的规则，
    # PRD 的新版本作为通知送达，循环结构 docs/design/department-loop.md「工作中途要求变化」）
    holder: dict[str, object] = {}
    seen: dict[str, str | None] = {}

    def revise(call):
        # 分支会话工作期间，产品的另一个会话修订了 PRD：产品的指导让它的主线会话开始一轮工作，
        # 那一轮提交修订版的产品要求（同时运行的会话）
        holder["system"].add_guidance(call.run_id, "product", "请按新的要求修订产品要求。")
        for _ in range(200):
            if len(holder["system"].project(call.run_id).effective_contracts) >= 2:
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        # 这一步先做一件不结束分支的事：下一步收到通知以后再提交回答
        return ModelResponse(output=[_call("read-1", "list_files", {})])

    def answer(call):
        seen["notification"] = prompt_part(call, "work_notification")
        return answer_turn("已按新的要求修订产品要求。")(call)

    adapter = FakeAdapter({
        "product": [
            product_spec(),
            product_spec_turn(goal="Build an echo CLI v2",
                              requirements=["print the given argument to stdout"],
                              acceptance=["echo hello prints hello"],
                              change_record={
                                  "changed": ["The requirements are stated once"],
                                  "retained": ["The echo CLI scope"],
                                  "retired": [],
                                  "rationale": "The user asked for a revised contract.",
                              }),
            guidance_reply("已按新的要求修订产品要求。"),
        ],
        "engineering": [ask_turn(), delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS)],
        "product:ask": [revise, answer],
        "quality": quality_turns("release", "checks passed on the current snapshot"),
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build an echo CLI")
    projection = system.run_until_stop(run_id)
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    answered = [event for event in events if event.type == EventType.ASK_ANSWERED]
    assert len(answered) == 1
    payload = answered[0].payload
    assert payload["status"] == "answered", payload
    assert payload["answer"]
    # 分支在下一步收到了 PRD 新版本的通知（新版本号与改动）
    notification = json.loads(seen["notification"])
    assert [item["kind"] for item in notification] == ["product_spec_revised"]
    assert notification[0]["revision"] == 2
    assert notification[0]["change_record"]["changed"] == ["The requirements are stated once"]
    # 提问方拿到回答以后接着工作：交付到达，质检放行
    assert [event for event in events if event.type == EventType.DELIVERY_ACCEPTED]
    released = [event for event in events if event.type == EventType.QA_SUBMITTED]
    assert released and released[0].payload.get("verdict") == "release"


def test_quality_receives_the_delivery_as_a_notification_and_rebuilds_its_workspace(tmp_path: Path) -> None:
    # 验收第 1 条：质检在一轮工作中收到第一份交付，下一步的请求包含交付到达的通知，
    # 检查工作区换成这份交付的内容，交付之前写的测试仍在；用这些测试运行 run_check，
    # 回执绑定交付快照与测试材料的版本。返工后收到第二份交付时相同。
    holder: dict[str, object] = {}
    seen: dict[str, str | None] = {}
    observed: dict[str, dict[str, str]] = {}

    def workspace_files():
        # 质检的检查工作区在事项结束时删除：内容在这一轮还在时记下来
        root = inspection_root(tmp_path / "workspaces" / run_id,
                               system.orchestrator.sessions.get(run_id, "quality").session_id)
        files: dict[str, str] = {}
        for path in root.rglob("*"):
            if path.is_file():
                files[str(path.relative_to(root)).replace("\\", "/")] = path.read_text(encoding="utf-8")
        return files

    def deliver(call, summary):
        # 工程等质检的测试材料保存以后再交付：交付在质检的一轮工作期间到达
        for _ in range(200):
            if holder["system"].project(call.run_id).qa_tests_version >= 1:
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        return delivery_turn(summary=summary, files={"src/echo.py": ECHO}, checks=CHECKS)(call)

    def first_delivery(call):
        return deliver(call, "implemented echo CLI")

    def second_delivery(call):
        return deliver(call, "revised echo CLI")

    def wait_for_delivery(call):
        # 质检这一步等交付到达：交付到达以后下一步的请求里才有通知
        for _ in range(200):
            if holder["system"].project(call.run_id).delivery_spec is not None:
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        return ModelResponse(output=[_call("read-1", "list_files", {})])

    def review(call, key, verdict, writes=None):
        seen[key] = prompt_part(call, "work_notification")
        if key == "second":
            observed["files"] = workspace_files()
        defects = ([{"severity": "major", "summary": "the sealed output misses a newline"}]
                   if verdict == "rework_engineering" else None)
        turn = review_turn(verdict, "checks passed on the current snapshot", checks=CHECKS,
                           defects=defects)
        result = turn(call)
        if writes:
            result = FakeTurn(writes=writes, proposal=result.proposal, checks=result.checks)
        return result

    def judge(call, key):
        # 独立判断的轮次：新交付到达的通知在这一个请求里送达（先判断后看解释，工单 #358）
        seen[key] = prompt_part(call, "work_notification")
        return judgement_turn(checks=CHECKS)(call)

    adapter = FakeAdapter({
        "product": [product_spec()],
        "engineering": [first_delivery, second_delivery],
        "quality": [
            # 预测性探索：起草测试用例（写进质检自己的测试材料），另写一个不在材料里的文件
            FakeTurn(writes={TEST_FILE: TEST_CONTENT, "scratch/marker.txt": "MARK\n"}),
            wait_for_delivery,
            # 这一轮开始时还没有交付，是预测性探索：结论被拒绝，这一轮到这里结束
            lambda call: review(call, "first", "release"),
            # 下一轮面对交付：先交独立判断（通知在这里送达），再核验并退回返工（工单 #358）
            lambda call: judge(call, "second"),
            lambda call: review(call, "rework", "rework_engineering",
                                writes={"scratch/second.txt": "SECOND\n"}),
            # 返工后的新交付到达：这一轮先交独立判断（通知在这里送达），再核验并放行
            lambda call: judge(call, "third"),
            lambda call: review(call, "second", "release"),
        ],
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build an echo CLI")
    projection = system.run_until_stop(run_id)
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    deliveries = [event for event in events if event.type == EventType.DELIVERY_ACCEPTED]
    assert len(deliveries) == 2, "两份交付都到达了"
    reviews = [event for event in events if event.type == EventType.QA_SUBMITTED]
    assert len(reviews) == 2

    # 下一步的请求包含交付到达的通知（新版本号与改动）：第一份给核验的请求，
    # 第二份给独立判断的请求（判断先于解释，工单 #358 以后通知在判断这一步送达）
    notification = json.loads(seen["first"])
    assert [item["kind"] for item in notification] == ["delivery_arrived"]
    assert notification[0]["content_hash"] == deliveries[0].payload["content_hash"]
    notification = json.loads(seen["third"])
    assert [item["kind"] for item in notification] == ["delivery_arrived"]
    assert notification[0]["content_hash"] == deliveries[1].payload["content_hash"]

    # 检查工作区换成这份交付的内容：交付之前写的测试仍在（来自测试材料），
    # 不在测试材料里的那两个文件随重建消失
    files = observed["files"]
    assert files["src/echo.py"] == ECHO
    assert files[TEST_FILE] == TEST_CONTENT
    assert "scratch/marker.txt" not in files
    assert "scratch/second.txt" not in files

    # 回执绑定交付快照与测试材料的版本：两次检查都绑定各自的交付与当前的测试材料
    for review_event, delivery in zip(reviews, deliveries):
        [check] = review_event.payload["checks"]
        assert check["delivery_spec_hash"] == delivery.payload["content_hash"]
        assert check["qa_tests_hash"], "检查回执绑定测试材料的版本"
        assert check["exit_code"] == 0


def test_engineering_receives_the_new_prd_version_and_delivers_against_it(tmp_path: Path) -> None:
    # 验收第 3 条：质检在预测性探索中询问产品，产品在分支里修订 PRD；
    # 正在工作的工程在下一步收到通知并接着工作，随后提交的交付依据新版本
    holder: dict[str, object] = {}
    seen: dict[str, str | None] = {}

    def work_while_the_prd_changes(call):
        # 工程这一轮先写文件；产品在询问分支里修订 PRD 以后，
        # 工程在下一步收到通知并接着工作
        for _ in range(200):
            if len(holder["system"].project(call.run_id).effective_contracts) >= 2:
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        return FakeTurn(writes={"src/echo.py": ECHO})

    def deliver(call):
        seen["notification"] = prompt_part(call, "work_notification")
        return delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS)(call)

    adapter = FakeAdapter({
        "product": [product_spec()],
        "product:ask": [answer_turn(
            answer="已补上空输入的验收标准。",
            requirements=["print the given argument to stdout"],
            acceptance=["empty input prints a blank line"],
            change_record={
                "changed": ["The empty input behavior"],
                "retained": ["The echo CLI scope"],
                "retired": [],
                "rationale": "Quality asked for the empty input behavior.",
            })],
        "engineering": [work_while_the_prd_changes, deliver],
        "quality": [ask_turn(recipient="product",
                             question="空输入的行为没有写进验收标准，请修订 PRD。"),
                    *quality_turns("release", "checks passed on the current snapshot")],
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    holder["system"] = system
    run_id = system.create_run("build an echo CLI")
    projection = system.run_until_stop(run_id)
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    # 质检在预测性探索中询问产品，产品的分支修订了 PRD
    asked = [event for event in events if event.type == EventType.ASK_STARTED]
    assert asked and asked[0].payload["recipient"] == "product"
    specs = [event for event in events if event.type == EventType.SPEC_ACCEPTED]
    assert len(specs) == 2, "PRD 有了新版本"

    # 正在工作的工程在下一步收到 PRD 新版本的通知（新版本号与改动），然后接着工作
    notification = json.loads(seen["notification"])
    assert [item["kind"] for item in notification] == ["product_spec_revised"]
    assert notification[0]["revision"] == 2
    assert notification[0]["change_record"]["changed"] == ["The empty input behavior"]

    # 随后提交的交付依据新版本
    delivery = next(event for event in events if event.type == EventType.DELIVERY_ACCEPTED)
    assert delivery.payload["product_spec_hash"] == specs[1].payload["content_hash"]
    assert delivery.payload["effective_contract_hash"] == projection.effective_contract.content_hash
    released = [event for event in events if event.type == EventType.QA_SUBMITTED]
    assert released and released[0].payload.get("verdict") == "release"


def test_a_product_decision_is_a_notification_to_the_other_departments(tmp_path: Path) -> None:
    # 验收第 2 条（#1079，部门指导 docs/design/department-guidance.md「放行怎么等」第 2 点）：产品记录了补充决定以后，
    # 正在一轮工作中的工程与质检在下一步的 work_notification 里收到新种类的通知，
    # 内容含决定的陈述与理由；写下这条决定的产品会话不收到。
    # 先后由事件决定（工单 #1431）：产品等工程与质检各自进入一轮工作再提交决定，工程与质检的这一步
    # 等决定记下再交出回答，所以决定一定落在它们的下一步之前，不靠轮数或时长赌。
    holder: dict[str, object] = {}
    seen: dict[str, object] = {}
    statement = "Uppercase all output"
    rationale = "输入要求输出大写，作为补充决定写进合同。"

    def decide_while_the_others_work(call):
        # 放行时工程与质检都在一轮工作中：随后加一条指导，让产品在决定之后另有一轮，
        # 那一步核对它不收到自己的决定
        holder["system"].add_guidance(call.run_id, "product", "请确认这条决定已经记下。")
        return product_decision(statement, rationale)

    def engineering_keeps_working(call):
        # 工程这一轮先不结束：等产品决定记下以后（放行由信号给出），下一步收到通知再交付
        return FakeTurn(writes={"src/echo.py": ECHO})

    def engineering_delivers(call):
        seen["engineering"] = prompt_part(call, "work_notification")
        return delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS)(call)

    def quality_keeps_working(call):
        # 质检这一轮同样等到决定记下，下一步收到通知
        identity = f"read-{call.activation_id}-{call.step_id}"
        return ModelResponse(output=[_call(identity, "list_files", {})])

    def quality_explores(call):
        seen["quality"] = prompt_part(call, "work_notification")
        return _explore()

    def quality_reviews(call):
        # 质检这一轮开始时面对的一份交付决定做什么（工单 #358 先判断后看解释）：这一轮开始时没有交付的
        # 是预测性探索，提交的结论因为没有交付被拒绝；有交付而还没有为它交过独立判断的，先交独立判断，
        # 交过以后核验并放行。交付到达与质检这一轮谁先谁后不猜：判断交过没有按事件日志里记下的独立判断事件看
        request_delivery = prompt_part(call, "current_delivery_spec")
        if not request_delivery:
            return _explore()
        delivery_hash = json.loads(request_delivery).get("content_hash")
        committed = {event.payload.get("delivery_spec_hash")
                     for event in _events(holder["system"], call.run_id)
                     if event.type == EventType.INDEPENDENT_JUDGEMENT_COMMITTED}
        if delivery_hash in committed:
            return review_turn("release", "checks passed on the current snapshot", checks=CHECKS)(call)
        return judgement_turn(checks=CHECKS)(call)

    def product_after_the_decision(call):
        seen["product"] = prompt_part(call, "work_notification")
        return guidance_reply()(call)

    adapter = SignallingAdapter({
        "product": [product_spec(), decide_while_the_others_work, product_after_the_decision],
        "engineering": [engineering_keeps_working, engineering_delivers],
        "quality": [quality_keeps_working, quality_explores, *([quality_reviews] * 10)],
    }, waits={("product", 1): "departments_working",
              ("engineering", 0): "decision_recorded",
              ("quality", 0): "decision_recorded"})
    system = LoopSystem.for_testing(tmp_path, adapter)
    adapter.watch(system, _signalling(adapter.signals))
    holder["system"] = system
    run_id = system.create_run("build an echo CLI")
    system.activate_once(run_id)
    system.add_guidance(run_id, "product", "请把输出改为大写，作为补充决定写下来。")
    projection = system.run_until_stop(run_id)
    assert not adapter.wait_failures, adapter.wait_failures[0]
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    [accepted] = [event for event in events if event.type == EventType.PRODUCT_DECISION_ACCEPTED]

    # 工程在下一步收到新种类的通知，内容是决定的陈述与理由
    assert seen["engineering"], "工程没有收到通知"
    notification = json.loads(seen["engineering"])
    recorded = [item for item in notification if item["kind"] == "product_decision_recorded"]
    assert len(recorded) == 1, notification
    assert recorded[0]["statement"] == statement
    assert recorded[0]["rationale"] == rationale
    assert recorded[0]["content_hash"] == accepted.payload["content_hash"]
    # 质检在下一步同样收到
    assert seen["quality"], "质检没有收到通知"
    notification = json.loads(seen["quality"])
    assert [item for item in notification if item["kind"] == "product_decision_recorded"] == recorded
    # 写下这条决定的产品会话在自己的下一步不收到它
    product_notification = seen["product"]
    kinds = [item["kind"] for item in json.loads(product_notification)] if product_notification else []
    assert "product_decision_recorded" not in kinds, kinds


def test_the_inspection_workspace_survives_the_ask_and_is_rebuilt_by_a_new_delivery(tmp_path: Path) -> None:
    # 验收第 7 条：质检在检查工作区写入一个文件、安装一个依赖以后询问产品并得到回答，
    # 下一步这个文件与依赖仍在；只有新交付封存以后检查工作区才重建
    holder: dict[str, object] = {}
    seen: dict[str, object] = {}

    def workspace_files():
        # 质检的检查工作区在事项结束时删除：内容在这一轮还在时记下来
        root = inspection_root(tmp_path / "workspaces" / run_id,
                               system.orchestrator.sessions.get(run_id, "quality").session_id)
        files: dict[str, str] = {}
        for path in root.rglob("*"):
            if path.is_file():
                files[str(path.relative_to(root)).replace("\\", "/")] = path.read_text(encoding="utf-8")
        return files

    def write_and_install(call):
        # 质检在自己的检查工作区里写一个文件、装一个依赖
        return ModelResponse(output=[
            _call("bash-1", "bash", {"command": "mkdir -p notes && printf 'FINDING\\n' > notes/finding.md"}),
            _call("bash-2", "bash", {"command": "mkdir -p vendor/lib && printf dep > vendor/lib/dep.txt"}),
        ])

    def ask_product(call):
        return ask_turn(recipient="product", question="验收标准要不要补上空输入？")

    def verify(call):
        # 询问以后的下一步：这个文件与依赖仍在
        seen["after_ask"] = workspace_files()
        holder["verified"] = True
        review = review_turn("release", "the exploration has no delivery to review", checks=CHECKS)(call)
        return ModelResponse(output=[
            _call("read-1", "read_file", {"path": "notes/finding.md"}),
            _call("bash-2", "bash", {"command": "cat vendor/lib/dep.txt"}),
            _call("submit-3", "submit_review",
                  {key: value for key, value in review.proposal.items() if key != "kind"}),
        ])

    def after_the_new_delivery(call):
        # 新的交付封存以后：通知送达，检查工作区从这份交付重建；
        # 核验以前先交独立判断（工单 #358：判断先于解释）
        seen["notification"] = prompt_part(call, "work_notification")
        seen["after_delivery"] = workspace_files()
        return judgement_turn(checks=CHECKS)(call)

    def after_the_judgement(call):
        return review_turn("release", "checks passed on the current snapshot", checks=CHECKS)(call)

    def deliver_after_the_check(call):
        for _ in range(200):
            if holder.get("verified"):
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        return delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS)(call)

    adapter = FakeAdapter({
        "product": [product_spec()],
        "product:ask": [answer_turn("验收标准已经写明空输入。")],
        "engineering": [deliver_after_the_check],
        "quality": [write_and_install, ask_product, verify, after_the_new_delivery, after_the_judgement],
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    run_id = system.create_run("build an echo CLI")
    projection = system.run_until_stop(run_id)
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    # 询问得到了回答
    answered = [event for event in events if event.type == EventType.ASK_ANSWERED]
    assert len(answered) == 1 and answered[0].payload["status"] == "answered"

    # 询问以后的下一步：文件与依赖仍在检查工作区里
    files = seen["after_ask"]
    assert files["notes/finding.md"] == "FINDING\n"
    assert files["vendor/lib/dep.txt"] == "dep"

    # 只有新交付封存以后检查工作区才重建：重建以后那份文件与依赖都不在了
    notification = json.loads(seen["notification"])
    assert [item["kind"] for item in notification] == ["delivery_arrived"]
    files = seen["after_delivery"]
    assert "notes/finding.md" not in files
    assert "vendor/lib/dep.txt" not in files
    assert files["src/echo.py"] == ECHO


def test_engineering_and_quality_ask_each_other_at_the_same_time(tmp_path: Path) -> None:
    # 验收第 4 条（工单 #559）：工程与质检同时互相询问，两边都得到回答。
    # 两边的询问都在各自的第一步发出，两条询问分支同时进行：谁也没有停在对方身上。
    adapter = FakeAdapter({
        "product": [product_spec()],
        "engineering": [
            ask_turn("quality", "检查项覆盖了换行吗？", background="交付之前核对", expected="结论",
                     call_id="ask-eng-1"),
            delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS),
        ],
        "quality": [
            ask_turn("engineering", "接口怎么用？", background="按 PRD 起草测试用例", expected="事实",
                     call_id="ask-qua-1"),
            _explore(),
            judgement_turn(checks=CHECKS),
            _release(),
        ],
        # 两个部门各自在分支里回答对方的询问：分支按部门给出脚本，谁先被问到不影响结果
        "engineering:ask": [answer_turn("接口：echo <文本>；检查项不用改。", call_id="ans-eng-1")],
        "quality:ask": [answer_turn("换行已经覆盖。", call_id="ans-qua-1")],
    })
    system = LoopSystem.for_testing(tmp_path, adapter)
    run_id = system.create_run("build an echo CLI")
    projection = system.run_until_stop(run_id)
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    started = [event for event in events if event.type == EventType.ASK_STARTED]
    answered = [event for event in events if event.type == EventType.ASK_ANSWERED]
    # 两个部门各问一次，问题分别到对方的历史上开分支
    assert {(event.payload["requester"], event.payload["recipient"]) for event in started} == {
        ("engineering", "quality"), ("quality", "engineering")}
    # 两边都得到回答，没有一边因为另一边在等而拿不到答案
    assert len(answered) == 2
    assert [event.payload["status"] for event in answered] == ["answered", "answered"]
    assert {event.payload["requester"] for event in answered} == {"engineering", "quality"}
    # 两条分支同时进行：两个询问都在任何一个回答之前发出
    assert max(event.position for event in started) < min(event.position for event in answered)
    # 提问方拿到回答以后接着工作：工程交付、质检核验并放行
    assert [event.type for event in events if event.type == EventType.DELIVERY_ACCEPTED]
    assert projection.stop_reason == "released"


def test_two_checks_at_the_same_time_run_in_their_own_workspaces(tmp_path: Path) -> None:
    # 验收第 6 条（工单 #559）：两个同时进行的检查各自使用自己的检查工作区与检查副本。
    # 质检的主线会话在预测性探索里跑检查，它在回答工程询问的分支里同时跑另一个检查：
    # 两条会话写同一个相对路径的标记文件，各自的检查副本里读到的都是自己写的那份。
    # 两个检查各在自己的副本里跑，互相看不见，所以在检查工作区以外放两个信号文件，
    # 让两条检查互相等对方开始：主线的检查等分支的检查开始以后才结束（工单 #1089）。
    holder: dict[str, object] = {}
    signals = tmp_path / "check-signals"
    signals.mkdir()
    # 文件名不带 main / branch：回执的 summary 里有检查命令全文，带这两个词会让
    # 「各自读到自己那份标记」的断言变成恒真
    one_started = (signals / "check-one-started").as_posix()
    two_started = (signals / "check-two-started").as_posix()

    def read_own_mark_after_the_other(own: str, other: str) -> str:
        # 一条检查的命令：先写下自己已经开始，再等对面那条检查的信号文件，然后才读自己的标记。
        # 等待有上限（200 × 0.05 秒），sleep 只作轮询间隔，先后由信号文件决定，不由时长决定；
        # 等不到时以非零退出并写明在等什么，不把「对面没开始」静默当成已经开始
        return ("printf 'started' > '{own}'; "
                "i=0; while [ ! -f '{other}' ] && [ $i -lt 200 ]; do sleep 0.05; i=$((i+1)); done; "
                "[ -f '{other}' ] || {{ echo 'no signal from the other check'; exit 1; }}; "
                "cat notes/marker.txt").format(own=own, other=other)

    def main_check(call):
        # 主线会话：在自己的检查工作区写下标记；检查在副本里报「已开始」，等分支的检查真的开始
        # 以后才读自己的标记——主线的检查到那时还在运行，两个检查在时间上重叠
        return ModelResponse(output=[
            _call("main-mark", "bash", {"command": "mkdir -p notes && printf 'main\\n' > notes/marker.txt"}),
            _call("main-check", "run_check", {
                "name": "smoke",
                "command": read_own_mark_after_the_other(one_started, two_started),
            }),
        ])

    def branch_check(call):
        # 分支会话：等主线会话的检查已经开始（事件流里的 TOOL_STARTED），再在自己的工作区写下
        # 同名标记，然后在自己的副本里跑检查：先报「已开始」，再等主线的检查也报过开始
        for _ in range(600):
            events = holder["system"].store.list_events(holder["run_id"])
            if any(event.type == EventType.TOOL_STARTED
                   and (event.payload or {}).get("name") == "run_check"
                   and not event.session_id.startswith("ses_ask_") for event in events):
                break
            yield ModelStreamEvent(kind="stream_event", id="evt-wait")
        return ModelResponse(output=[
            _call("branch-mark", "bash", {"command": "mkdir -p notes && printf 'branch\\n' > notes/marker.txt"}),
            _call("branch-check", "run_check", {
                "name": "smoke",
                "command": read_own_mark_after_the_other(two_started, one_started),
            }),
            _call("branch-answer", "answer", {"answer": "检查项不用改。"}),
        ])

    adapter = FakeAdapter({
        "product": [product_spec()],
        "engineering": [
            ask_turn("quality", "检查项覆盖了换行吗？", background="交付之前核对", expected="结论",
                     call_id="ask-eng-1"),
            delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS),
        ],
        # 质检的主线：先跑自己的检查，再按 PRD 起草测试用例；交付到达以后交独立判断、核验并放行
        "quality": [main_check, _explore(), judgement_turn(checks=CHECKS), _release()],
        "quality:ask": [branch_check],
    }, stream_gap_sec=0.01)
    system = LoopSystem.for_testing(tmp_path, adapter)
    run_id = system.create_run("build an echo CLI")
    holder["system"] = system
    holder["run_id"] = run_id
    projection = system.run_until_stop(run_id)
    assert projection.status == "done", projection.stop_reason

    events = _events(system, run_id)
    checks = [event for event in events
              if event.type == EventType.TOOL_CALLED and (event.payload or {}).get("name") == "run_check"
              and "notes/marker.txt" in json_dumps((event.payload or {}).get("args") or {})]
    assert len(checks) == 2, checks
    by_session = {event.session_id: event for event in checks}
    main_session = next(item for item in by_session if not item.startswith("ses_ask_"))
    branch_session = next(item for item in by_session if item.startswith("ses_ask_"))

    def receipt(event):
        # 检查回执保存在工件里：从 output_ref 指到的内容里读
        return json.loads(system.artifacts.get_for_run(run_id, ArtifactRef(**event.payload["output_ref"])))

    # 各自的检查副本里是各自工作区写下的那份标记：两条会话没有共用一个检查工作区，也没有共用一份副本
    assert "main" in receipt(by_session[main_session])["summary"]
    assert "branch" in receipt(by_session[branch_session])["summary"]
    # 两次检查的副本与被检查的树各不相同
    assert receipt(by_session[main_session])["snapshot_hash"] != receipt(by_session[branch_session])["snapshot_hash"]
    assert (receipt(by_session[main_session])["activation_id"]
            != receipt(by_session[branch_session])["activation_id"])
    # 两个检查在时间上重叠：分支的检查在主线的检查开始之后开始，主线的检查在分支的检查开始之后才结束。
    # 先后由两个检查副本以外的信号文件决定，不由固定时长决定：主线的检查命令在副本里等到分支的信号
    # 文件才读自己的标记，所以它结束（tool_called）一定在分支开始（tool_started）之后——
    # tool_started 在工具执行之前写入，tool_called 在执行以后写入
    main_started = next(event for event in events
                        if event.type == EventType.TOOL_STARTED and event.session_id == main_session
                        and (event.payload or {}).get("name") == "run_check")
    branch_started = next(event for event in events
                          if event.type == EventType.TOOL_STARTED and event.session_id == branch_session
                          and (event.payload or {}).get("name") == "run_check")
    assert main_started.position < branch_started.position, "分支的检查在主线的检查开始之后开始"
    assert branch_started.position < by_session[main_session].position, "主线的检查在分支开始之后才结束"
    # 两个检查同时在运行：主线的检查开始时分支的检查还没结束
    assert main_started.position < by_session[branch_session].position
