# 事件序列场景表：每个场景用 FakeAdapter 脚本（或测试内启动的真实 HTTP 服务）驱动 LoopSystem，
# 返回它的控制核心、run 身份与规整时要替换的规则。test_event_sequence.py 用它把规整后的事件序列与
# harness/tests/event_sequences/<场景名>.json 比对；其他测试也按名字取一个场景跑完整序列。
# 每一项的第一段文字（也写进基准文件的 covers 字段）说明这个场景覆盖的行为。
# 检查命令里的解释器一律用 helpers.python_command 取跑测试的这个解释器（工单 #1356）：不写 PATH 上的 python，
# 开发机上它可能是 Microsoft Store 的占位程序，同一条命令在开发机与 CI 上结果不同。命令文本不进基准与快照，
# 解释器路径在规整里写成 <python>。

import json
import threading
import time
import uuid
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from typing import Any, Callable, Sequence

import pytest

from harness.adapters.base import Availability, ProviderError
from harness.adapters.fake import FakeAdapter, FakeTurn, prompt_part
from harness.watched_outputs import has_new_work
from harness.decisions import DecisionClosed
from harness.engine import StepLimits
from harness.environment import QA_TESTS_DIR
from harness.event_store import Command
from harness.models import EventType, Usage, json_dumps
from harness.providers.call import ModelCall, ModelResponse
from harness.proposals import (
    answer_turn, ask_turn,
    delivery_turn,
    judgement_turn,
    product_spec, product_spec_turn, review, review_turn,
)
from harness.projection import saved_decisions
from harness.runtime import LoopSystem
from harness.tests.helpers import (FAST_RETRIES, guidance_reply, pinned_input_tokens, python_command,
                                   python_snippet)
from harness.tests.protocol_helpers import ScriptedProvider, provider_system, send_reply, serve
from harness.tests.provider_replies import (
    BROKEN_STREAMS,
    HTTP_REPLIES,
    http_script,
    http_error as _http_error,
    messages_credential_rejected as _messages_credential_rejected,
    product_spec_reply,
    reply_index,
    request_department,
)
from harness.tests.signals import SignallingAdapter


CHECKS = {"smoke": {"command": python_snippet("print('smoke ok')")}}
ECHO = "import sys\nprint(sys.argv[1])\n"


@dataclass(frozen=True)
class Scenario:
    covers: str
    run: Callable[[Any], tuple[LoopSystem, str, dict[str, str]]]


def _call(identity: str, name: str, arguments: Any) -> dict[str, Any]:
    raw = arguments if isinstance(arguments, str) else json_dumps(arguments)
    return {"id": identity, "call_id": identity, "type": "function_call", "name": name, "arguments": raw}


def _current_spec_hash(call: ModelCall) -> str | None:
    raw = prompt_part(call, "current_product_spec")
    return json.loads(raw).get("content_hash") if raw else None


def _deliver() -> Callable[[ModelCall], FakeTurn]:
    return delivery_turn(files={"src/echo.py": ECHO}, checks=CHECKS)


def _release(rationale: str = "checks passed on the current snapshot") -> Callable[[ModelCall], FakeTurn]:
    return review_turn("release", rationale, checks=CHECKS)


def _judgement(checks: dict[str, int | dict[str, Any]] | None = None) -> Callable[[ModelCall], FakeTurn]:
    # 独立判断（验证的独立性 docs/design/independent-verification.md「先判断后看解释」，工单 #358）：按请求里的当前交付填写依据版本
    return judgement_turn(checks=checks if checks is not None else CHECKS)


def _explore(name: str = "test_echo.py") -> FakeTurn:
    # 质检的预测性探索（循环结构 docs/design/department-loop.md「各职能在什么时候工作」、工单 #557）：PRD 被接纳以后还没有交付，
    # 质检按 PRD 起草测试用例，写进质检自己的测试材料。这一轮没有交付可以核验，
    # 提交的结论被拒绝，这一轮到这里结束；交付到达以后质检开始新一轮工作。
    return FakeTurn(
        writes={f"{QA_TESTS_DIR}/{name}": "import sys\nprint('QA_TEST_DRAFTED')\nsys.exit(0)\n"},
        proposal=review("release", "按 PRD 起草了测试用例；还没有交付可以核验"),
    )


def _handoff_script() -> list[Any]:
    return [product_spec(), _deliver(), _judgement(), _release()]


def _system(data_dir, script: list[Any] | dict[str, list[Any]], *, step_limits: StepLimits = StepLimits(),
            **run_options: Any) -> tuple[LoopSystem, FakeAdapter, str]:
    # 脚本两种给法：一个队列按请求先后取用；按部门给的每个部门一份，各自取用自己的（#469）
    adapter = FakeAdapter(script)
    system = LoopSystem.for_testing(data_dir, adapter, step_limits=step_limits)
    return system, adapter, system.create_run("build an echo CLI", **run_options)


def handoff_release(data_dir):
    # 按部门给出的脚本：产品一份、工程一份（交付）、质检两份（预测性探索与放行）
    # （#469 验收 1；计划已随 #470 删除；工单 #557 增加质检的预测性探索）
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [_deliver()],
        "quality": [_explore(), _judgement(), _release()],
    })
    system.run_until_stop(run_id)
    return system, run_id, {}


def retry_then_success(data_dir):
    system, _, run_id = _system(data_dir, [
        ProviderError("temporary connection failure", retryable=True, diagnostics={"error_type": "connection"}),
        product_spec(),
    ], step_limits=FAST_RETRIES)
    system.activate_once(run_id)
    return system, run_id, {}


