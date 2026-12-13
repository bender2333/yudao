# 成果驱动的收紧检查（应用层）：路由交给内核的收紧检查的实现（工单 #1095）。
#
# 内核的通用检查（流版本、执行权、运行状态、边界、工具许可、提案合同）通过以后，在同一个写入事务里问这里一次；
# 结果只有三种：通过、拒绝（写明原因）、等待（写入口按安全节点等，工单 #561）。这里只做成果驱动特有的检查，
# 它读的是成果的当前内容与应用状态，不是内核的通用规则：
#   - 这个部门此刻能提交哪些种类（按调度算出来的当前工作），以及请求里提供哪些工具；
#   - 询问分支的工具限制与回问深度（工单 #473）；
#   - 工作依据里的输入版本（工单 #964）、放行等产品处理完输入（工单 #561）；
#   - 探索轮不能交质检结论、放行用当前质检测试材料；
#   - 按 PRD 内容的检查：每条要求覆盖一次、有效决定逐条保留或退役、「设计中，未实施」的边界不是现有缺陷。
# 它不能放行内核已经拒绝的东西：内核先判，这里只收窄。换一份收紧检查（另一种路由）时整体换掉这一份，
# 内核不改。
#
# S2c（工单 #1098）：六种成果驱动的形状检查（原 validation.py 的 _validate_schema）与成果内容的组装也在这里。
# 通过时 submission 一并给出成果的内容（Tightened.content），内核在它之外盖统一字段、算内容摘要、写接纳事件；
# 路由不组装的种类不给内容，内核按提案的参数当内容写通用的接纳事件。

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from .actions import TreeFacts
from .adjudication import ask_chain_decision, ask_chain_max_depth
from .watched_outputs import (DELIVERY_SIGNALS, delivery_feedback, has_new_work, input_department, is_working,
                              proposal_kinds_for)
from .contracts import normalize_scope
from .coverage import (baseline_open_records, baseline_records, changed_criteria, coverage_report,
                       criterion_is_executable, method_is_executable,
                       open_criteria)
from .definitions import DEFINITIONS, Definitions
from .feedback import Feedback, FeedbackPhase, ReviewSignal
from .kernel_events import BASELINE_STATUSES, QA_METHODS, QA_RESULTS, QA_VERDICTS, accepted
from .models import TERMINAL_STATUSES, Event, EventType, ProductSpec, RunProjection
from .tools import in_force, offers_with_input, proposal_kind, proposal_kinds, tool_action, tools_for
from . import tightening_contract
from .validation import ConditionOutcome, FieldError, TightenRequest, Tightened, evaluate_conditions

# 建档时写进边界条目的标记（工单 #346）：这条边界是设计里描述、代码尚未实现的能力，
# 不是现有行为，质检的结论不能把它记成 existing_defect
DESIGN_PENDING_MARK = "设计中，未实施"

ANSWER_ONLY_IN_BRANCH = "answer tool is only available in an ask branch session"
BRANCH_CANNOT_WRITE = "The branch session cannot modify files in the running workspace"
BRANCH_CANNOT_DELIVER = "The branch session cannot submit delivery"
BRANCH_CANNOT_REVIEW = "The branch session cannot submit QA review"
BRANCH_CANNOT_ASK_USER = "The branch session cannot ask the user directly"
# 放行要等发给产品的输入处理完（部门指导 docs/design/department-guidance.md「放行怎么等」，工单 #561）：等不等、为什么等是这一份收紧检查的
# 判断与说明（工单 #1456），内核只把原因交回部门
PENDING_INPUT_RELEASE = ("New user input has not been handled yet; the release is judged after the round that "
                         "received it has ended.")
# 一轮没有正常结束的两种状态：暂停与失败（取消、上限、运行时间用完都落在这两种里）。
# 正常结束包括事项随这一轮完成（done）：那一轮结束时状态还是 running（部门指导 docs/design/department-guidance.md「处理结果与来源」）
_NOT_A_NORMAL_ROUND_END = frozenset({"paused", "failed"})


def pending_product_input(projection: RunProjection, events: list[Event],
                          *, definitions: Definitions | None = None) -> bool:
    """发给收输入的部门的输入里，还有没处理完的：核验角色的放行等它处理完再裁决
    （部门指导 docs/design/department-guidance.md「放行怎么等」、「处理结果与来源」，工单 #561）。

    「处理完」只有一个说法：收到这条输入的那一轮主线工作正常结束了。输入进入模型输入时由这一轮的工作消息
    （部门输入事件）或者装配好的请求（上下文清单里的输入版本）记下，一轮正常结束时由轮结束事件接上；
    取消、暂停、上限与运行时间用完不算正常结束，事项已结束当作处理完。

    不用 ``processed_input_version``：它只在 PRD 被接纳时前进，一个决定不改 PRD 时永远不前进，
    放行会一直等。只看接输入的那个部门：用户输入（``input_version``）与发给它的指导（它的「已回答」读的是同一件事）。
    哪个部门接输入取自定义里事项的来源写明的那个部门，不写部门名（工单 #1455；#1391 起从定义读，
    此前是关注用户输入的那一个）。
    """
    department = input_department(definitions)
    if projection.status in TERMINAL_STATUSES:
        return False
    inputs = [item.version for item in projection.inputs]
    guidance = [item.id for item in projection.department_guidance if item.department == department]
    if not inputs and not guidance:
        return False
    branches = set(projection.branch_sessions)
    # 收输入的部门这一次主线工作收到的输入与指导：进入模型输入时的版本与指导编号，按激活归在一起
    entered: dict[str, tuple[int, set[str]]] = {}
    for event in events:
        if event.department != department or event.session_id in branches:
            continue
        payload = event.payload or {}
        activation_id = str(payload.get("activation_id") or "")
        if not activation_id:
            continue
        version, ids = entered.get(activation_id, (0, set()))
        if event.type in (EventType.DEPARTMENT_INPUT, EventType.CONTEXT_ASSEMBLED):
            version = max(version, int(payload.get("input_version") or 0))
        elif event.type == EventType.DEPARTMENT_GUIDANCE_APPLIED:
            ids = ids | {str(item) for item in payload.get("guidance_ids") or []}
        entered[activation_id] = (version, ids)
    processed_inputs = 0
    processed_guidance: set[str] = set()
    for event in events:
        if event.type != EventType.ACTIVATION_FINISHED or event.department != department:
            continue
        if event.session_id in branches or event.state_after in _NOT_A_NORMAL_ROUND_END:
            continue
        payload = event.payload or {}
        version, ids = entered.get(str(payload.get("activation_id") or ""), (0, set()))
        processed_inputs = max(processed_inputs, version)
        processed_guidance |= ids
    return (any(version > processed_inputs for version in inputs)
            or any(item not in processed_guidance for item in guidance))


def marked_boundaries(spec: ProductSpec | None) -> list[str]:
    # 带标记的边界条目（工单 #346）：条目文字含标记串
    return [] if spec is None else [item for item in spec.boundaries if DESIGN_PENDING_MARK in item]


def _covers_marked_boundary(requirement: str, spec: ProductSpec | None) -> bool:
    # 结论指向的要求与某条带标记的边界条目是同一项能力：条目可以带说明文字，两者方向都可能是包含
    return any(item == requirement or item in requirement or requirement in item
               for item in marked_boundaries(spec))


def allowed_proposal_kinds(projection: RunProjection, department: str,
                           *, definitions: Definitions | None = None) -> set[str]:
    # 部门此刻能提交的提案种类：正在工作的部门、或者有新工作可以开始的部门，按调度算出来的种类。
    # 部门与种类都按交进来的那份定义算（工单 #1098）：事项所用定义里的部门与提案种类，
    # 不是模块加载时的那一份
    definition = in_force(definitions)
    if projection.status in TERMINAL_STATUSES or department not in definition.departments:
        return set()
    if is_working(projection, department) or has_new_work(projection, department, definition):
        return proposal_kinds(department, projection.kind, definitions=definition)
    return set()


def tool_error(projection: RunProjection, department: str, name: str, args: dict[str, object],
               *, definitions: Definitions | None = None) -> str | None:
    # 这个工具是不是这个部门此刻能做的提交；「这个工具提交的是提案」也按事项所用的那份定义判（工单 #1098）
    kind = proposal_kind(name, definitions=definitions)
    if kind is not None and kind not in allowed_proposal_kinds(projection, department,
                                                              definitions=definitions):
        return "This proposal is not permitted in the current department work."
    return None


def _is_write(name: str, definitions: Definitions | None = None) -> bool:
    return tool_action(name, definitions=definitions) == "write"


def _is_release_submission(department: str, name: str, args: dict[str, object],
                           *, definitions: Definitions | None = None) -> bool:
    # 只有核验角色的放行（submit_review，结论是 release）等输入处理完；它提交缺陷记录不等（工单 #561）。
    # 谁是核验角色取自定义里的核验声明，不写部门名（工单 #1391）
    return in_force(definitions).is_verifier(department) and name == "submit_review" \
        and args.get("verdict") == "release"


def _branch_answer_only(department: str) -> str:
    # 能交要求的部门在询问分支里只能回答：部门编号取自定义，按句首大写填进说明里（工单 #1391）
    name = department[:1].upper() + department[1:]
    return f"{name} ask branch can only submit answer"