def retry_exhausted(data_dir):
    system, _, run_id = _system(data_dir, [ProviderError("temporary", retryable=True) for _ in range(3)],
                                step_limits=FAST_RETRIES)
    system.run_until_stop(run_id)
    return system, run_id, {}


def retry_after_too_long(data_dir):
    system, _, run_id = _system(data_dir, [
        ProviderError("rate limited", retryable=True, diagnostics={"retry_after_sec": 60.1}),
        product_spec(),
    ])
    system.run_until_stop(run_id)
    return system, run_id, {}


def _summary(request, text="Product memory: the large file was read; keep the original requirements."):
    return {"id": f"summary-{request.activation_id}-{request.step_id}", "type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": text}]}


def _compaction_system(data_dir, summary: Callable[[Any], ModelResponse], *, step_limits: StepLimits = StepLimits()):
    reads: set[str] = set()

    def respond(request):
        if request.purpose == "compaction":
            return summary(request)
        if request.activation_id not in reads:
            reads.add(request.activation_id)
            identity = f"read-{request.activation_id}-{request.step_id}"
            return ModelResponse(output=[_call(identity, "read_file", {"path": "large.txt"})])
        return product_spec()

    # 窗口按本场景的需要设置：工单 #68 加上 fetch_url 的说明以后固定材料多 346 个 token（三个部门实测），
    # 工单 #1178 给两个提交工具加上 requirement_mapping 的说明以后产品的固定材料再实测多 283 个 token；
    # 工单 #1369 给产品提示加上「合同里的具体值要能指回用户原话」一段，产品的固定材料再实测多 144 个 token
    # （pinned_input_tokens 读 5133 → 5277）；工单 #1659 给 bash 加上一句话那一项参数（工具定义多一项），
    # 三个部门的固定材料各实测多 104 个 token（pinned_input_tokens 读 5271 → 5375）；工单 #1660 加上更新计划
    # 这个主机工具（工具定义与工具清单各多一项），三个部门的固定材料各实测多 277 个 token
    # （pinned_input_tokens 读 5375 → 5652）；此后至工单 #1801 前产品固定材料又增 390 个 token（→ 6042），
    # 工单 #1801 配备 ask_user 工具并补充先探索后提问与互审指引后，产品固定材料再实测多 674 个 token
    # （5652 → 6716，合计 +1064）。几笔都是固定材料的增长，窗口按各笔之和上调，让第一次请求仍然读取大文件、
    # 压缩发生在读取以后，且与既有 compaction_success 事件序列基准保持一致
    system, _, run_id = _system(data_dir, [respond] * 20, step_limits=step_limits,
                                context_window=6000 + 346 + 283 + 144 + 104 + 277 + 1064)
    system.workspace(run_id).write_file("large.txt", "LARGE_TOOL_OUTPUT " * 2200)
    return system, run_id


def compaction_success(data_dir):
    system, run_id = _compaction_system(data_dir, lambda request: ModelResponse(output=[_summary(request)]))
    system.activate_once(run_id)
    return system, run_id, {}


def compaction_failed(data_dir):
    # 整理连续 compaction.stalled_limit 次没有推进，run 进入待恢复（工单 #1238），答「停止事项」时事项以
    # compaction_failed 结束（工单 #1155）：第一次是同一逻辑调用的三次尝试都回未声明的工具调用
    # （工具不执行，尝试用完以后工作请求按未压缩的历史照常发出），之后两次整理各回一次空摘要。
    # 窗口按固定材料的实测 token 数加余量推出，使历史超过压缩阈值而未压缩的工作请求仍放得下。
    task = "build an echo CLI"
    work_counts: dict[str, int] = {}
    compactions = 0

    def respond(request):
        nonlocal compactions
        if request.purpose == "compaction":
            compactions += 1
            if compactions <= 3:
                identity = f"corrupt-{request.activation_id}-{request.step_id}"
                return ModelResponse(output=[_call(identity, "list_files", {})])
            return ModelResponse(output=[_summary(request, "")])
        count = work_counts.get(request.activation_id, 0)
        work_counts[request.activation_id] = count + 1
        identity = f"read-{request.activation_id}-{request.step_id}"
        return ModelResponse(output=[_call(identity, "read_file", {"path": "large.txt"})])

    adapter = FakeAdapter([respond] * 20)
    system = LoopSystem.for_testing(data_dir, adapter, step_limits=FAST_RETRIES)
    measure_id = system.create_run(task, context_window=1_000_000)
    run_id = system.create_run(task, context_window=pinned_input_tokens(system, measure_id) + 1600)
    system.workspace(run_id).write_file("large.txt", "TOOL_OUTPUT " * 340)
    blocked = system.run_until_stop(run_id)
    assert blocked.status == "running", blocked.error
    _answer_open_decision(system, "stop", reason="compaction_failed")
    finished = system.run_until_stop(run_id)
    assert (finished.status, finished.stop_reason) == ("failed", "compaction_failed"), finished.error
    return system, run_id, {}


def invalid_tool_arguments(data_dir):
    system, _, run_id = _system(data_dir, [
        ModelResponse(output=[_call("call-truncated", "search", '{"pattern": "def add", "path": ')]),
        product_spec(),
    ])
    system.activate_once(run_id)
    return system, run_id, {}


def ask_answer_with_spec_revision(data_dir):
    # 单步驱动（工单 #1061）：质检关注的成果里「PRD 被接纳」也算新的工作，产品在分支里修订 PRD 就是
    # PRD 的一个新版本，因此它会让质检在工程交付之前就开始一轮。同时运行时这一轮落在交付之前还是之后
    # 由两个会话的先后决定：落在交付之前时它装配到的材料里没有交付，放行被拒绝，要等交付到达再开一轮
    # （脚本里只有两轮，第三轮没有脚本，运行以 provider_error 失败）；落在交付之后时当轮就放行。
    # 本场景覆盖的是询问、PRD 修订与交付，质检的预测性探索由 concurrent_departments 覆盖，所以这里
    # 按单步驱动：产品提交 PRD、工程询问并交付、质检核验放行，轮次与事件序列固定（工单 #469）。
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [
            ask_turn("product", "Should output be uppercase?", background="Clarification needed", expected="Specification update"),
            _deliver(),
        ],
        "product:ask": [
            answer_turn("Yes, print in uppercase.",
                        requirements=["print the given argument in uppercase to stdout"],
                        change_record={"changed": ["print the given argument in uppercase to stdout"],
                                       "retained": ["single file implementation"]}),
        ],
        "quality": [_judgement(), _release()],
    })
    system.activate_once(run_id)  # 产品提交 PRD
    system.activate_once(run_id)  # 工程询问产品，收到修订后的 PRD 与新合同，接着交付
    system.activate_once(run_id)  # 质检交独立判断（工单 #358：判断一轮）
    system.activate_once(run_id)  # 质检核验并放行（判断一轮结束以后再核验一轮）
    assert system.project(run_id).status == "done"
    return system, run_id, {}


def ask_branch_exhausted(data_dir):
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [
            ask_turn("product", "Should output be uppercase?", background="Clarification needed", expected="Specification update"),
            _deliver(),
        ],
        "product:ask": [
            ModelResponse(output=[_call("ans-err", "answer", {"answer": ""})]),
        ],
        "quality": [_explore(), _judgement(), _release()],
    }, step_limits=StepLimits(max_model_steps=4, department_max_model_steps={"product": 1}))
    system.run_until_stop(run_id)
    return system, run_id, {}


def guidance_answered(data_dir):
    # 指导独占的一轮用文字回答结束（工单 #1037、#1038）：工程先交付，指导到达时它已在等待工作，
    # 关注的成果里只有这段指导；这一轮正常结束时主机写已回答（工单 #1039）
    system, adapter, run_id = _system(data_dir, {"product": [product_spec()],
                                                 "engineering": [_deliver()],
                                                 "quality": [_explore(), _judgement(), _release()]})
    system.activate_once(run_id)
    system.activate_once(run_id)
    system.add_guidance(run_id, "engineering", "请说明当前错误输出边界，无需改文件。")
    adapter.scripts["engineering"].append(guidance_reply("当前合同已覆盖该边界，无需变更。"))
    system.run_until_stop(run_id)
    return system, run_id, {}


def proposal_rejected(data_dir):
    # 产品的脚本两轮（工单 #1061）：第一轮缺少目标被拒绝，第二轮补上目标（要求与验收标准不变），
    # 拒绝原因作为 validation_feedback 进入第二轮。原来只给了一轮，第二轮没有脚本，运行以
    # provider_error 结束，基准记的就是这个结局，与下面 covers 写的「修正后接纳，走完交付与放行」不符。
    # 修正的那一轮按请求里的当前 PRD 填依据版本（product_spec_turn）：还没有接纳过 PRD 时依据为空。
    system, _, run_id = _system(data_dir, {
        "product": [{"kind": "product_spec", "goal": "", "requirements": ["print the argument"],
                     "acceptance_criteria": ["prints it"]},
                    product_spec_turn(goal="print the argument", requirements=["print the argument"],
                                      acceptance=["prints it"])],
        "engineering": [_deliver()],
        "quality": [_explore(), _judgement(), _release()],
    })
    system.run_until_stop(run_id)
    return system, run_id, {}


def quality_rework(data_dir):
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [
            _deliver(),
            delivery_turn("handled arguments with spaces", files={"src/echo.py": "import sys\nprint(' '.join(sys.argv[1:]))\n"},
                          checks=CHECKS),
        ],
        "quality": [
            _explore(),
            _judgement(),
            review_turn("rework_engineering", "the output misses a trailing newline check", checks=CHECKS,
                        defects=[{"severity": "major", "summary": "no check covers an argument with spaces"}]),
            _judgement(),
            _release("the rework passed the checks"),
        ],
    })
    system.run_until_stop(run_id)
    return system, run_id, {}


def stop_command(data_dir):
    system, _, run_id = _system(data_dir, _handoff_script())
    system.activate_once(run_id)
    system.add_input(run_id, "/stop")
    system.run_until_stop(run_id)
    return system, run_id, {}


def cancel_during_model_call(data_dir):
    holder: dict[str, Any] = {}

    def cancel_then_deliver(request):
        holder["system"].cancel(request.run_id)
        return _deliver()

    system, _, run_id = _system(data_dir, {"product": [product_spec()],
                                           "engineering": [cancel_then_deliver],
                                           "quality": [_explore()]})
    holder["system"] = system
    system.run_until_stop(run_id)
    return system, run_id, {}


def time_limit(data_dir):
    # 限制留出 3 秒，请求之前的装配在负载高时也不会用完它；模型调用本身等待到限制之后
    def slow_spec(request):
        time.sleep(3.2)
        return product_spec()

    system, _, run_id = _system(data_dir, {"product": [slow_spec],
                                           "engineering": [_deliver()],
                                           "quality": [_explore(), _judgement(), _release()]},
                                run_time_limit_sec=3)
    system.run_until_stop(run_id)
    return system, run_id, {}


def model_steps_exhausted(data_dir):
    def list_files(request):
        identity = f"list-{request.activation_id}-{request.step_id}"
        return ModelResponse(output=[_call(identity, "list_files", {})])

    system, _, run_id = _system(data_dir, [list_files] * 3, step_limits=StepLimits(max_model_steps=3))
    system.run_until_stop(run_id)
    return system, run_id, {}