class WatchedOutputsTightening:
    # 成果驱动的收紧检查：默认路由（watched_outputs）的检查，换路由时整体换掉这一份
    CONTRACT_VERSION = tightening_contract.CURRENT_VERSION

    def kinds(self, request: TightenRequest) -> set[str]:
        # 这个部门此刻能提交的提案种类。能交要求的部门在回答一次询问时可以修订 PRD（循环结构 docs/design/department-loop.md「回答能做什么」），
        # 谁能交要求按提案合同判断，不写部门名（工单 #1391）；
        # 同时运行的会话让待回答的询问不止一条（工单 #557）：看的是还有哪些询问等着这个部门回答
        projection, department, definitions = request.state, request.department, request.definitions
        allowed = allowed_proposal_kinds(projection, department, definitions=definitions)
        if ("product_spec" in proposal_kinds_for(department, projection.kind, definitions)
                and any(ask.get("recipient") == department for ask in projection.ask_stack)):
            allowed = allowed | {"product_spec"}
        return allowed

    def offered(self, request: TightenRequest) -> list[str]:
        # 请求中提供给模型的工具：按这一轮的工作与询问分支取舍，再按调用目标的输入方式去掉需要图像输入的工具
        projection, department = request.state, request.department
        definitions = request.definitions
        available = tools_for(department, projection.kind, definitions=definitions)
        if projection.ask_by_branch(request.session_id) is not None:
            # 询问分支里：可以回答；层数允许时可以回问；不能写工作区、不能提交提案、不能向用户提问（工单 #473、#1799）
            chain_allowed, _ = ask_chain_decision(projection.ask_position(request.session_id), ask_chain_max_depth())
            nested = ["ask"] if chain_allowed else []
            if "product_spec" in proposal_kinds_for(department, projection.kind, definitions):
                # 能交要求的部门在分支里只能回答（修订要求随回答交上，不走提交类工具）。
                # 更新计划是记录类主机工具（工单 #1660）：不是提案、也不写工作区，分支里照样能写下来
                return ["answer", "update_plan"] + nested
            allowed = [name for name in available
                       if name not in ("ask", "ask_user") and not _is_write(name, definitions)
                       and proposal_kind(name, definitions=definitions) is None]
            return allowed + ["answer"] + nested
        result = [name for name in offers_with_input(available, request.input_modalities, definitions=definitions)
                  if tool_error(projection, department, name, {}, definitions=definitions) is None]
        return result

    def tool(self, request: TightenRequest) -> Tightened:
        # 一次工具调用的收紧检查：输入版本、询问分支、部门此刻能交的种类、放行等输入处理完
        projection, department = request.state, request.department
        definitions = request.definitions
        call = request.tool or {}
        name = call.get("name")
        args = call.get("args") or {}
        if proposal_kind(name, definitions=definitions) is not None and request.basis is not None \
                and projection.input_version != request.basis.input_version:
            # 正式成果要等模型看见新输入以后再提交（工单 #964）：模型还没有看到这条输入，这次提交推迟到下一步
            return Tightened(reason=(
                "new user input arrived and has not entered this session's model input yet; "
                "this proposal is not accepted now. Read the work_notification of the next step, then submit again"
            ), deferred=True)
        branch = self._branch_permission(projection, request.session_id, department, name, definitions)
        if branch is not None:
            return branch
        reason = tool_error(projection, department, name, args, definitions=definitions)
        if reason:
            return Tightened(reason=reason)
        # 放行要等发给收输入的部门的输入处理完（部门指导 docs/design/department-guidance.md「放行怎么等」，工单 #561）：还有没处理完的
        # 输入时，这一次调用在安全节点上等，醒来以后按此刻的 PRD 与交付重新做许可。只有核验角色的放行等，
        # 缺陷记录不等；还没有交付的预测性探索也不等：没有可以放行的交付，这次提交本来就只会被拒绝
        if (_is_release_submission(department, name, args, definitions=definitions)
                and projection.delivery_spec is not None
                and pending_product_input(projection, list(request.events), definitions=definitions)):
            return Tightened(wait=True)
        return Tightened()

    def _branch_permission(self, projection: RunProjection, session_id: str | None, department: str,
                           name: str, definitions: Definitions | None = None) -> Tightened | None:
        # 分支会话的许可按会话判定：这个会话是不是某个询问的分支（工单 #473 的嵌套询问）。
        # 同一个部门的主线会话与分支会话是两回事，只有分支会话受分支的约束。
        if projection.ask_by_branch(session_id) is None:
            if name == "answer":
                return Tightened(reason=ANSWER_ONLY_IN_BRANCH)
            return None
        if name == "answer":
            return Tightened(permitted=True)
        if name == "ask":
            # 回问：在被问部门那里另开一个询问分支，层数不超过上限（工单 #473）
            if projection.ask_by_origin(session_id) is not None:
                # 这个会话自己那次询问还没结束：继续这一层，不新开一层
                return None
            allowed, reason = ask_chain_decision(projection.ask_position(session_id), ask_chain_max_depth())
            return None if allowed else Tightened(reason=reason)
        if name == "update_plan":
            # 更新计划是记录类主机工具（工单 #1660）：不提交提案、不写工作区，分支里照样能写下来
            return None
        if name == "ask_user":
            # 询问分支属于主线一轮里的旁支工作，不允许直接向用户提问（工单 #1799）
            return Tightened(reason=BRANCH_CANNOT_ASK_USER)
        if "product_spec" in proposal_kinds_for(department, projection.kind, definitions):
            return Tightened(reason=_branch_answer_only(department))
        if _is_write(name, definitions):
            return Tightened(reason=BRANCH_CANNOT_WRITE)
        if name == "submit_delivery":
            return Tightened(reason=BRANCH_CANNOT_DELIVER)
        if name == "submit_review":
            return Tightened(reason=BRANCH_CANNOT_REVIEW)
        if proposal_kind(name, definitions=definitions) is not None:
            return Tightened(reason=f"The branch session cannot submit proposal {name}")
        return None

    # 这一版路由自己组装的成果种类：其余种类（第二种路由带来的新种类）只按提案的参数当内容，
    # 形状由带它来的那份定义给出，这里不判（S2c，工单 #1098，docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」）
    BUILDERS = {
        "product_spec": "_product_spec",
        "product_decision": "_product_decision",
        "delivery_spec": "_delivery",
        "qa_review": "_review",
        "structure": "_structure",
        "baseline_review": "_baseline_review",
        "independent_judgement": "_independent_judgement",
    }

    def submission(self, request: TightenRequest) -> Tightened:
        # 一次提案提交的检查与内容组装（S2c，工单 #1098，docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」「成果的内容由路由组装」）：
        # 先按种类查提案的形状，再按成果的内容判、把成果的内容组装出来。路由不组装的种类不给内容——
        # 内核按提案的参数当内容，照常写通用的接纳事件。内核不再按成果种类写分支
        proposal = request.proposal
        if not isinstance(proposal, dict):
            return Tightened()
        name = self.BUILDERS.get(str(proposal.get("kind")))
        if name is None:
            return Tightened()
        errors = _schema_errors(str(proposal.get("kind")), proposal)
        if errors:
            return Tightened(errors=tuple(errors))
        return getattr(self, name)(request)

    def _conditions(self, kind: str, request: TightenRequest) -> ConditionOutcome:
        # 提案合同里的通用条件：条件是内核的数据与核对（evaluate_conditions），由这里在需要的地方问一次，
        # 结果既是拒绝的理由，也是组装内容时要用的检查回执（docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」）
        return evaluate_conditions(kind, department=request.department, proposal=request.proposal or {},
                                   minimal=request.minimal, facts=request.facts,
                                   definitions=request.definitions)

    def _product_spec(self, request: TightenRequest) -> Tightened:
        # 输入版本、修订说明、有效决定逐条处置都是成果驱动的检查：PRD 是读内容才能判断的对象（docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」）。
        # 输入版本最先判（新输入还没进产品这一轮时只报这一条），修订说明与有效决定排在通用条件之后，
        # 与搬动以前各条报错的先后一致。输入版本是成果的内容，不进最小投影，由这里并进内容给回（S1d）
        projection = request.state
        proposal = request.proposal or {}
        if projection.input_version != projection.product_work_input_version:
            return Tightened(errors=(FieldError(
                "input_version",
                f"new user input must enter {request.department} work before requirements can be accepted"),))
        outcome = self._conditions("product_spec", request)
        if outcome.errors:
            return Tightened(errors=tuple(outcome.errors))
        errors: list[FieldError] = []
        if projection.product_spec is not None and proposal.get("change_record") is None:
            errors.append(FieldError("change_record", "a revised ProductSpec must explain changed, retained, and retired "
                                                      "behavior and its rationale"))
        # 有效决定逐条处置：每条当前有效的决定都要在这一版里明确保留、并入或退役一次
        active_hashes = {item.content_hash for item in projection.effective_decisions}
        declared = [item["decision_hash"] for item in proposal.get("decision_changes", [])]
        if set(declared) != active_hashes or len(declared) != len(active_hashes):
            errors.append(FieldError("decision_changes", "explicitly retain, integrate, or retire every current decision "
                                                          "exactly once"))
        if errors:
            return Tightened(errors=tuple(errors))
        # PRD 被接纳以后由关注的成果决定下一个谁工作（工单 #556）：这里不再写阶段迁移
        return Tightened(content={**_product_payload(proposal), "input_version": int(projection.input_version)})

    def _product_decision(self, request: TightenRequest) -> Tightened:
        if request.minimal.artifact("product_spec") is None:
            return Tightened(errors=(FieldError(
                "product_spec", "a decision requires an active ProductSpec"),))
        outcome = self._conditions("product_decision", request)
        if outcome.errors:
            return Tightened(errors=tuple(outcome.errors))
        # 产品决定按内容去重：内容与摘要都由通用条件给出，内核不重算（工单 #1098）
        return Tightened(content=dict(outcome.content or {}), content_hash=outcome.content_hash)

    def _delivery(self, request: TightenRequest) -> Tightened:
        minimal, facts = request.minimal, request.facts
        proposal = request.proposal or {}
        spec_hash = minimal.artifact_hash("product_spec")
        if spec_hash is None:
            return Tightened(errors=(FieldError("product_spec", "no active ProductSpec"),))
        contract_hash = minimal.artifact_hash("contract")
        if contract_hash is None:
            return Tightened(errors=(FieldError(
                "effective_contract", "delivery requires a current effective contract"),))
        # 依据版本与检查回执由合同里的通用条件核对：绑定当前 ProductSpec 与合同、来自这一轮
        outcome = self._conditions("delivery_spec", request)
        if outcome.errors:
            return Tightened(errors=tuple(outcome.errors))
        # 交付的文件清单由主机从封存的交付快照得出：公开树的全部文件，按路径排序（工单 #677）。
        # 工程不再填清单——三份真实交付的清单只写了「这次改的那个文件」，用户按清单下载拿不全成果。
        files = sorted(item.replace("\\", "/") for item in facts.files)
        checks = [outcome.receipts[name] for name in proposal["check_names"] if name in outcome.receipts]
        content: dict[str, Any] = {
            "summary": proposal["summary"].strip(),
            "files": files,
            "check_names": list(proposal["check_names"]),
            "checks": checks,
            "known_risks": [item.strip() for item in proposal.get("known_risks", [])],
            "product_spec_hash": spec_hash,
            "effective_contract_hash": contract_hash,
            "code_tree_digest": facts.digest,
        }
        launch = _launch_content(proposal.get("launch"))
        if launch is not None:
            # 启动方式属于交付说明的事实部分（工单 #148）：随 delivery_accepted 写出，旧交付没有这一项
            content["launch"] = launch
        # 没有核验角色核验交付时，这一版交付被接纳即结束事项（薄驱动按路由给出的结束原因记作开环完成）
        return Tightened(content=content, ends_run=in_force(request.definitions).is_open_loop("delivery_spec"))

    def _review(self, request: TightenRequest) -> Tightened:
        # 核验角色的结论是对当前交付的核验（循环结构 docs/design/department-loop.md「各职能在什么时候工作」）：这一轮开始时没有交付就没有可以核验的对象；
        # 放行要用它当前的测试材料；提交事务里再判一次输入有没有处理完（工具许可之后、提交之前新输入到达）。
        # 部门名取自定义：这一轮正是提交结论的那个部门在做核验（工单 #1391）
        minimal, facts = request.minimal, request.facts
        projection = request.state
        department = request.department
        proposal = request.proposal or {}
        spec_hash = minimal.artifact_hash("product_spec")
        if spec_hash is None:
            return Tightened(errors=(FieldError("product_spec", "no active ProductSpec"),))
        # 预测性探索的一轮（工单 #557）没有交付，提交结论在这里被拒绝
        if projection.department_bases.get(department) is not None \
                and projection.department_delivery_bases.get(department) is None:
            return Tightened(errors=(FieldError("delivery_spec", "this work has no delivery to review"),))
        delivery_hash = minimal.artifact_hash("delivery_spec")
        if delivery_hash is None:
            return Tightened(errors=(FieldError("delivery_spec", "no active DeliverySpec"),))
        contract_hash = minimal.artifact_hash("contract")
        if contract_hash is None:
            return Tightened(errors=(FieldError(
                "effective_contract", f"{department} review requires a current contract"),))
        # 依据版本、交付绑定的当前版本、工作区的树与检查回执都由合同里的通用条件核对（docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」），
        # 提出评价的部门与交付的作者部门分开也由通用条件核对（基础规则 3）
        outcome = self._conditions("qa_review", request)
        errors: list[FieldError] = list(outcome.errors)
        check_names, name_errors = _qa_check_names(proposal)
        errors.extend(name_errors)
        bound_checks = [outcome.receipts[name] for name in check_names if name in outcome.receipts]
        verdict = proposal["verdict"]
        if verdict == "release":
            if any(item["exit_code"] != 0 for item in bound_checks):
                errors.append(FieldError("checks", f"release requires all {department} checks to exit 0"))
            if not bound_checks:
                errors.append(FieldError(
                    "checks", f"release requires {department}-run evidence bound to the current snapshot"))
            # 放行只比较提交角色自己的当前检查材料。
            materials = projection.check_materials(department, lambda: request.events)
            materials_hash = None if materials is None else materials.content_hash
            if any(item.get("qa_tests_hash") != materials_hash for item in bound_checks):
                errors.append(FieldError("checks", "测试材料已经改变，用当前的测试材料重新运行检查"))
        # 逐条结论（验证的独立性 docs/design/independent-verification.md「检验覆盖与开环」、「口径」，工单 #151）在前面这些检查通过以后才判：
        # 覆盖当前 ProductSpec 的全部验收条件、可执行检验的 passed 至少一个本轮核验回执、放行的三条规则
        criteria: list[dict[str, Any]] = []
        # 试用用例（工单 #1180）：引用它的条目按用例与步骤核对，三个数按步骤分类算
        cases = trial_case_records(projection)
        case_steps = trial_case_steps(projection)
        if not errors:
            criteria, criteria_errors = _qa_criteria(proposal)
            errors.extend(criteria_errors)
            if not errors:
                errors.extend(_criteria_coverage_errors(criteria, projection, outcome.receipts, department))
                errors.extend(_criteria_evidence_errors(criteria, department))
                errors.extend(_trial_case_errors(criteria, projection, department=department,
                                                 spec_hash=spec_hash, snapshot_hash=facts.digest))
                if verdict == "release":
                    errors.extend(_release_criteria_errors(criteria, case_steps))
                if verdict == "cannot_verify":
                    errors.extend(_cannot_verify_criteria_errors(criteria))
        # 先判断后看解释的门（docs/design/independent-verification.md「先判断后看解释」，工单 #358）与引用校验（工单 #1190）：提交结论前这份交付必须已有
        # 独立判断事件，结论引用的是这一条判断——它对这个交付与这一版 PRD、写在这份交付被接纳之后，
        # 并且它的逐条结论覆盖当前 PRD 的全部验收条件。字段级错误写明缺什么、哪一条不符
        judgement = None
        if not errors:
            judgement, reference_errors = _qa_judgement(
                proposal, request.events, projection, delivery_hash, spec_hash, department)
            errors.extend(reference_errors)
        # 改判（docs/design/independent-verification.md「先判断后看解释」，工单 #1190）：判断与结论不一致的条目逐条写明改判理由，缺了被拒绝；
        # 改判的条数随放行记录写进事实，以后算解释翻转率时从这里取
        if not errors and judgement is not None:
            errors.extend(_judgement_change_errors(criteria, judgement))
        source_audit, source_audit_errors = _qa_source_audit(proposal)
        if not errors:
            errors.extend(source_audit_errors)
        if not errors and source_audit:
            errors.extend(_source_audit_criteria_errors(source_audit, projection))
        if not errors and judgement is not None:
            errors.extend(_source_audit_release_errors(source_audit, judgement, verdict))
        # 基线必须属于当前核验角色、合同与交付；不能用另一核验者的回执满足放行门。
        # 同一角色在较早独立判断轮完成的基线检查可复用，但必须绑定完全相同的成果版本。
        bindings = {"product_spec": spec_hash, "contract": contract_hash, "delivery_spec": delivery_hash}
        baseline = baseline_records(
            [receipt for receipt in facts.checks
             if receipt.department == department and receipt.baseline and receipt.binds(bindings)],
            sorted({name for row in criteria for name in row["checks"]}),
        )
        if not errors:
            errors.extend(_missing_baseline_release_errors(criteria, baseline, verdict))
        defects, defect_errors = _qa_defects(proposal)
        errors.extend(defect_errors)
        if errors:
            return Tightened(errors=tuple(errors))
        # 放行要等发给产品的输入处理完（部门指导 docs/design/department-guidance.md「放行怎么等」，工单 #561）：在提交事务里再判一次。
        # 谁收输入按这个事项所用的那份定义取（工单 #1509），接输入的部门由事项的来源写明（工单 #1455），
        # 不按进程加载的默认定义
        if request.commit and verdict == "release" \
                and pending_product_input(projection, list(request.events), definitions=request.definitions):
            return Tightened(wait=True, reason=PENDING_INPUT_RELEASE)
        # 单个角色的结论不等于事项放行；按当前版本复合各角色的结论。
        feedback = _pending_delivery_feedback(projection, delivery_hash, department, request.definitions)
        if feedback is None:
            return Tightened(errors=(FieldError("delivery_spec", "this delivery is not waiting for your conclusion"),))
        after_review = feedback.observe([ReviewSignal(department, delivery_hash, DELIVERY_SIGNALS[verdict])])
        changed = changed_criteria((judgement.payload or {}).get("criteria") or [], criteria)
        activation = minimal.rounds.get(department)
        review_content: dict[str, Any] = {
            "product_spec_hash": spec_hash,
            "effective_contract_hash": contract_hash,
            "delivery_spec_hash": delivery_hash,
            "code_snapshot_hash": facts.digest,
            "verdict": verdict,
            "rationale": proposal["rationale"].strip(),
            "checks": bound_checks,
            "defects": defects,
            # 逐条结论带判断的结果与改判理由（工单 #1190）：同一条记录里看得出改了哪几条、为什么
            "criteria": _criteria_with_judgement(criteria, judgement),
            # 结论引用的独立判断事件（工单 #1190）：以后算解释翻转率时按这一对事件取
            "judgement_event": judgement.event_id,
            # 放行记录一次算好三个数（docs/design/independent-verification.md「口径」第 4 点）：查询与画面读这个数，不重新计算；
            # 改判的条数随它写进放行记录（工单 #1190）。baseline_valid 随三个数一起算好
            "coverage": coverage_report(criteria, changed=len(changed), cases=case_steps,
                                        baseline=baseline),
            "open_criteria": open_criteria(criteria, case_steps),
            # 基线明细：命令检查的条目逐条写基线结果——失败（计入覆盖）、通过、
            # 缺少回执与无法运行都不计入，放行记录里看得到
            "baseline_checks": baseline_open_records(criteria, baseline),
            # 逐条结论引用的检查回执身份：那次 run_check 的输出工件引用（说明工件的引用由接纳时补在它前面）
            "evidence_refs": _check_evidence_refs(criteria, request.events, department, activation),
        }
        if source_audit:
            review_content["source_audit"] = source_audit
        return Tightened(content=review_content, ends_run=after_review.phase == FeedbackPhase.RELEASED)

    def _independent_judgement(self, request: TightenRequest) -> Tightened:
        # 独立判断的提交（验证的独立性 docs/design/independent-verification.md「先判断后看解释」，工单 #358）：核验角色在只看事实的上下文里
        # 对当前交付的每条验收条件写出判断（#151 逐条结论的形状），经写入口写成事实。
        # 它不是成果：没有结论、缺陷与检查回执的绑定——判断只依据主机已经给出的回执引用检查名，
        # 每条引用的检查名仍是本次激活里绑定当前快照、ProductSpec 与交付的核验回执（事实通道不变）。
        # 依据版本（当前的 PRD 与交付）在这里核对：判断必须是对当前交付的判断
        minimal, facts = request.minimal, request.facts
        projection = request.state
        department = request.department
        proposal = request.proposal or {}
        spec_hash = minimal.artifact_hash("product_spec")
        if spec_hash is None:
            return Tightened(errors=(FieldError("product_spec", "no active ProductSpec"),))
        delivery_hash = minimal.artifact_hash("delivery_spec")
        if delivery_hash is None:
            return Tightened(errors=(FieldError("delivery_spec", "independent judgement requires a current delivery"),))
        # 预测性探索的一轮（工单 #557）没有交付：独立判断无从谈起
        if projection.department_bases.get(department) is not None \
                and projection.department_delivery_bases.get(department) is None:
            return Tightened(errors=(FieldError("delivery_spec", "this work has no delivery to review"),))
        criteria, criteria_errors = _qa_criteria(proposal)
        errors: list[FieldError] = list(criteria_errors)
        source_audit, source_audit_errors = _qa_source_audit(proposal)
        errors.extend(source_audit_errors)
        if not errors:
            outcome = self._conditions("independent_judgement", request)
            errors.extend(outcome.errors)
        if not errors:
            # 逐条结论必须覆盖当前 ProductSpec 的全部验收条件，引用的检查名是本次激活的核验回执
            errors.extend(_criteria_coverage_errors(criteria, projection, outcome.receipts, department))
            if source_audit:
                errors.extend(_source_audit_criteria_errors(source_audit, projection))
        if errors:
            return Tightened(errors=tuple(errors))
        if _pending_delivery_feedback(projection, delivery_hash, department, request.definitions) is None:
            return Tightened(errors=(FieldError("delivery_spec", "this delivery is not waiting for your conclusion"),))
        # 同一个核验角色只能对当前交付交一次独立判断。
        if _judgement_exists(request.events, delivery_hash, department):
            return Tightened(errors=(FieldError(
                "kind", "an independent judgement for the current delivery is already committed"),))
        judgement_content: dict[str, Any] = {
            "product_spec_hash": spec_hash,
            "delivery_spec_hash": delivery_hash,
            "checks": list(proposal.get("checks") or []),
            "criteria_count": len(criteria),
            # 判断没有「改判理由」（#1190 的字段只属于结论）：这一项不进判断事件
            "criteria": [{key: value for key, value in row.items() if key != "change_reason"} for row in criteria],
        }
        if source_audit:
            judgement_content["source_audit"] = source_audit
        return Tightened(content=judgement_content)

    def _structure(self, request: TightenRequest) -> Tightened:
        # 现有结构说明（docs/design/existing-project-onboarding.md docs/design/existing-project-onboarding.md「工程：现有结构说明」）：构建与测试的每一项都要有本次
        # 激活中绑定当前快照与当前初始 PRD 的 run_check 回执，退出状态照实记录（不要求为 0）；建档中工作区的树不变。
        # 树与回执由合同里的通用条件核对（docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」）
        minimal, facts = request.minimal, request.facts
        proposal = request.proposal or {}
        spec_hash = minimal.artifact_hash("product_spec")
        if spec_hash is None:
            return Tightened(errors=(FieldError("product_spec", "no active ProductSpec"),))
        outcome = self._conditions("structure", request)
        errors: list[FieldError] = list(outcome.errors)
        for index, item in enumerate(proposal["modules"]):
            errors.extend(_location_errors(f"modules[{index}].path", [item["path"]], facts))
        for index, item in enumerate(proposal["entry_points"]):
            errors.extend(_location_errors(f"entry_points[{index}].path", [item["path"]], facts))
        for index, item in enumerate(proposal["requirement_locations"]):
            errors.extend(_location_errors(f"requirement_locations[{index}].locations", item["locations"], facts))
        # 每条要求覆盖一次读的是 PRD 的内容
        errors.extend(_requirement_location_errors(request))
        if errors:
            return Tightened(errors=tuple(errors))
        build_and_test = []
        for item in proposal["build_and_test"]:
            name = item["name"].strip()
            build_and_test.append({**item, "name": name, "purpose": item["purpose"].strip(),
                                   "command": item["command"].strip(), "receipt": outcome.receipts[name]})
        return Tightened(content={
            "overall": proposal["overall"].strip(),
            "modules": [{"path": item["path"].strip(), "responsibility": item["responsibility"].strip()}
                        for item in proposal["modules"]],
            "entry_points": [{"kind": item["kind"], "path": item["path"].strip(), "how_to_run": item["how_to_run"].strip()}
                             for item in proposal["entry_points"]],
            "build_and_test": build_and_test,
            "requirement_locations": [{"requirement": item["requirement"].strip(),
                                       "locations": [path.strip() for path in item["locations"]]}
                                      for item in proposal["requirement_locations"]],
            "conventions": [item.strip() for item in proposal.get("conventions", [])],
            "product_spec_hash": spec_hash,
            "code_tree_digest": facts.digest,
        })

    def _baseline_review(self, request: TightenRequest) -> Tightened:
        # 基线核验（docs/design/existing-project-onboarding.md docs/design/existing-project-onboarding.md「质检：基线核验」）：逐条结论覆盖初始 PRD 的每条要求，
        # 基线检查绑定当前快照与当前 ProductSpec，退出状态不为 0 的检查都有说明；这里不使用普通事项的放行规则。
        # 结构说明对应当前 PRD、工作区的树与检查回执由合同里的通用条件核对（docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」）
        minimal, facts = request.minimal, request.facts
        proposal = request.proposal or {}
        spec_hash = minimal.artifact_hash("product_spec")
        if spec_hash is None:
            return Tightened(errors=(FieldError("product_spec", "no active ProductSpec"),))
        structure = minimal.artifact("structure")
        outcome = self._conditions("baseline_review", request)
        errors: list[FieldError] = list(outcome.errors)
        check_names, name_errors = _qa_check_names(proposal)
        errors.extend(name_errors)
        bound: dict[str, dict[str, Any]] = {name: outcome.receipts[name] for name in check_names
                                            if name in outcome.receipts}
        conclusions, conclusion_errors = _baseline_conclusions(proposal, bound, facts)
        errors.extend(conclusion_errors)
        # 标「设计中，未实施」的边界不是现有行为，不能记为现有缺陷，逐条结论覆盖每条要求：都读 PRD 的内容
        errors.extend(_baseline_requirement_errors(request))
        omissions, omission_errors = _baseline_omission_records(proposal, facts)
        errors.extend(omission_errors)
        failed = sorted(name for name, receipt in bound.items() if receipt["exit_code"] != 0)
        referenced = {item["evidence"] for item in conclusions if item["status"] == "existing_defect"}
        explained = {item["check"] for item in proposal.get("other_failures", []) if isinstance(item, dict)}
        for item in proposal.get("other_failures", []):
            name = item.get("check") if isinstance(item, dict) else None
            if name not in bound:
                errors.append(FieldError("other_failures", f"other_failures must name a baseline check: {name!r}"))
            elif bound[name]["exit_code"] == 0:
                errors.append(FieldError("other_failures", f"check {name} exited 0; only failing checks need an explanation"))
        unexplained = [name for name in failed if name not in referenced and name not in explained]
        if unexplained:
            errors.append(FieldError("checks", "every failing check must be referenced by an existing_defect conclusion or explained "
                                               f"in other_failures: {unexplained}"))
        verdict = proposal["verdict"]
        unsupported = [item["requirement"] for item in conclusions if item["status"] == "unsupported"]
        if verdict == "consistent" and (unsupported or omissions):
            errors.append(FieldError("verdict", f"consistent requires no unsupported conclusion and no omission; got "
                                               f"{len(unsupported)} unsupported and {len(omissions)} omission(s)"))
        if verdict == "rework_product" and not unsupported and not omissions:
            errors.append(FieldError("verdict", "rework_product requires at least one unsupported conclusion or one omission"))
        if errors:
            return Tightened(errors=tuple(errors))
        # 基线核验的一致结论结束建档事项；要求产品修改时产品开始一轮工作（工单 #556）
        return Tightened(content={
            "verdict": verdict,
            "conclusions": conclusions,
            "omissions": omissions,
            "checks": [bound[name] for name in check_names],
            "other_failures": [{"check": item["check"].strip(), "reason": item["reason"].strip()}
                               for item in proposal.get("other_failures", [])],
            "product_spec_hash": spec_hash,
            "structure_hash": None if structure is None else structure.content_hash,
            "code_snapshot_hash": facts.digest,
        }, ends_run=verdict == "consistent")


def _requirement_location_errors(request: TightenRequest) -> list[FieldError]:
    # 现有结构说明的每条要求都来自当前 PRD，各记一次（读 PRD 内容）
    spec = request.state.product_spec
    if spec is None:
        return []
    requirements = [item.strip() for item in spec.requirements]
    declared = [item["requirement"].strip() for item in (request.proposal or {}).get("requirement_locations", [])]
    errors: list[FieldError] = []
    if len(declared) != len(set(declared)):
        errors.append(FieldError("requirement_locations", "each requirement may be recorded only once"))
    if set(declared) != set(requirements):
        missing = [item for item in requirements if item not in declared]
        extra = [item for item in declared if item not in requirements]
        errors.append(FieldError("requirement_locations",
                                 "requirement_locations must record every requirement of the current ProductSpec "
                                 f"exactly once; missing: {missing or 'none'}; "
                                 f"not in the current ProductSpec: {extra or 'none'}"))
    return errors


def _baseline_requirement_errors(request: TightenRequest) -> list[FieldError]:
    # 带标记的边界条目不是现有行为：要求文档描述而代码尚未实现的能力不记为现有缺陷；
    # 逐条结论覆盖初始 PRD 的每条要求，不许多也不重复——两条都读 PRD 的内容（S1d 从内核搬来，工单 #860）
    spec = request.state.product_spec
    if spec is None:
        return []
    errors: list[FieldError] = []
    conclusions = [item for item in (request.proposal or {}).get("conclusions", []) if isinstance(item, dict)]
    requirements = [item.strip() for item in spec.requirements]
    declared = [str(item.get("requirement", "")).strip() for item in conclusions]
    missing = [item for item in requirements if item not in declared]
    extra = [item for item in declared if item not in requirements]
    if set(declared) != set(requirements):
        errors.append(FieldError(
            "conclusions",
            "conclusions must cover every requirement of the current ProductSpec exactly once; "
            f"missing: {missing or 'none'}; not in the current ProductSpec: {extra or 'none'}",
        ))
    for index, item in enumerate(conclusions):
        if item.get("status") != "existing_defect":
            continue
        if _covers_marked_boundary(str(item.get("requirement", "")).strip(), spec):
            errors.append(FieldError(f"conclusions[{index}].status",
                                     f"a boundary entry marked {DESIGN_PENDING_MARK} is not existing behavior and "
                                     "cannot be an existing_defect; write it into the initial PRD boundaries with "
                                     "that mark"))
    return errors