def context_overflow(data_dir):
    system, _, run_id = _system(data_dir, [product_spec()], context_window=1500)
    system.run_until_stop(run_id)
    return system, run_id, {}


def history_exceeds_the_window(data_dir):
    # 固定材料放得下；激活第一步的部门工作消息再次带上整段原始意图，加上部门历史以后超过窗口，
    # 摘要请求也放不下，运行以 compaction_failed 结束，没有模型调用。
    # 窗口按固定材料的实测 token 数加余量推出，不写死数字（测试分层 docs/design/test-pyramid.md「测试的写法」中「测试不决定产品的文字」）。
    # 余量的可行区间由实测确定：低于下界时错误变成「固定材料放不下摘要」，
    # 高于上界时摘要请求放得下，运行会真的调用模型（适配器脚本耗尽）。
    # 摘要请求里没有工具清单（固定材料里有），加一个工具时固定材料与窗口一起变大、摘要请求不变，
    # 可行区间因此整体下移；工单 #1171 加上 read_external_source 以后按实测重定：
    # 1664 落在下界（Pinned context leaves insufficient room…），1920 起摘要求得下（模型被调用），
    # 取中间的 1792，与基准记录的失败说明一致。
    task = "build an echo CLI. " + "Keep the requirement text. " * 370
    adapter = FakeAdapter([product_spec()])
    system = LoopSystem.for_testing(data_dir, adapter)
    measure_id = system.create_run(task, context_window=1_000_000)
    # 测量 run 与真实 run 共用同一个 data_dir：调用目标按事项窗口逐次安装（orchestrator.py:1162），
    # 后建的 run 用自己 create_run 时声明的窗口，两者互不影响。
    pinned = pinned_input_tokens(system, measure_id)
    run_id = system.create_run(task, context_window=pinned + 1792)
    system.run_until_stop(run_id)
    return system, run_id, {}


def no_tool_call_pause(data_dir):
    replies = [FakeTurn(transcript=f"第 {index} 次只回复文字") for index in range(1, 5)]
    system, _, run_id = _system(data_dir, replies)
    system.run_until_stop(run_id)
    return system, run_id, {}


def bash_is_not_a_check_receipt(data_dir):
    def submit(call, identity):
        return _call(identity, "submit_delivery",
                     {"summary": "echo CLI", "check_names": ["unit-tests"],
                      "basis_product_spec_hash": _current_spec_hash(call)})

    def first(call):
        return ModelResponse(output=[_call("write-1", "write_file", {"path": "src/echo.py", "content": ECHO}),
                                     _call("command-1", "bash", {"command": python_command("src/echo.py", "hello")}),
                                     submit(call, "submit-1")])

    def second(call):
        return ModelResponse(output=[_call("check-2", "run_check", {"name": "unit-tests",
                                                                    "command": python_command("src/echo.py", "hello")}),
                                     _call("write-2", "write_file", {"path": "src/echo.py", "content": ECHO + "\n"}),
                                     submit(call, "submit-2")])

    def third(call):
        return ModelResponse(output=[_call("check-3", "run_check", {"name": "unit-tests",
                                                                    "command": python_command("src/echo.py", "hello")}),
                                     submit(call, "submit-3")])

    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [first, second, third],
        "quality": [_explore(), _judgement(), _release("verified the delivered echo CLI")],
    })
    system.run_until_stop(run_id)
    return system, run_id, {}


def _running(label: str, *, delay_sec: float = 0.0) -> str:
    # 运行中的进程（argv 的一项）：输出一行，在第一个参数给出的位置写下标记文件以后一直等待
    # delay_sec 大于零时先等这么久再写标记：取消因此落在别的会话这一轮工作结束以后，
    # 事件序列不依赖取消落在别的会话的哪一步（工单 #557）
    # 等的时间要够慢的运行机上一个会话走完一轮（那一轮里有一次 Git 提交），这里取 5 秒
    return (f"import pathlib, sys, time; print('{label} started', flush=True); "
            f"time.sleep({delay_sec}); "
            "pathlib.Path(sys.argv[1]).write_text('running'); time.sleep(60)")


def _cancel_when_running(system: LoopSystem, run_id: str, marker) -> threading.Thread:
    # 进程写下标记文件（确实在运行）以后，另一个线程取消运行
    def cancel() -> None:
        for _ in range(1200):
            if marker.exists():
                break
            time.sleep(0.05)
        system.cancel(run_id)

    canceller = threading.Thread(target=cancel)
    canceller.start()
    return canceller


def cancel_while_check_runs(data_dir):
    # 标记文件的路径写成正斜杠形式，规整以后各平台相同
    # 标记文件在检查开始一秒以后写下：取消发生在质检那一轮工作结束以后，
    # 事件序列不依赖取消落在别的会话的哪一步（工单 #557，与 cancel_while_bash_runs 同一做法）
    marker = (data_dir / "check-running").as_posix()
    command = python_snippet(_running("check", delay_sec=5)) + f' "{marker}"'
    def deliver(call):
        return ModelResponse(output=[_call("write-1", "write_file", {"path": "src/echo.py", "content": ECHO}),
                                     _call("check-1", "run_check", {"name": "smoke", "command": command}),
                                     _call("submit-1", "submit_delivery",
                                           {"summary": "echo CLI", "check_names": ["smoke"],
                                            "basis_product_spec_hash": _current_spec_hash(call)})])
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [deliver],
        "quality": [_explore()],
    })
    canceller = _cancel_when_running(system, run_id, data_dir / "check-running")
    system.run_until_stop(run_id)
    canceller.join(60)
    return system, run_id, {}