WATCHED_OUTPUTS = WatchedOutputsTightening()



# ---------------------------------------------------------------------------
# 六种成果驱动的形状检查、按内容的检查与内容组装的辅助函数（S2c，工单 #1098，从 validation.py 搬来）。
# 它们只读提案的内容、最小投影与工作区事实，内核不再调用它们：内核只做通用检查、盖统一字段、算内容摘要。


def _schema_errors(kind: str, proposal: dict[str, Any]) -> list[FieldError]:
    if kind == "product_decision":
        return _require_text(proposal, "statement") + _require_text(proposal, "rationale")
    if kind == "product_spec":
        return _require_text(proposal, "goal") + _require_string_list(proposal, "requirements", min_items=1) + _require_string_list(
            proposal, "acceptance_criteria", min_items=1
        ) + _optional_string_list(proposal, "boundaries") + _optional_string_list(proposal, "constraints") + _optional_string_list(
            proposal, "fatal_conditions"
        ) + _optional_string_list(proposal, "non_goals") + _decision_change_errors(proposal) + _change_record_errors(proposal) + \
        _requirement_mapping_errors(proposal)
    if kind == "delivery_spec":
        return (
            _require_text(proposal, "summary")
            + _require_string_list(proposal, "check_names", min_items=1)
            + _optional_string_list(proposal, "known_risks")
            + _launch_errors(proposal)
        )
    if kind == "qa_review":
        errors = _require_text(proposal, "rationale")
        verdict = proposal.get("verdict")
        if verdict not in QA_VERDICTS:
            errors.append(FieldError("verdict", "verdict must be rework_engineering or release"))
        errors.extend(_qa_defects_errors(proposal))
        errors.extend(_qa_check_name_errors(proposal))
        errors.extend(_qa_criteria_errors(proposal))
        errors.extend(_qa_source_audit(proposal)[1])
        defects = [] if "defects" not in proposal else proposal.get("defects")
        if verdict == "release" and isinstance(defects, list) and defects:
            errors.append(FieldError("defects", "release requires an empty defect list"))
        if verdict == "rework_engineering" and isinstance(defects, list) and not defects:
            errors.append(FieldError("defects", "rework requires at least one defect"))
        return errors
    if kind == "structure":
        return _structure_schema_errors(proposal)
    if kind == "baseline_review":
        return _baseline_review_schema_errors(proposal)
    if kind == "independent_judgement":
        # 独立判断的形状（验证的独立性 docs/design/independent-verification.md「先判断后看解释」，工单 #358）：逐条结论（复用 #151 的核对）
        # 加本次激活的检查名清单；没有结论与缺陷——判断先于解释，这一步不下结论
        return _qa_criteria_errors(proposal) + _qa_check_name_errors(proposal) + _qa_source_audit(proposal)[1]
    return [FieldError("kind", "unknown kind")]




def _structure_schema_errors(proposal: dict[str, Any]) -> list[FieldError]:
    # submit_structure 的参数形状（definitions/tools.json）：五组必填，约定与注意事项可省略
    allowed = {"kind", "overall", "modules", "entry_points", "build_and_test", "requirement_locations", "conventions"}
    errors = [FieldError(str(key), "unknown field") for key in proposal if key not in allowed]
    errors.extend(_require_text(proposal, "overall"))
    errors.extend(_record_list_errors(proposal, "modules", {"path", "responsibility"}, ("path", "responsibility")))
    entry_errors = _record_list_errors(proposal, "entry_points", {"kind", "path", "how_to_run"}, ("kind", "path", "how_to_run"))
    for index, item in enumerate(proposal.get("entry_points", [])):
        if isinstance(item, dict) and item.get("kind") not in {"program", "command_line", "service"}:
            entry_errors.append(FieldError(f"entry_points[{index}].kind", "kind must be program, command_line, or service"))
    errors.extend(entry_errors)
    errors.extend(_record_list_errors(proposal, "build_and_test", {"name", "command", "purpose"}, ("name", "purpose")))
    for index, item in enumerate(proposal.get("build_and_test", [])):
        if isinstance(item, dict):
            errors.extend(FieldError(f"build_and_test[{index}].command", error.message)
                          for error in _require_text(item, "command"))
    errors.extend(_record_list_errors(proposal, "requirement_locations", {"requirement", "locations"},
                                      ("requirement",)))
    for index, item in enumerate(proposal.get("requirement_locations", [])):
        if isinstance(item, dict):
            errors.extend(FieldError(f"requirement_locations[{index}].{error.field}", error.message)
                          for error in _require_string_list(item, "locations", min_items=1))
    for field in ("modules", "entry_points", "build_and_test", "requirement_locations"):
        value = proposal.get(field)
        if isinstance(value, list) and not value:
            errors.append(FieldError(field, f"{field} must contain at least one entry"))
    return errors + _optional_string_list(proposal, "conventions")