def cancel_while_bash_runs(data_dir):
    marker = (data_dir / "command-running").as_posix()
    # 标记文件在命令开始五秒以后写下：取消发生在别的会话这一轮工作结束以后，
    # 事件序列不依赖取消落在别的会话的哪一步（工单 #557，与 cancel_while_check_runs 同一做法；
    # 五秒要够慢的运行机上一个会话走完一轮）
    command = f"echo command started; sleep 5; printf running > \"{marker}\"; sleep 60"
    def deliver(call):
        return ModelResponse(output=[_call("command-1", "bash", {"command": command}),
                                     _call("submit-1", "submit_delivery",
                                           {"summary": "echo CLI", "check_names": ["smoke"],
                                            "basis_product_spec_hash": _current_spec_hash(call)})])
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [deliver],
        "quality": [_explore()],
    })
    canceller = _cancel_when_running(system, run_id, data_dir / "command-running")
    system.run_until_stop(run_id)
    canceller.join(60)
    return system, run_id, {}


# 真实 Provider 模块：三个部门绑定同一个本机 HTTP 服务，服务按部门回放脚本中的工具调用
def _http_scenario(protocol: str):
    def run(data_dir):
        state = {"product": 0, "engineering": 0, "quality": 0}

        def responder(body):
            # 同时运行的会话各自取用自己的脚本（工单 #557）：按请求里的工具分派到部门，
            # 不按请求的先后顺序
            department = request_department(body)
            index = state[department]
            state[department] += 1
            script = http_script(body)[department]
            if index >= len(script):
                # 脚本用完说明驱动比脚本多跑了一轮（工单 #1061 的同一条护栏）：
                # 明确回一个说清原因的错误，不让异常落在 HTTP 处理里——异常会让连接凭空断掉，
                # Provider 把它记成「模型服务连不上」，一次夹具的意外就此变成事件序列基准里
                # 一条依赖上游可达性的失败（工单 #1371）
                message = json.dumps({"error": {"message": f"script exhausted: {department} request #{index}"}},
                                     ensure_ascii=False)
                return 500, "application/json", [message.encode("utf-8")]
            calls = script[index]
            return 200, "text/event-stream", [HTTP_REPLIES[protocol](reply_index(department, index), calls)]

        server, _capture, base = serve(responder)
        try:
            system, run_id = provider_system(data_dir, base, protocol)
            system.run_until_stop(run_id)
        finally:
            server.shutdown()
            server.server_close()
        # 这一组场景声明的是「走完交接与放行」（场景的 covers）：没有走到放行就是夹具或环境出了问题，
        # 在比对基准以前就失败，避免把一次失败的运行写进基准（工单 #1371）
        projection = system.project(run_id)
        assert (projection.status, projection.stop_reason) == ("done", "released"), (
            f"场景 {protocol} 没有走完交接与放行：status={projection.status} "
            f"stop_reason={projection.stop_reason} error={projection.error}")
        return system, run_id, {base: "<provider>"}

    return run


# 真实 Provider 模块的失败、重试与取消：测试内启动的 HTTP 服务（ScriptedProvider）按请求顺序执行回复脚本
def _held(provider: ScriptedProvider, _handler: BaseHTTPRequestHandler) -> None:
    # 收到请求以后一直不回复，直到场景结束
    provider.held.set()
    provider.release.wait(60)


def _cancel_while_provider_holds(protocol: str):
    def run(data_dir):
        provider = ScriptedProvider([_held])
        try:
            system, run_id = provider_system(data_dir, provider.base, protocol)

            def cancel_when_held() -> None:
                provider.held.wait(60)
                system.cancel(run_id)

            canceller = threading.Thread(target=cancel_when_held)
            canceller.start()
            system.run_until_stop(run_id)
            canceller.join(60)
        finally:
            provider.close()
        return system, run_id, {provider.base: "<provider>"}

    return run


def _failure_then_success(protocol: str, first, *, timeout_sec: float = 20.0,
                          step_limits: StepLimits = FAST_RETRIES):
    def run(data_dir):
        provider = ScriptedProvider([first, product_spec_reply(protocol)])
        try:
            system, run_id = provider_system(data_dir, provider.base, protocol, timeout_sec=timeout_sec,
                                             step_limits=step_limits)
            system.activate_once(run_id)
        finally:
            provider.close()
        return system, run_id, {provider.base: "<provider>"}

    return run


_UNAVAILABLE_MESSAGE = "Missing configuration: provider credential"


def _answer_open_decision(system: LoopSystem, option: str, *, reason: str = "provider_unavailable") -> str:
    # 只经公开接口回答待恢复：按保存的投影列出未回答的决定请求，经流程编排的回答入口回答
    _position, decisions = saved_decisions(system.store, statuses=("open",))
    assert len(decisions) == 1, [decision.decision_id for decision in decisions]
    [decision] = decisions
    assert (decision.request["kind"], decision.request["blocks"]) == ("model_unavailable", "run")
    assert decision.request["reason"] == reason
    command = Command(str(uuid.uuid4()), "decision.answer", f"sha256:{option}:1", "user:local")
    system.orchestrator.answer_decision(decision.decision_id, option, None, base_version=1, command=command)
    return decision.decision_id


def _request_time_unavailable_script() -> dict[str, list[Any]]:
    # 请求时模型引用不可用：产品规格被接纳以后工程部门的请求被提供方报告为不可用
    return {
        "product": [FakeTurn(proposal=product_spec(), usage=Usage(input_tokens=100, output_tokens=20))],
        "engineering": [ProviderError(_UNAVAILABLE_MESSAGE, reason="provider_unavailable"), _deliver()],
        "quality": [_explore(), _judgement(), _release()],
    }