def _baseline_review_schema_errors(proposal: dict[str, Any]) -> list[FieldError]:
    # submit_baseline_review 的参数形状（definitions/tools.json）：结论必填，遗漏与其他失败可省略
    allowed = {"kind", "verdict", "conclusions", "omissions", "checks", "other_failures"}
    errors = [FieldError(str(key), "unknown field") for key in proposal if key not in allowed]
    if proposal.get("verdict") not in {"consistent", "rework_product"}:
        errors.append(FieldError("verdict", "verdict must be consistent or rework_product"))
    errors.extend(_record_list_errors(proposal, "conclusions", {"requirement", "status", "evidence"},
                                     ("requirement", "status", "evidence")))
    for index, item in enumerate(proposal.get("conclusions", [])):
        if isinstance(item, dict) and item.get("status") not in BASELINE_STATUSES:
            errors.append(FieldError(f"conclusions[{index}].status",
                                     "status must be verified, read_only, existing_defect, or unsupported"))
    conclusions = proposal.get("conclusions")
    if isinstance(conclusions, list) and not conclusions:
        errors.append(FieldError("conclusions", "conclusions must cover every requirement of the initial PRD"))
    errors.extend(_qa_check_name_errors(proposal))
    errors.extend(_record_list_errors(proposal, "omissions", {"capability", "location"}, ("capability", "location"),
                                      required_field=False))
    errors.extend(_record_list_errors(proposal, "other_failures", {"check", "reason"}, ("check", "reason"),
                                      required_field=False))
    return errors


def _record_list_errors(proposal: dict[str, Any], field: str, allowed: set[str], texts: tuple[str, ...],
                       *, required_field: bool = True) -> list[FieldError]:
    # 对象清单的通用形状校验：多余的字段名、必填的文字字段；argv 与 locations 这类字符串清单由调用方另行校验
    value = proposal.get(field)
    if value is None and not required_field:
        if field in proposal:
            proposal[field] = []
        return []
    if not isinstance(value, list):
        return [FieldError(field, f"{field} must be a list of objects")]
    errors: list[FieldError] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            errors.append(FieldError(f"{field}[{index}]", f"{field} items must be objects"))
            continue
        errors.extend(FieldError(f"{field}[{index}].{key}", "unknown field")
                      for key in item if key not in allowed)
        for name in texts:
            errors.extend(FieldError(f"{field}[{index}].{error.field}", error.message)
                          for error in _require_text(item, name))
    return errors


def _location_errors(field: str, values: list[Any], facts: TreeFacts) -> list[FieldError]:
    # 结构说明里写出的位置必须是工作区公开树中真实存在的路径（文件或目录前缀）
    errors: list[FieldError] = []
    for value in values:
        if not isinstance(value, str) or not value.strip():
            errors.append(FieldError(field, "locations must be non-empty workspace-relative strings"))
            continue
        try:
            relative = normalize_scope(value)
        except ValueError:
            errors.append(FieldError(field, f"invalid workspace location: {value!r}"))
            continue
        errors.extend([] if _location_known(relative, facts) else
                      [FieldError(field, f"unknown workspace location: {value!r}")])
    return errors


def _location_known(relative: str, facts: TreeFacts) -> bool:
    if relative == ".":
        return True
    if relative.endswith("/"):
        return any(item.startswith(relative) for item in facts.files)
    return any(item == relative or item.startswith(relative + "/") for item in facts.files)


def _baseline_conclusions(proposal: dict[str, Any], bound: dict[str, dict[str, Any]],
                          facts: TreeFacts) -> tuple[list[dict[str, str]], list[FieldError]]:
    # 每条结论的依据按状态检查。逐条结论覆盖初始 PRD 的每条要求读的是 PRD 的内容，
    # 不在这里：由路由的收紧检查核对（S1d，工单 #860）
    declared = [item["requirement"].strip() for item in proposal["conclusions"]]
    errors: list[FieldError] = []
    if len(declared) != len(set(declared)):
        errors.append(FieldError("conclusions", "each requirement may carry only one conclusion"))
    conclusions: list[dict[str, str]] = []
    for index, item in enumerate(proposal["conclusions"]):
        requirement, status, evidence = item["requirement"].strip(), item["status"], item["evidence"].strip()
        field = f"conclusions[{index}].evidence"
        if status == "verified":
            errors.extend(_check_evidence_error(field, evidence, bound, expect_exit=0,
                                                label="verified requires evidence naming a passing baseline check"))
        elif status == "read_only":
            if not _location_known(evidence.replace("\\", "/"), facts):
                errors.append(FieldError(field, "read_only requires evidence naming a location in the snapshot"))
        elif status == "existing_defect":
            errors.extend(_check_evidence_error(field, evidence, bound, expect_exit=None,
                                                label="existing_defect requires evidence naming a failing baseline check"))
        elif status == "unsupported":
            if evidence in bound:
                errors.append(FieldError(field, "unsupported must not name a baseline check; it states that nothing supports "
                                                "the requirement"))
            elif evidence.lower() in {"none", "n/a", "no basis", ""}:
                errors.append(FieldError(field, "unsupported must state why code, documentation and tests none of them support "
                                                 "the requirement"))
        conclusions.append({"requirement": requirement, "status": status, "evidence": evidence})
    return conclusions, errors


def _check_evidence_error(field: str, evidence: str, bound: dict[str, dict[str, Any]], *, expect_exit: int | None,
                         label: str) -> list[FieldError]:
    # 结论的依据指向本次激活中真实运行过的基线检查；verified 要求退出状态为 0，existing_defect 要求不为 0
    if evidence not in bound:
        if expect_exit is None:
            return [FieldError(field, "existing_defect requires evidence naming a baseline check run in this activation")]
        return [FieldError(field, label)]
    exit_code = bound[evidence]["exit_code"]
    if expect_exit is not None and exit_code != expect_exit:
        return [FieldError(field, f"check {evidence} exited {exit_code}; {label}")]
    if expect_exit is None and exit_code == 0:
        return [FieldError(field, f"check {evidence} exited 0; {label}")]
    return []


def _baseline_omission_records(proposal: dict[str, Any], facts: TreeFacts) -> tuple[list[dict[str, str]], list[FieldError]]:
    # 遗漏必须写出仓库中真实存在的所在
    errors: list[FieldError] = []
    records: list[dict[str, str]] = []
    for index, item in enumerate(proposal.get("omissions", [])):
        capability, location = item["capability"].strip(), item["location"].strip()
        records.append({"capability": capability, "location": location})
        errors.extend(_location_errors(f"omissions[{index}].location", [location], facts))
    return records, errors


def _product_payload(proposal: dict[str, Any]) -> dict[str, Any]:
    return {
        "goal": proposal["goal"].strip(),
        "requirements": [item.strip() for item in proposal["requirements"]],
        "boundaries": [item.strip() for item in proposal.get("boundaries", [])],
        "constraints": [item.strip() for item in proposal.get("constraints", [])],
        "acceptance_criteria": [item.strip() for item in proposal["acceptance_criteria"]],
        "requirement_mapping": _requirement_mapping(proposal)[0],
        "fatal_conditions": [item.strip() for item in proposal.get("fatal_conditions", [])],
        "non_goals": [item.strip() for item in proposal.get("non_goals", [])],
        "decision_changes": [{"decision_hash": item["decision_hash"], "disposition": item["disposition"],
                              "rationale": item["rationale"].strip()} for item in proposal.get("decision_changes", [])],
        "change_record": None if proposal.get("change_record") is None else {
            **{field: [item.strip() for item in proposal["change_record"][field]] for field in ("changed", "retained", "retired")},
            "rationale": proposal["change_record"]["rationale"].strip(),
        },
    }


def _change_record_errors(proposal: dict[str, Any]) -> list[FieldError]:
    record = proposal.get("change_record")
    if record is None:
        return []
    if not isinstance(record, dict):
        return [FieldError("change_record", "change_record must describe changed, retained, and retired behavior and rationale")]
    errors = _require_text(record, "rationale")
    for field in ("changed", "retained", "retired"):
        errors.extend(_require_string_list(record, field, min_items=0))
    return [FieldError(f"change_record.{item.field}", item.message) for item in errors]


def _decision_change_errors(proposal: dict[str, Any]) -> list[FieldError]:
    changes = proposal.get("decision_changes", [])
    if not isinstance(changes, list):
        return [FieldError("decision_changes", "decision_changes must be a list")]
    errors = []
    for index, item in enumerate(changes):
        if not isinstance(item, dict):
            errors.append(FieldError(f"decision_changes[{index}]", "each earlier decision requires a disposition and rationale"))
            continue
        errors.extend(FieldError(f"decision_changes[{index}].{error.field}", error.message)
                      for error in _require_text(item, "decision_hash") + _require_text(item, "rationale"))
        if item.get("disposition") not in {"retain", "integrate", "retire"}:
            errors.append(FieldError(f"decision_changes[{index}].disposition", "disposition must be retain, integrate, or retire"))
    return errors


def _qa_check_name_errors(proposal: dict[str, Any]) -> list[FieldError]:
    return _qa_check_names(proposal)[1]


def _qa_check_names(proposal: dict[str, Any]) -> tuple[list[str], list[FieldError]]:
    raw = proposal["checks"] if "checks" in proposal else proposal.get("check_names", [])
    if raw is None or not isinstance(raw, list):
        return [], [FieldError("checks", "checks must be a list of names")]
    if not raw:
        return [], [FieldError("checks", "at least one check name is required")]
    names: list[str] = []
    errors: list[FieldError] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item.strip():
            errors.append(FieldError(f"checks[{index}]", "check name must be a non-empty string"))
            continue
        names.append(item.strip())
    return names, errors


def _qa_defects_errors(proposal: dict[str, Any]) -> list[FieldError]:
    return _qa_defects(proposal)[1]


def _qa_defects(proposal: dict[str, Any]) -> tuple[list[dict[str, str]], list[FieldError]]:
    if "defects" not in proposal:
        return [], []
    raw = proposal.get("defects")
    if raw is None or not isinstance(raw, list):
        return [], [FieldError("defects", "defects must be a list")]
    defects: list[dict[str, str]] = []
    errors: list[FieldError] = []
    for index, defect in enumerate(raw):
        if not isinstance(defect, dict):
            errors.append(FieldError(f"defects[{index}]", "defect must be an object"))
            continue
        summary = defect.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            errors.append(FieldError(f"defects[{index}].summary", "defect summary is required"))
        severity = defect.get("severity")
        if severity not in {"blocker", "major", "minor"}:
            errors.append(FieldError(f"defects[{index}].severity", "severity must be blocker, major, or minor"))
        if isinstance(summary, str) and summary.strip() and severity in {"blocker", "major", "minor"}:
            defects.append({"severity": severity, "summary": summary.strip()})
    return defects, errors


# 验收条件的引用形式（浏览器与 computer use docs/design/browser-and-computer-use.md「验收条件的引用」）：AC<序号>，序号是它在 ProductSpec 里的位置
_CRITERION_ID = re.compile(r"^AC[1-9][0-9]*$")
# 逐条结论一项的字段（独立性 docs/design/independent-verification.md「口径」、浏览器 docs/design/browser-and-computer-use.md「QAReview 的逐条结论与放行」）：封闭，多写的字段报错。
# change_reason 是改判理由（docs/design/independent-verification.md「先判断后看解释」，工单 #1190）：结论与独立判断不一致的条目必须写明
_QA_CRITERION_FIELDS = frozenset({
    "criterion", "method", "result", "checks", "trial_cases", "note", "change_reason",
    "surface", "discriminates",
})
_QA_SURFACES = ("external_entry", "internal_api")
_SOURCE_AUDIT_FIELDS = frozenset({"source_ref", "requirement", "status", "criteria", "decision_ref", "note"})
_SOURCE_AUDIT_STATUSES = ("covered", "excluded_by_decision", "omitted")