def _request_time_unavailable_run(data_dir):
    # 工程的失败请求等一个已提交事件，再进入待恢复，保证质检先完成预测性探索。
    # 环境 I/O 移出事件循环后，出现了工程先暂停事项、质检尚未提交 submit_review 的竞态。
    # 本场景核对的是质检无交付的结论被拒绝后，工程请求失败并恢复执行的路径。
    signal = "quality_initial_review_rejected"
    adapter = SignallingAdapter(_request_time_unavailable_script(),
                                waits={("engineering", 0): signal})
    system = LoopSystem.for_testing(data_dir, adapter)
    adapter.watch(system, lambda event: adapter.signals.fire(signal)
                   if event.type == EventType.PROPOSAL_REJECTED and event.department == "quality" else None)
    return system, adapter, system.create_run("build an echo CLI")


def _assert_request_time_unavailable_order(system, adapter, run_id):
    assert not adapter.wait_failures, adapter.wait_failures
    events = system.store.list_events(run_id)
    [quality_rejection] = [event for event in events
                           if event.type == EventType.PROPOSAL_REJECTED and event.department == "quality"]
    [provider_failure] = [event for event in events
                          if event.type == EventType.MODEL_ATTEMPT_FAILED and event.department == "engineering"]
    [decision_request] = [event for event in events if event.type == EventType.DECISION_REQUESTED]
    assert quality_rejection.position < decision_request.position
    assert provider_failure.position < decision_request.position


def request_time_unavailable(data_dir):
    system, adapter, run_id = _request_time_unavailable_run(data_dir)
    blocked = system.run_until_stop(run_id)
    assert blocked.status == "running"
    _assert_request_time_unavailable_order(system, adapter, run_id)
    assert blocked.product_spec is not None
    # 不可用的请求来自工程：决定请求写明提出它的部门（不依赖部门激活的先后，工单 #557）
    _position, open_decisions = saved_decisions(system.store, statuses=("open",))
    assert [item.request["department"] for item in open_decisions] == ["engineering"]
    _answer_open_decision(system, "continue")
    assert system.run_until_stop(run_id).status == "done"
    return system, run_id, {}


def request_time_unavailable_stop(data_dir):
    system, adapter, run_id = _request_time_unavailable_run(data_dir)
    blocked = system.run_until_stop(run_id)
    assert blocked.status == "running"
    _assert_request_time_unavailable_order(system, adapter, run_id)
    _answer_open_decision(system, "stop")
    finished = system.run_until_stop(run_id)
    assert (finished.status, finished.stop_reason) == ("failed", "cancelled")
    events = system.store.list_events(run_id)
    assert [event.type for event in events[-2:]] == [EventType.DECISION_ANSWERED, EventType.RUN_FAILED]
    return system, run_id, {}


def request_time_unavailable_cancel(data_dir):
    system, adapter, run_id = _request_time_unavailable_run(data_dir)
    blocked = system.run_until_stop(run_id)
    assert blocked.status == "running"
    _assert_request_time_unavailable_order(system, adapter, run_id)
    _position, decisions = saved_decisions(system.store, statuses=("open",))
    assert len(decisions) == 1
    cancelled = system.cancel(run_id)
    assert (cancelled.status, cancelled.stop_reason) == ("failed", "cancelled")
    events = system.store.list_events(run_id)
    assert [event.type for event in events[-2:]] == [EventType.DECISION_WITHDRAWN, EventType.RUN_FAILED]
    _position, withdrawn = saved_decisions(system.store, statuses=("withdrawn",))
    assert [decision.decision_id for decision in withdrawn] == [decisions[0].decision_id]
    end = system.store.end_position()
    command = Command(str(uuid.uuid4()), "decision.answer", "sha256:continue:1", "user:local")
    with pytest.raises(DecisionClosed):
        system.orchestrator.answer_decision(decisions[0].decision_id, "continue", None, base_version=1,
                                            command=command)
    assert system.store.end_position() == end
    _position, still_withdrawn = saved_decisions(system.store, statuses=("withdrawn",))
    assert [decision.decision_id for decision in still_withdrawn] == [decisions[0].decision_id]
    return system, run_id, {}


class _FlakyAvailabilityAdapter(FakeAdapter):
    # 激活开始时的可用性检查分支：先报告模型引用不可用，回答待恢复以后恢复可用
    def __init__(self, script: Sequence[Any] | None = None) -> None:
        super().__init__(script)
        self.flaky = True

    def availability(self) -> Availability:
        if self.flaky:
            return Availability(False, "provider_unavailable", _UNAVAILABLE_MESSAGE)
        return Availability(True)


def activation_start_unavailable(data_dir):
    adapter = _FlakyAvailabilityAdapter({"product": [product_spec()],
                                          "engineering": [_deliver()],
                                          "quality": [_explore(), _judgement(), _release()]})
    system = LoopSystem.for_testing(data_dir, adapter)
    run_id = system.create_run("build an echo CLI")
    blocked = system.run_until_stop(run_id)
    # 模型服务在激活开始时不可用：产品还没有开始一轮工作，它按关注的成果等着（工单 #556）
    assert (has_new_work(blocked, "product"), blocked.status) == (True, "running")
    assert len(adapter.invocations) == 0
    adapter.flaky = False
    _answer_open_decision(system, "continue")
    assert system.run_until_stop(run_id).status == "done"
    return system, run_id, {}


def _credential_rejected_then_continue(protocol: str, first):
    # 真实本地 Provider 上游拒绝凭据（HTTP 401）：第一次请求记为不可重试的 provider_unavailable 进入待恢复，
    # 回答继续执行以后走完交接与放行；成功回复按部门回放交接脚本（工单 #557：同时运行的会话各自取用自己的）
    def run(data_dir):
        replies = [first]
        counters = {"product": 0, "engineering": 0, "quality": 0}

        def after_rejection(provider, handler):
            # 提交依据的版本取自这次请求装配好的部门材料（ScriptedProvider 把请求正文挂在处理机上：
            # 同时运行的会话各自发请求，不能拿最后收到的请求当作这次请求）
            body = handler.body
            department = request_department(body)
            index = counters[department]
            counters[department] += 1
            calls = http_script(body)[department][index]
            send_reply(handler, 200, "text/event-stream",
                       HTTP_REPLIES[protocol](reply_index(department, index), calls))

        replies.extend(after_rejection for _ in range(5))
        provider = ScriptedProvider(replies)
        try:
            system, run_id = provider_system(data_dir, provider.base, protocol)
            blocked = system.run_until_stop(run_id)
            assert blocked.status == "running"
            _answer_open_decision(system, "continue")
            finished = system.run_until_stop(run_id)
            assert finished.status == "done"
        finally:
            provider.close()
        return system, run_id, {provider.base: "<provider>"}

    return run


def concurrent_departments(data_dir):
    # 一个事项里多个会话同时运行（工单 #557）：PRD 被接纳以后工程与质检各开始一轮工作，
    # 各自一个会话；工程写文件的同时质检按 PRD 起草测试用例，测试材料保存为一个版本；
    # 交付到达以后质检开始新一轮工作，从这份交付重建检查工作区，核验并放行。
    system, _, run_id = _system(data_dir, {
        "product": [product_spec()],
        "engineering": [_deliver()],
        "quality": [_explore(), _judgement(), _release()],
    })
    system.run_until_stop(run_id)
    return system, run_id, {}