def _qa_criteria_errors(proposal: dict[str, Any]) -> list[FieldError]:
    return _qa_criteria(proposal)[1]


def _qa_criteria(proposal: dict[str, Any]) -> tuple[list[dict[str, Any]], list[FieldError]]:
    # 逐条结论的结构：每条验收条件一项，criterion 是 AC<序号>，method 是六种检验方式之一，
    # result 是 passed、failed、unverified 之一；checks 是本次激活的质检检查名，trial_cases 在 #1180 之前为空
    raw = proposal.get("criteria")
    if raw is None or not isinstance(raw, list) or not raw:
        return [], [FieldError("criteria", "criteria must list one entry per acceptance criterion of the current ProductSpec")]
    rows: list[dict[str, Any]] = []
    errors: list[FieldError] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(FieldError(f"criteria[{index}]", "a criterion must be an object"))
            continue
        errors.extend(FieldError(f"criteria[{index}].{key}", "unknown field")
                      for key in sorted(set(item) - _QA_CRITERION_FIELDS))
        criterion = item.get("criterion")
        if not isinstance(criterion, str) or not _CRITERION_ID.match(criterion.strip()):
            errors.append(FieldError(f"criteria[{index}].criterion",
                                     "criterion must be AC<position>, the acceptance criterion's position in the current ProductSpec"))
            continue
        method = item.get("method")
        if method not in QA_METHODS:
            errors.append(FieldError(f"criteria[{index}].method", "method must be one of " + ", ".join(QA_METHODS)))
        result = item.get("result")
        if result not in QA_RESULTS:
            errors.append(FieldError(f"criteria[{index}].result", "result must be passed, failed, or unverified"))
        checks_raw = item.get("checks", [])
        checks: list[str] = []
        if not isinstance(checks_raw, list):
            errors.append(FieldError(f"criteria[{index}].checks", "checks must be a list of check names"))
        else:
            for position, name in enumerate(checks_raw):
                if not isinstance(name, str) or not name.strip():
                    errors.append(FieldError(f"criteria[{index}].checks[{position}]", "check name must be a non-empty string"))
                    continue
                checks.append(name.strip())
        trial_cases = item.get("trial_cases", [])
        if not isinstance(trial_cases, list) or any(not isinstance(name, str) or not name.strip()
                                                    for name in trial_cases):
            errors.append(FieldError(f"criteria[{index}].trial_cases", "trial_cases must be a list of trial case ids"))
            trial_cases = []
        note = item.get("note")
        if note is not None and not isinstance(note, str):
            errors.append(FieldError(f"criteria[{index}].note", "note must be a string"))
        change_reason = item.get("change_reason")
        if change_reason is not None and not isinstance(change_reason, str):
            errors.append(FieldError(f"criteria[{index}].change_reason",
                                     "change_reason must be a string: the reason the result differs from the independent judgement"))
        surface = item.get("surface")
        if surface is not None and (not isinstance(surface, str) or surface not in _QA_SURFACES):
            errors.append(FieldError(f"criteria[{index}].surface",
                                     "surface must be one of " + ", ".join(_QA_SURFACES)))
        discriminates = item.get("discriminates")
        if discriminates is not None and (not isinstance(discriminates, str) or not discriminates.strip()):
            errors.append(FieldError(f"criteria[{index}].discriminates",
                                     "discriminates must be a non-empty string"))
        if method in QA_METHODS and result in QA_RESULTS:
            row: dict[str, Any] = {
                "criterion": criterion.strip(), "method": method, "result": result,
                "checks": checks, "trial_cases": [item.strip() for item in trial_cases],
                "note": (note or "").strip(),
                "change_reason": (change_reason or "").strip(),
            }
            if isinstance(surface, str) and surface in _QA_SURFACES:
                row["surface"] = surface
            if isinstance(discriminates, str) and discriminates.strip():
                row["discriminates"] = discriminates.strip()
            rows.append(row)
    return rows, errors


def _qa_source_audit(proposal: dict[str, Any]) -> tuple[list[dict[str, Any]], list[FieldError]]:
    """独立来源覆盖对照（docs/design/independent-verification.md §7.3，工单 #1841）。"""
    if "source_audit" not in proposal or proposal.get("source_audit") is None:
        return [], []
    raw = proposal.get("source_audit")
    if not isinstance(raw, list):
        return [], [FieldError("source_audit", "source_audit must be a list of source requirement audit entries")]
    rows: list[dict[str, Any]] = []
    errors: list[FieldError] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(FieldError(f"source_audit[{index}]", "a source_audit entry must be an object"))
            continue
        errors.extend(FieldError(f"source_audit[{index}].{key}", "unknown field")
                      for key in sorted(set(item) - _SOURCE_AUDIT_FIELDS))
        source_ref = item.get("source_ref")
        if not isinstance(source_ref, str) or not source_ref.strip():
            errors.append(FieldError(f"source_audit[{index}].source_ref", "source_ref must be a non-empty string"))
        requirement = item.get("requirement")
        if not isinstance(requirement, str) or not requirement.strip():
            errors.append(FieldError(f"source_audit[{index}].requirement", "requirement must be a non-empty string"))
        status = item.get("status")
        if status not in _SOURCE_AUDIT_STATUSES:
            errors.append(FieldError(f"source_audit[{index}].status",
                                     "status must be one of " + ", ".join(_SOURCE_AUDIT_STATUSES)))
        criteria_raw = item.get("criteria", [])
        ac_ids: list[str] = []
        if not isinstance(criteria_raw, list):
            errors.append(FieldError(f"source_audit[{index}].criteria", "criteria must be a list of AC<position> ids"))
        else:
            for pos, ac in enumerate(criteria_raw):
                if not isinstance(ac, str) or not _CRITERION_ID.match(ac.strip()):
                    errors.append(FieldError(f"source_audit[{index}].criteria[{pos}]",
                                             "criterion must be AC<position>"))
                else:
                    ac_ids.append(ac.strip())
        decision_ref = item.get("decision_ref")
        if decision_ref is not None and not isinstance(decision_ref, str):
            errors.append(FieldError(f"source_audit[{index}].decision_ref", "decision_ref must be a string"))
        note = item.get("note")
        if note is not None and not isinstance(note, str):
            errors.append(FieldError(f"source_audit[{index}].note", "note must be a string"))
        if status == "covered" and not ac_ids:
            errors.append(FieldError(f"source_audit[{index}].criteria",
                                     "covered source_audit entry must list at least one AC<position>"))
        if status == "excluded_by_decision" and (not isinstance(decision_ref, str) or not decision_ref.strip()):
            errors.append(FieldError(f"source_audit[{index}].decision_ref",
                                     "excluded_by_decision source_audit entry must cite decision_ref"))
        if status == "omitted" and ac_ids:
            errors.append(FieldError(f"source_audit[{index}].criteria",
                                     "omitted source_audit entry must not list AC ids"))
        if isinstance(source_ref, str) and source_ref.strip() and isinstance(requirement, str) and requirement.strip() and status in _SOURCE_AUDIT_STATUSES:
            entry: dict[str, Any] = {
                "source_ref": source_ref.strip(),
                "requirement": requirement.strip(),
                "status": status,
                "criteria": ac_ids,
            }
            if isinstance(decision_ref, str) and decision_ref.strip():
                entry["decision_ref"] = decision_ref.strip()
            if isinstance(note, str) and note.strip():
                entry["note"] = note.strip()
            rows.append(entry)
    return rows, errors


def _source_audit_criteria_errors(source_audit: list[dict[str, Any]], projection: RunProjection) -> list[FieldError]:
    spec = projection.product_spec
    valid = {f"AC{pos}" for pos in range(1, len(spec.acceptance_criteria) + 1)} if spec is not None else set()
    errors: list[FieldError] = []
    for index, row in enumerate(source_audit):
        unknown = [ac for ac in row["criteria"] if ac not in valid]
        if unknown:
            errors.append(FieldError(f"source_audit[{index}].criteria",
                                     "source_audit references acceptance criteria the current ProductSpec does not have: "
                                     + ", ".join(unknown)))
    return errors


def _source_audit_release_errors(source_audit: list[dict[str, Any]], judgement: Event, verdict: str) -> list[FieldError]:
    if verdict != "release":
        return []
    errors: list[FieldError] = []
    for index, row in enumerate(source_audit):
        if row["status"] == "omitted":
            errors.append(FieldError(
                f"source_audit[{index}].status",
                "release cannot proceed while an explicit source requirement is omitted from ProductSpec; "
                "ask the requirement owner to revise ProductSpec or escalate to user"))
    judged_audit = (judgement.payload or {}).get("source_audit") or []
    if not errors and any(isinstance(row, dict) and row.get("status") == "omitted" for row in judged_audit):
        errors.append(FieldError(
            "source_audit",
            "independent judgement recorded omitted source requirements against this ProductSpec; "
            "release is blocked until ProductSpec is revised and re-verified"))
    return errors


def _missing_baseline_release_errors(
    criteria: list[dict[str, Any]], baseline: Mapping[str, Any], verdict: str,
) -> list[FieldError]:
    if verdict != "release":
        return []
    records = baseline.get("records") or {}
    errors: list[FieldError] = []
    for index, row in enumerate(criteria):
        if row["method"] != "check" or row["result"] != "passed":
            continue
        missing = [name for name in row["checks"]
                   if records.get(name, {}).get("outcome", "missing") == "missing"]
        if missing:
            errors.append(FieldError(
                f"criteria[{index}].checks",
                "release requires a run_baseline_check receipt for each passed check criterion; "
                "missing baseline receipt for: " + ", ".join(missing)))
    return errors


def _verifying_department(department: str | None) -> str:
    """检查回执来自哪个部门：提交这份成果的核验角色；没有给出时取定义里声明的第一个核验角色。

    部门名从定义取，写在代码里的只有这一处兜底：调用方不说明是哪个部门时，按核验声明取（工单 #1391）。
    """
    if department:
        return department
    verifiers = DEFINITIONS.verifier_roles()
    return verifiers[0] if verifiers else "verifier"


def _criteria_coverage_errors(criteria: list[dict[str, Any]], projection: RunProjection,
                              receipts: dict[str, Any], department: str | None = None) -> list[FieldError]:
    # 覆盖当前 ProductSpec 的全部验收条件，按位置一一对应：缺一条、多一条、重复一条都报在 criteria 上；
    # 每条引用的检查名必须是本次激活里绑定当前快照、ProductSpec 与交付的核验回执（别的部门的回执不在 receipts 里）
    verifying = _verifying_department(department)
    errors: list[FieldError] = []
    spec = projection.product_spec
    expected = [f"AC{position}" for position in range(1, len(spec.acceptance_criteria) + 1)] if spec is not None else []
    seen = [row["criterion"] for row in criteria]
    missing = [item for item in expected if item not in seen]
    extra = sorted({item for item in seen if item not in expected})
    if missing:
        errors.append(FieldError("criteria", "criteria must cover every acceptance criterion of the current ProductSpec; missing "
                                 + ", ".join(missing)))
    if extra:
        errors.append(FieldError("criteria", "criteria reference acceptance criteria the current ProductSpec does not have: "
                                 + ", ".join(extra)))
    if len(seen) != len(set(seen)):
        errors.append(FieldError("criteria", "criteria list the same acceptance criterion twice"))
    for index, row in enumerate(criteria):
        unknown = [name for name in row["checks"] if name not in receipts]
        if unknown:
            errors.append(FieldError(f"criteria[{index}].checks",
                                     f"checks must name {verifying} run_check receipts bound to the current snapshot, "
                                     "ProductSpec and delivery in this activation: " + ", ".join(unknown)))
    return errors


def _criteria_evidence_errors(criteria: list[dict[str, Any]],
                              department: str | None = None) -> list[FieldError]:
    # 可执行检验（check、trial、measure）的 passed 至少一个证据：本次激活的核验检查回执，
    # 或引用的试用用例（浏览器与 computer use docs/design/browser-and-computer-use.md「QAReview 的逐条结论与放行」，工单 #1180）
    verifying = _verifying_department(department)
    errors: list[FieldError] = []
    for index, row in enumerate(criteria):
        if (row["result"] == "passed" and method_is_executable(row["method"])
                and not row["checks"] and not row["trial_cases"]):
            errors.append(FieldError(f"criteria[{index}].checks",
                                     f"a passed executable criterion needs at least one {verifying} check receipt "
                                     "or one passed trial case"))
    return errors


def _release_criteria_errors(criteria: list[dict[str, Any]],
                            cases: Mapping[str, Any] | None = None) -> list[FieldError]:
    # 放行（docs/design/independent-verification.md「口径」第 3 点）：没有 failed；可执行检验的验收条件都是 passed。
    # 不可执行检验的条件可以是 unverified，列进放行记录的开环明细。只凭模型阅读的试用用例让它的条件算模型阅读
    errors: list[FieldError] = []
    for index, row in enumerate(criteria):
        if row["result"] == "failed":
            errors.append(FieldError(f"criteria[{index}].result", "release cannot carry a failed acceptance criterion"))
        elif criterion_is_executable(row, cases) and row["result"] != "passed":
            errors.append(FieldError(f"criteria[{index}].result", "release requires executable criteria to be passed"))
    return errors


def trial_case_records(projection: RunProjection) -> dict[str, Any]:
    # 这个 run 里的试用用例，按用例身份：逐条结论引用的用例从这里取（工单 #1180）
    return {case.case_id: case for case in projection.trial_cases}


def trial_case_steps(projection: RunProjection) -> dict[str, Any]:
    # 用例身份到它的步骤：覆盖的三个数按步骤分类算（工单 #1180）
    return {case.case_id: case.steps for case in projection.trial_cases}


def _trial_case_errors(criteria: list[dict[str, Any]], projection: RunProjection, *,
                       department: str | None, spec_hash: str | None,
                       snapshot_hash: str | None) -> list[FieldError]:
    """逐条结论引用的试用用例（浏览器与 computer use docs/design/browser-and-computer-use.md「QAReview 的逐条结论与放行」，工单 #1180）。

    用例属于本次激活与这个部门、绑定当前 ProductSpec；所在会话的试用副本的树摘要等于当前交付的
    `code_snapshot_hash`；用例已结束，结论与该项的 result 一致，引用它的那条验收条件在它的 criteria 里。
    含结果未知步骤的用例与会话结束时中断的用例不能作为证据。
    """
    cases = trial_case_records(projection)
    activation_id = projection.last_activations.get(department or "")
    errors: list[FieldError] = []
    for index, row in enumerate(criteria):
        for position, case_id in enumerate(row["trial_cases"]):
            field = f"criteria[{index}].trial_cases[{position}]"
            case = cases.get(case_id)
            if case is None:
                errors.append(FieldError(field, f"trial case {case_id} does not belong to this run"))
                continue
            if activation_id is not None and case.activation_id != activation_id:
                errors.append(FieldError(field, f"trial case {case_id} was opened in another activation; "
                                                 "open the case again in this one"))
                continue
            if department is not None and case.department != department:
                errors.append(FieldError(field, f"trial case {case_id} was opened by another department"))
                continue
            if spec_hash is not None and case.product_spec_hash != spec_hash:
                errors.append(FieldError(field, f"trial case {case_id} was opened against another ProductSpec"))
                continue
            if case.status != "concluded":
                errors.append(FieldError(field, f"trial case {case_id} is still open; end it with trial_case_end "
                                                 "before citing it"))
                continue
            if case.interrupted:
                errors.append(FieldError(field, f"trial case {case_id} was interrupted when its session ended and "
                                                 "cannot be evidence"))
                continue
            if case.has_unknown_step():
                errors.append(FieldError(field, f"trial case {case_id} has a step whose result is unknown and "
                                                 "cannot be evidence; run the case again"))
                continue
            if snapshot_hash is not None and case.tree_digest != snapshot_hash:
                errors.append(FieldError(field, f"the trial copy tree digest of case {case_id} does not equal the "
                                                 "current delivery snapshot"))
                continue
            if case.result != row["result"]:
                errors.append(FieldError(field, f"trial case {case_id} concluded {case.result} but this criterion "
                                                 f"says {row['result']}"))
                continue
            if row["criterion"] not in case.criteria:
                errors.append(FieldError(field, f"trial case {case_id} was not opened for {row['criterion']}"))
    return errors


def _cannot_verify_criteria_errors(criteria: list[dict[str, Any]]) -> list[FieldError]:
    # 无法核验（浏览器与 computer use docs/design/browser-and-computer-use.md「无法核验」，工单 #1179）：没有 failed 的条目，
    # 至少一条 unverified，每条 unverified 都写明原因。不满足时按无法核验提交会被拒绝
    errors: list[FieldError] = []
    for index, row in enumerate(criteria):
        if row["result"] == "failed":
            errors.append(FieldError(f"criteria[{index}].result",
                                     "cannot_verify cannot carry a failed acceptance criterion"))
        elif row["result"] == "unverified" and not str(row.get("note") or "").strip():
            errors.append(FieldError(f"criteria[{index}].note",
                                     "cannot_verify requires a reason for every unverified criterion"))
    if not errors and not any(row["result"] == "unverified" for row in criteria):
        errors.append(FieldError("criteria", "cannot_verify requires at least one unverified acceptance criterion"))
    return errors


def _check_evidence_refs(criteria: list[dict[str, Any]], events: tuple[Event, ...] | list[Event],
                         department: str, activation: str | None) -> list[dict[str, Any]]:
    # 逐条结论引用的检查回执身份：那次 run_check 的输出工件引用。说明工件（结论原文）的引用由接纳时补在前面
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    checks = [event for event in accepted(events) if event.type == EventType.TOOL_CALLED
              and event.department == department and activation is not None
              and event.payload.get("activation_id") == activation]
    for row in criteria:
        for name in row["checks"]:
            ref = _check_output_ref(checks, name)
            if ref is None or ref.get("content_hash") in seen:
                continue
            seen.add(ref["content_hash"])
            refs.append(ref)
    return refs


def _check_output_ref(events: list[Event], name: str) -> dict[str, Any] | None:
    for event in reversed(events):
        payload = event.payload or {}
        if payload.get("name") != "run_check" or (payload.get("args") or {}).get("name") != name:
            continue
        ref = payload.get("output_ref")
        if isinstance(ref, dict) and ref.get("content_hash"):
            return dict(ref)
    return None


def _pending_delivery_feedback(projection: RunProjection, digest: str, department: str,
                               definitions: Definitions | None) -> Feedback | None:
    delivery = projection.delivery_spec
    if delivery is None or delivery.status != "active" or delivery.content_hash != digest:
        return None
    feedback = delivery_feedback(projection, delivery, in_force(definitions))
    return feedback if department in feedback.pending else None


def _judgement_exists(events: tuple[Event, ...] | list[Event], delivery_hash: str, department: str) -> bool:
    return any(event.type == EventType.INDEPENDENT_JUDGEMENT_COMMITTED
               and event.department == department
               and (event.payload or {}).get("delivery_spec_hash") == delivery_hash
               for event in accepted(events))


def _qa_judgement(proposal: dict[str, Any], events: tuple[Event, ...] | list[Event],
                  projection: RunProjection, delivery_hash: str,
                  spec_hash: str, department: str) -> tuple[Event | None, list[FieldError]]:
    """结论引用的独立判断（验证的独立性 docs/design/independent-verification.md「先判断后看解释」，工单 #1190）。

    三件事：
    · 引用存在——结论可以在 judgement_event 里写明它引用的判断的事件编号；没写明时由主机取当前交付的
      该核验角色的判断。引用不存在或指向其他角色的判断时被拒绝。
    · 属于本次激活——引用的判断必须是对当前交付与当前 PRD 的判断，并且写在这份交付被接纳之后：
      新的交付到达以后，上一份交付的判断不再算作这一轮核验的依据。
    · 覆盖全部验收条件——判断的逐条结论覆盖当前 PRD 的每一条验收条件，各一次。

    返回引用的判断事件与错误；有错误时以错误为准。
    """
    committed = [event for event in accepted(events)
                 if event.type == EventType.INDEPENDENT_JUDGEMENT_COMMITTED and event.department == department]
    accepted_at = _delivery_position(events, delivery_hash)
    cited = proposal.get("judgement_event")
    if cited is not None:
        if not isinstance(cited, str) or not cited.strip():
            return None, [FieldError("judgement_event",
                                     "judgement_event must be the id of the independent judgement this conclusion "
                                     "references, or null to use the judgement committed for the current delivery")]
        cited = cited.strip()
        referred = [event for event in committed if event.event_id == cited]
        if not referred:
            return None, [FieldError("judgement_event",
                                     f"the referenced independent judgement does not exist in this work item: {cited}")]
        judgement = referred[-1]
        payload = judgement.payload or {}
        if payload.get("delivery_spec_hash") != delivery_hash or payload.get("product_spec_hash") != spec_hash:
            return None, [FieldError("judgement_event",
                                     "the referenced judgement is not for the current delivery and ProductSpec; a "
                                     "conclusion cannot reference the judgement of another delivery")]
        if accepted_at is not None and judgement.position < accepted_at:
            return None, [FieldError("judgement_event",
                                     "the referenced judgement was committed before the current delivery was accepted; "
                                     "it does not belong to this verification round")]
        return _judgement_coverage_result(judgement, projection)
    candidates = [event for event in committed
                  if (event.payload or {}).get("delivery_spec_hash") == delivery_hash
                  and (event.payload or {}).get("product_spec_hash") == spec_hash
                  and (accepted_at is None or event.position >= accepted_at)]
    if not candidates:
        return None, [FieldError(
            "judgement_event",
            "commit the independent judgement for the current delivery first: the conclusion must reference the "
            "committed judgement (kind=independent_judgement, criteria per acceptance criterion)")]
    return _judgement_coverage_result(candidates[-1], projection)


def _delivery_position(events: tuple[Event, ...] | list[Event], delivery_hash: str) -> int | None:
    # 这份交付被接纳时的位置：判断写在这之后才算这一轮核验的依据
    for event in events:
        if event.type == EventType.DELIVERY_ACCEPTED and (event.payload or {}).get("content_hash") == delivery_hash:
            return event.position
    return None