SCENARIOS: dict[str, Scenario] = {
    "concurrent_departments": Scenario(
        "一个事项里工程与质检同时运行：PRD 被接纳以后两个部门各开始一轮工作，工程写文件的同时质检起草测试用例；交付到达以后质检开始新一轮工作，核验并放行。",
        concurrent_departments),
    "handoff_release": Scenario(
        "一次成功的提交与部门交接：产品提交规格，工程直接写文件、运行检查并提交交付，质检运行检查后放行，运行结束于 DONE。",
        handoff_release),
    "retry_then_success": Scenario(
        "模型调用失败一次（可重试）：记录失败的尝试与重试安排，同一个逻辑调用的第二次尝试成功，产品规格被接纳。",
        retry_then_success),
    "retry_exhausted": Scenario(
        "可重试的失败连续三次，尝试次数用完，运行以 provider_error 失败。",
        retry_exhausted),
    "retry_after_too_long": Scenario(
        "提供方要求的 Retry-After（60.1 秒）超过最大等待（60 秒）：不等待、不重试，运行以 retry_after_too_long 失败。",
        retry_after_too_long),
    "compaction_success": Scenario(
        "读取大文件后上下文接近窗口：先发出没有工具的压缩请求，摘要记为压缩检查点，之后的工作请求带着摘要继续，产品规格被接纳。",
        compaction_success),
    "compaction_failed": Scenario(
        "整理连续三次没有推进：先是同一逻辑调用的三次尝试都回未声明的工具调用（工具不执行，"
        "工作请求按未压缩的历史照常发出），之后两次整理各回一次空摘要，达到 compaction.stalled_limit 时 "
        "run 进入待恢复、发出待恢复的决定请求（reason 为 compaction_failed，说明写明连续的次数与最后一次的"
        "原因）；答「停止事项」时事项以 compaction_failed 结束。",
        compaction_failed),
    "invalid_tool_arguments": Scenario(
        "模型给出无法解析的工具参数：工具不启动，错误作为工具结果返回模型，记入历史的参数换成 {}；下一步提交成功。",
        invalid_tool_arguments),
    "ask_answer_with_spec_revision": Scenario(
        "工程询问产品，产品在分支里修订 PRD 并回答，工程收到回答与 PRD 新版本，接着交付，质检核验后放行"
        "（单步驱动，工单 #1061；质检的预测性探索在 concurrent_departments 覆盖）。",
        ask_answer_with_spec_revision),
    "ask_branch_exhausted": Scenario(
        "分支达到上限时以没能回答结束（unable），提问方收到原因后接着工作，事项运行到放行。",
        ask_branch_exhausted),
    "guidance_answered": Scenario(
        "产品规格接纳后工程交付；用户随后给工程部门写指导，指导进入它的一轮工作（标记已进入输入），"
        "这一轮只有指导、以文字回答结束，主机在这一轮结束时写已回答，之后放行。",
        guidance_answered),
    "proposal_rejected": Scenario(
        "产品规格缺少目标被控制层拒绝，拒绝原因作为 validation_feedback 进入下一次激活，修正后接纳，走完交付与放行。",
        proposal_rejected),
    "quality_rework": Scenario(
        "质检以 rework_engineering 退回并附缺陷，工程部门重新交付，质检再次运行检查后放行。",
        quality_rework),
    "stop_command": Scenario(
        "产品规格接纳后用户输入 /stop：保存原文并取消运行（cancelled），不再激活部门。",
        stop_command),
    "cancel_during_model_call": Scenario(
        "工程部门的模型调用进行中用户取消运行：这次调用尝试记为已取消（cancelled），它的回答不进入历史，运行以 cancelled 结束，不再激活部门。",
        cancel_during_model_call),
    "time_limit": Scenario(
        "产品部门的模型调用期间运行时间用完（限制 3 秒）：已给出的工具调用记为跳过，运行以 time_limit 失败。",
        time_limit),
    "model_steps_exhausted": Scenario(
        "一次激活内模型步数用完（最大步数 3）：每一步都只调用只读工具而没有提交，运行以 model_steps_exhausted 暂停。",
        model_steps_exhausted),
    "context_overflow": Scenario(
        "固定材料超过上下文窗口（1500）：请求在发送之前判定超限，没有模型调用，运行以 context_overflow 失败。",
        context_overflow),
    "history_exceeds_the_window": Scenario(
        "固定材料放得下，加入部门历史以后超过上下文窗口（窗口由固定材料的实测 token 数加余量推出）："
        "摘要请求也放不下，运行以 compaction_failed 失败，没有模型调用"
        "（调用目标声明了输出上限，#45 起测试也走调用目标）。",
        history_exceeds_the_window),
    "no_tool_call_pause": Scenario(
        "连续 4 次只回复文字（#47）：前 3 次各追加一条主机提示，第 4 次以 no_tool_call 暂停运行。",
        no_tool_call_pause),
    "bash_is_not_a_check_receipt": Scenario(
        "只运行 bash 就提交交付被拒绝（#103）；运行检查后又修改文件再次被拒绝；重新调用 run_check 后交付被接纳，质检放行。",
        bash_is_not_a_check_receipt),
    "cancel_while_check_runs": Scenario(
        "工程部门的检查进程运行中另一个线程取消运行：运行以 cancelled 结束；检查的进程树结束，回执记为已取消"
        "（exit 130，带截至结束时的输出），之后的提交记为跳过，不再激活部门。",
        cancel_while_check_runs),
    "cancel_while_bash_runs": Scenario(
        "工程部门的 bash 命令运行中另一个线程取消运行：运行以 cancelled 结束；命令的进程树结束，回执记为已取消"
        "（status cancelled、exit 130，带截至结束时的输出），之后的提交记为跳过，不再激活部门。",
        cancel_while_bash_runs),
    "http_responses_handoff": Scenario(
        "经真实 Provider 模块与测试内启动的 HTTP 服务（Responses 协议）走完交接与放行：记录序列化请求、流式进度、响应与用量。",
        _http_scenario("responses")),
    "http_chat_handoff": Scenario(
        "经真实 Provider 模块与测试内启动的 HTTP 服务（Chat Completions 协议）走完交接与放行：记录序列化请求、流式进度与用量。",
        _http_scenario("chat_completions")),
    "http_messages_handoff": Scenario(
        "经真实 Provider 模块与测试内启动的 HTTP 服务（Messages 协议）走完交接与放行：记录序列化请求、流式进度与用量。",
        _http_scenario("messages")),
    "http_responses_cancel_while_provider_holds": Scenario(
        "经真实 Provider 模块（Responses 协议）：服务端收到产品部门的请求后一直不回复，另一个线程取消运行："
        "这次调用尝试记为已取消（cancelled），运行以 cancelled 结束，不再激活部门。",
        _cancel_while_provider_holds("responses")),
    "http_responses_stream_broken_then_success": Scenario(
        "经真实 Provider 模块（Responses 协议）：流式回复送出 response.created 与一条输出之后连接中途断开："
        "已收到的输出只作为审计记录，不进入重试请求，失败可重试，第二次尝试成功，产品规格被接纳。",
        _failure_then_success("responses", BROKEN_STREAMS["responses"])),
    "activation_start_unavailable": Scenario(
        "激活开始时模型引用不可用：可用性检查不通过时没有模型调用，run 停在这次请求之前进入待恢复；"
        "恢复可用以后回答继续执行，走完交接与放行。",
        activation_start_unavailable),
    "request_time_unavailable": Scenario(
        "请求时提供方报告模型引用不可用：工程部门的请求记为不可重试的 provider_unavailable 进入待恢复，"
        "run 停在这次请求之前；回答继续执行以后从这次请求接着进行，走完交付与放行。",
        request_time_unavailable),
    "http_responses_credential_rejected_then_continue": Scenario(
        "经真实 Provider 模块（Responses 协议）：第一次请求被上游拒绝凭据（HTTP 401）："
        "记为不可重试的 provider_unavailable 进入待恢复；回答继续执行以后走完交接与放行。",
        _credential_rejected_then_continue("responses", _http_error(401, "invalid_api_key"))),
    "http_chat_credential_rejected_then_continue": Scenario(
        "经真实 Provider 模块（Chat Completions 协议）：第一次请求被上游拒绝凭据（HTTP 401）："
        "记为不可重试的 provider_unavailable 进入待恢复；回答继续执行以后走完交接与放行。",
        _credential_rejected_then_continue("chat_completions", _http_error(401, "invalid_api_key"))),
    "http_messages_credential_rejected_then_continue": Scenario(
        "经真实 Provider 模块（Messages 协议）：第一次请求被上游拒绝凭据（HTTP 401）："
        "记为不可重试的 provider_unavailable 进入待恢复；回答继续执行以后走完交接与放行。",
        _credential_rejected_then_continue("messages", _messages_credential_rejected)),
    "request_time_unavailable_stop": Scenario(
        "请求时模型引用不可用进入待恢复以后回答停止事项：回答与运行结束在同一个事务中写入，"
        "运行以 cancelled 结束，不再调用模型。",
        request_time_unavailable_stop),
    "request_time_unavailable_cancel": Scenario(
        "请求时模型引用不可用进入待恢复以后取消运行：未回答的决定请求被撤销，运行以 cancelled 结束；"
        "此后的回答被拒绝，不再写入。",
        request_time_unavailable_cancel),
}