def _judgement_coverage_result(judgement: Event,
                               projection: RunProjection) -> tuple[Event | None, list[FieldError]]:
    # 判断的逐条结论覆盖当前 PRD 的全部验收条件，各一次（工单 #1190 的第三项核对）
    rows = [row for row in (judgement.payload or {}).get("criteria") or [] if isinstance(row, dict)]
    spec = projection.product_spec
    expected = [f"AC{position}" for position in range(1, len(spec.acceptance_criteria) + 1)] \
        if spec is not None else []
    seen = [str(row.get("criterion")) for row in rows]
    missing = [item for item in expected if item not in seen]
    if missing:
        return None, [FieldError("judgement_event",
                                 "the referenced judgement does not cover every acceptance criterion of the current "
                                 "ProductSpec; missing " + ", ".join(missing))]
    if len(seen) != len(set(seen)):
        return None, [FieldError("judgement_event",
                                 "the referenced judgement lists the same acceptance criterion twice")]
    return judgement, []


def _judgement_change_errors(criteria: list[dict[str, Any]], judgement: Event) -> list[FieldError]:
    # 判断与结论不一致的条目逐条写明改判理由（docs/design/independent-verification.md「先判断后看解释」，工单 #1190）：缺理由的被拒绝，错误指向那一条
    judged = _judged_results(judgement)
    errors: list[FieldError] = []
    for index, row in enumerate(criteria):
        before = judged.get(row["criterion"], "")
        if before and before != row["result"] and not str(row.get("change_reason") or "").strip():
            errors.append(FieldError(
                f"criteria[{index}].change_reason",
                f"the independent judgement recorded {before} for {row['criterion']} and the conclusion records "
                f"{row['result']}; write why the result changed"))
    return errors


def _judged_results(judgement: Event) -> dict[str, str]:
    # 独立判断的逐条结果，按 AC 序号
    return {str(row.get("criterion")): str(row.get("result"))
            for row in (judgement.payload or {}).get("criteria") or [] if isinstance(row, dict)}


def _criteria_with_judgement(criteria: list[dict[str, Any]], judgement: Event) -> list[dict[str, Any]]:
    # 结论的逐条结论带上判断当时的结果（工单 #1190）：同一条记录里看得出改了哪几条、往哪个方向改
    judged = _judged_results(judgement)
    return [{**row, "judged": judged.get(row["criterion"], "")} for row in criteria]
_REQUIREMENT_MAPPING_FIELDS = frozenset({"requirement", "criteria", "gap"})


def _requirement_mapping_errors(proposal: dict[str, Any]) -> list[FieldError]:
    return _requirement_mapping(proposal)[1]


def _requirement_mapping(proposal: dict[str, Any]) -> tuple[list[dict[str, Any]], list[FieldError]]:
    # 要求与验收标准的对应声明（工单 #1178，验证的独立性 docs/design/independent-verification.md「检验覆盖与开环」第 1 点）：每条要求一条，
    # requirement 是要求在 requirements 里的位置（从 1 起），criteria 是它对应的验收标准（AC<序号>，约定见 #151），
    # 写不出验收标准时用 gap 写明原因。每条要求要么有至少一条验收标准，要么有显式标注
    requirements = proposal.get("requirements")
    acceptance = proposal.get("acceptance_criteria")
    requirement_count = len(requirements) if isinstance(requirements, list) else 0
    criterion_count = len(acceptance) if isinstance(acceptance, list) else 0
    raw = proposal.get("requirement_mapping")
    if raw is None:
        return [], [FieldError("requirement_mapping",
                               "requirement_mapping must give one entry per requirement: "
                               + ", ".join(f"requirement {position}" for position in range(1, requirement_count + 1)))]
    if not isinstance(raw, list) or not raw:
        return [], [FieldError("requirement_mapping", "requirement_mapping must be a non-empty list, one entry per requirement")]
    rows: list[dict[str, Any]] = []
    errors: list[FieldError] = []
    seen: list[int] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            errors.append(FieldError(f"requirement_mapping[{index}]", "a requirement mapping must be an object"))
            continue
        errors.extend(FieldError(f"requirement_mapping[{index}].{key}", "unknown field")
                      for key in sorted(set(item) - _REQUIREMENT_MAPPING_FIELDS))
        position = item.get("requirement")
        if type(position) is not int or position < 1:
            errors.append(FieldError(f"requirement_mapping[{index}].requirement",
                                     "requirement must be the 1-based position of a requirement"))
            continue
        seen.append(position)
        criteria = item.get("criteria")
        if criteria is None:
            criteria = []
        if not isinstance(criteria, list) or any(not isinstance(value, str) for value in criteria):
            errors.append(FieldError(f"requirement_mapping[{index}].criteria",
                                     "criteria must be a list of AC<position> strings"))
            continue
        criteria = [value.strip() for value in criteria]
        gap = item.get("gap")
        if gap is not None and (not isinstance(gap, str) or not gap.strip()):
            errors.append(FieldError(f"requirement_mapping[{index}].gap", "gap must be a non-empty reason"))
            gap = None
        if criteria and gap is not None:
            errors.append(FieldError(f"requirement_mapping[{index}]",
                                     "a requirement has either acceptance criteria or a gap note, not both"))
        if not criteria and gap is None:
            errors.append(FieldError(f"requirement_mapping[{index}]",
                                     f"requirement {position} has no acceptance criterion and no gap note"))
        for offset, value in enumerate(criteria):
            if not _CRITERION_ID.match(value):
                errors.append(FieldError(f"requirement_mapping[{index}].criteria[{offset}]",
                                         "criterion must be AC<position>, the acceptance criterion's position"))
            elif int(value[2:]) > criterion_count:
                errors.append(FieldError(f"requirement_mapping[{index}].criteria[{offset}]",
                                         f"{value} does not exist; the ProductSpec has {criterion_count} acceptance criteria"))
        rows.append({"requirement": position, "criteria": criteria,
                     "gap": None if gap is None else gap.strip()})
    missing = [position for position in range(1, requirement_count + 1) if position not in seen]
    if missing:
        errors.append(FieldError("requirement_mapping",
                                 "requirement_mapping must cover every requirement; missing "
                                 + ", ".join(f"requirement {position}" for position in missing)))
    unexpected = sorted({position for position in seen if position > requirement_count})
    if unexpected:
        errors.append(FieldError("requirement_mapping",
                                 "requirement_mapping references requirements the ProductSpec does not have: "
                                 + ", ".join(str(position) for position in unexpected)))
    if len(seen) != len(set(seen)):
        errors.append(FieldError("requirement_mapping", "requirement_mapping lists the same requirement twice"))
    return rows, errors


def _require_text(payload: dict[str, Any], field: str) -> list[FieldError]:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        return [FieldError(field, f"{field} must be a non-empty string")]
    return []


def _require_string_list(payload: dict[str, Any], field: str, *, min_items: int) -> list[FieldError]:
    value = payload.get(field)
    if not isinstance(value, list) or len(value) < min_items:
        return [FieldError(field, f"{field} must contain at least {min_items} item(s)")]
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return [FieldError(field, f"{field} items must be non-empty strings")]
    return []


def _optional_string_list(payload: dict[str, Any], field: str) -> list[FieldError]:
    if field not in payload or payload[field] is None:
        payload[field] = []
        return []
    value = payload[field]
    if not isinstance(value, list):
        return [FieldError(field, f"{field} must be a list")]
    if any(not isinstance(item, str) or not item.strip() for item in value):
        return [FieldError(field, f"{field} items must be non-empty strings")]
    return []


# 交付说明的启动方式（浏览器与 computer use docs/design/browser-and-computer-use.md「启动方式」，工单 #148）：可选，需要试用的每个入口一项
_LAUNCH_FIELDS = frozenset({"name", "kind", "commands", "ready_url", "ready_timeout_sec"})
_LAUNCH_KINDS = frozenset({"web", "desktop"})
_LAUNCH_SYSTEMS = frozenset({"windows", "linux"})


def _launch_errors(proposal: dict[str, Any]) -> list[FieldError]:
    # launch 的形状与 docs/design/browser-and-computer-use.md「启动方式」的五项核对：名称不重复、种类是 web 或 desktop、commands 至少一项且键是
    # windows 或 linux、网页应用有本机 http 地址且带 {port}、桌面程序没有 ready_url、就绪时限不超过上限
    raw = proposal.get("launch")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return [FieldError("launch", "launch must be a list of launch methods")]
    errors: list[FieldError] = []
    names: list[str] = []
    for index, item in enumerate(raw):
        prefix = f"launch[{index}]"
        if not isinstance(item, dict):
            errors.append(FieldError(prefix, "a launch method must be an object"))
            continue
        errors.extend(FieldError(f"{prefix}.{key}", "unknown field")
                      for key in sorted(set(item) - _LAUNCH_FIELDS))
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            errors.append(FieldError(f"{prefix}.name", "name must be a non-empty string"))
        else:
            names.append(name.strip())
        kind = item.get("kind")
        if kind not in _LAUNCH_KINDS:
            errors.append(FieldError(f"{prefix}.kind", "kind must be web or desktop"))
        errors.extend(_launch_command_errors(item.get("commands"), prefix))
        ready_url = item.get("ready_url")
        if kind == "web":
            problem = _ready_url_problem(ready_url)
            if problem is not None:
                errors.append(FieldError(f"{prefix}.ready_url", problem))
        elif kind == "desktop" and ready_url is not None:
            errors.append(FieldError(f"{prefix}.ready_url", "a desktop program has no ready_url"))
        timeout = item.get("ready_timeout_sec")
        if timeout is not None:
            low, high = DEFINITIONS.rule("execution.readiness_timeout_sec").bounds
            if type(timeout) is not int or not low <= timeout <= high:
                errors.append(FieldError(
                    f"{prefix}.ready_timeout_sec",
                    f"ready_timeout_sec must be an integer between {int(low)} and {int(high)}"))
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        errors.append(FieldError("launch", "launch names must be unique: " + ", ".join(repeated)))
    return errors


def _launch_command_errors(commands: Any, prefix: str) -> list[FieldError]:
    # commands：按系统给出的 argv，至少一项，键是 windows 或 linux，每个 argv 不为空
    if not isinstance(commands, dict) or not commands:
        return [FieldError(f"{prefix}.commands", "commands must map at least one system to an argv list")]
    errors: list[FieldError] = []
    for system, argv in commands.items():
        if system not in _LAUNCH_SYSTEMS:
            errors.append(FieldError(f"{prefix}.commands",
                                     f"commands keys must be windows or linux, not {system!r}"))
        if not isinstance(argv, list) or not argv or any(not isinstance(part, str) or not part for part in argv):
            errors.append(FieldError(f"{prefix}.commands.{system}",
                                     "argv must be a non-empty list of non-empty strings"))
    return errors


def _ready_url_problem(value: Any) -> str | None:
    # 网页应用的 ready_url：本机（127.0.0.1 或 localhost）上的 http 地址，带 {port}
    if not isinstance(value, str) or not value:
        return "a web app requires ready_url"
    if "{port}" not in value:
        return "ready_url must contain {port}"
    parsed = urlsplit(value.replace("{port}", "1"))
    if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
        return "ready_url must be an http URL on 127.0.0.1 or localhost"
    return None


def _launch_content(raw: Any) -> list[dict[str, Any]] | None:
    # 通过核对以后写进交付说明的内容：五项照原样，名称去掉首尾空白；没有 launch 时为 None
    if raw is None:
        return None
    methods: list[dict[str, Any]] = []
    for item in raw:
        methods.append({
            "name": str(item["name"]).strip(),
            "kind": item["kind"],
            "commands": {system: [str(part) for part in argv] for system, argv in item["commands"].items()},
            "ready_url": item.get("ready_url"),
            "ready_timeout_sec": item.get("ready_timeout_sec"),
        })
    return methods
