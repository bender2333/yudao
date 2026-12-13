# 工单 #1095：成果驱动特有的检查搬进应用层的收紧检查（harness/tightening.py）。
#
# 内核的通用检查（流版本、执行权、运行状态、边界、工具许可、提案合同）通过以后，写入口在同一个事务里
# 问收紧检查一次；结果只有三种：通过、拒绝（写明原因）、等待（写入口按安全节点等，工单 #561）。
# 这里逐条核对 docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」列出的每一项成果驱动检查都经过这条缝运行，读的是成果的当前内容与
# 应用状态，不是内核的通用规则：
#   - 这个部门此刻能交哪些种类、询问分支的工具限制与回问深度；
#   - 工作依据里的输入版本、放行等产品处理完输入；
#   - 探索轮不能交质检结论、放行用当前质检测试材料；
#   - 按 PRD 内容的检查：每条要求覆盖一次、有效决定逐条保留或退役、「设计中，未实施」的边界不是现有缺陷。
#
# 守 R2（缝的交换字段：TightenRequest 进去、Tightened 出来，只有通过、拒绝、等待三种；契约版本与各实现
# 声明的版本由 test_contract_modules.py 的单元用例守着）
# 与 R3（docs/design/skeleton-and-application.md「裁决的分工：内核的通用检查与路由的收紧检查」写明的行为，经这条缝检查，不看收紧检查内部怎么组织）。
from harness.tests.helpers import minimal_of, work_basis

import json
import shutil
from dataclasses import replace

from harness.actions import CheckReceipt, TreeFacts
from harness.adapters.fake import FakeAdapter
from harness.definitions import DEFINITIONS_DIR, load_definitions
from harness.kernel_events import Event
from harness.models import (
    ArtifactRef, CheckMaterials, DeliverySpec, EffectiveContract, EventType, QAReview, SessionRecord,
)
from harness.proposals import baseline_review, product_spec, review, structure
from harness.runtime import LoopSystem
from harness.tests.verification_definitions import INSPECTOR, with_second_delivery_verifier
from harness.tightening import WATCHED_OUTPUTS, pending_product_input
from harness.validation import TightenRequest

MARK = "设计中，未实施"
TREE = "sha256:" + "e" * 64
DELIVERY = "sha256:" + "d" * 64
CONTRACT = "sha256:" + "c" * 64


def _accepted(tmp_path, **extra) -> tuple[LoopSystem, str]:
    # 产品提交第一次 PRD 并让它被接纳：投影里有一份当前的 PRD
    system = LoopSystem.for_testing(tmp_path, FakeAdapter([product_spec(**extra)]))
    run_id = system.create_run("echo")
    system.activate_once(run_id)
    return system, run_id


def _working(projection, department: str):
    # 这个部门正在工作：会话的记录是「工作中」（按调度算出来的当前工作由既有用例覆盖）
    return replace(projection, sessions={**projection.sessions, department: SessionRecord(
        session_id=f"ses_{department}", department=department, status="active")})


def _structured(projection, department: str, proposal: dict, *, facts=None, **extra) -> TightenRequest:
    # S2c（工单 #1098）：格式检查与成果内容的组装也在收紧检查里，所以要交最小投影与工作区事实
    return TightenRequest(department=department, state=projection, proposal=proposal,
                          minimal=minimal_of(projection), facts=_facts() if facts is None else facts, **extra)


def _facts(*checks: CheckReceipt, digest: str = TREE) -> TreeFacts:
    return TreeFacts(digest=digest, files=("src/echo.py",), hashes=("h",), checks=checks)


def _ref(kind: str, content_hash: str) -> ArtifactRef:
    return ArtifactRef(kind=kind, content_hash=content_hash, path=f"{kind}/{content_hash[7:9]}/{content_hash[7:]}")


def _receipt(name: str, department: str, *, spec_hash: str, activation: str, exit_code: int = 0,
             delivery_hash: str | None = None, qa_tests_hash: str | None = None) -> CheckReceipt:
    # 一条检查回执：绑定当前快照、当前 PRD（质检的还绑定当前交付与合同）
    return CheckReceipt(name=name, department=department, exit_code=exit_code, summary="ran", snapshot_hash=TREE,
                        bindings={**({"product_spec": spec_hash} if spec_hash else {}),
                                  **({"delivery_spec": delivery_hash} if delivery_hash else {}),
                                  **({"contract": CONTRACT} if delivery_hash is not None else {})},
                        product_spec_hash=spec_hash, delivery_spec_hash=delivery_hash,
                        activation_id=activation, effective_contract_hash=None if delivery_hash is None else CONTRACT,
                        qa_tests_hash=qa_tests_hash)


def _judgement_event(delivery_hash: str = DELIVERY, spec_hash: str = "sha256:spec") -> Event:
    # 一条独立判断事件的内存替身（工单 #358 的门核对它的存在与它写的交付摘要；工单 #1190 的引用校验
    # 核对它是不是当前交付与当前 PRD 的判断、覆不覆盖全部验收条件）：一条验收条件一项，判为 passed
    return Event(event_id="evt_judgement", run_id="run_test", type=EventType.INDEPENDENT_JUDGEMENT_COMMITTED,
                 role=None, parent_event_id=None, state_before="running", state_after="running",
                 payload={"kind": "independent_judgement", "product_spec_hash": spec_hash,
                          "delivery_spec_hash": delivery_hash, "checks": ["smoke"],
                          "criteria_count": 1,
                          "criteria": [{"criterion": "AC1", "method": "check", "result": "passed",
                                        "checks": ["smoke"], "trial_cases": [], "note": ""}]},
                 artifact_hashes=[], session_id="ses_quality", provider=None, model=None,
                 context_digest=None, stop_reason=None, error=None, created_at="2026-10-31T00:00:00Z",
                 position=999, stream="run:run_test", stream_version=999, project_id=None,
                 work_item_id=None, department="quality")


def _delivery_ready(projection, *, receipt_material=None):
    # 一份可以核验的交付：当前合同、当前交付与这一轮质检的一条检查回执（核质检的结论用）
    spec = projection.product_spec
    contract = EffectiveContract(content_hash=CONTRACT, revision=1, product_spec_hash=spec.content_hash,
                                 input_version=spec.input_version, decision_hashes=[],
                                 created_event_id="evt_contract", prd_ref=_ref("prd", spec.content_hash))
    delivery = DeliverySpec(id="delivery_1", run_id=projection.run_id, revision=1, parent_hash=None,
                            content_hash=DELIVERY, issuer="engineering", status="active",
                            created_event_id="evt_delivery", product_spec_hash=spec.content_hash,
                            effective_contract_hash=CONTRACT, summary="implemented", files=["src/echo.py"],
                            check_names=["smoke"], checks=[], known_risks=[], code_tree_digest=TREE,
                            tree_ref=_ref("tree", TREE))
    receipt = _receipt("smoke", "quality", spec_hash=spec.content_hash, activation="act_q",
                       delivery_hash=DELIVERY, qa_tests_hash=receipt_material)
    ready = replace(projection, effective_contract=contract, delivery_spec=delivery,
                    last_activations={"quality": "act_q"})
    return _working(ready, "quality"), receipt


def _errors(tightened) -> list[tuple[str, str]]:
    return [(error.field, error.message) for error in tightened.errors]


def _definitions_received_by_engineering(tmp_path):
    # 工单 #1455 的一份定义：工程接两种来源，产品关注成果但不看用户输入。
    # 与发布的定义只差这两处（默认定义里接输入的是产品）。
    directory = tmp_path / "definitions"
    directory.mkdir()
    for path in DEFINITIONS_DIR.glob("*.json"):
        shutil.copyfile(path, directory / path.name)
    organization = json.loads((directory / "organization.json").read_text(encoding="utf-8"))
    organization["sources"] = {"user_input": "engineering", "onboarding": "engineering"}
    next(item for item in organization["departments"] if item["id"] == "product")["watched"] = [
        "delivery", "guidance"]
    (directory / "organization.json").write_text(
        json.dumps(organization, ensure_ascii=False, indent=2), encoding="utf-8")
    return load_definitions(directory)


def test_the_kinds_a_department_can_submit_come_from_the_tightening_check(tmp_path):
    # R3：部门此刻能交的种类按调度算出来的当前工作决定（清点第 D 类）
    system, run_id = _accepted(tmp_path)
    projection = _working(system.project(run_id), "product")
    assert "product_spec" in WATCHED_OUTPUTS.kinds(TightenRequest(department="product", state=projection))
    # 终态的 run 谁都不能再交；不认识的部门也没有种类
    assert WATCHED_OUTPUTS.kinds(TightenRequest(department="product",
                                                state=replace(projection, status="done"))) == set()
    assert WATCHED_OUTPUTS.kinds(TightenRequest(department="nobody", state=projection)) == set()


def test_a_submission_outside_the_current_work_is_refused_by_the_tightening_check(tmp_path):
    # R3：这一轮不该交的东西由收紧检查拒绝，内核只问一次
    system, run_id = _accepted(tmp_path)
    projection = system.project(run_id)
    # 产品此刻能交的是 PRD（可以在回答询问时修订），交付不是它这一刻的种类
    tightened = WATCHED_OUTPUTS.tool(TightenRequest(
        department="product", state=projection,
        tool={"id": "call", "name": "submit_delivery", "args": {}}))
    assert tightened.reason == "This proposal is not permitted in the current department work."
    assert not tightened.accepted and not tightened.wait and not tightened.deferred


def test_a_stale_basis_defers_a_proposal_inside_the_tightening_check(tmp_path):
    # R3：模型还没看见新输入时正式成果推迟到下一步（工单 #964），不是停止这一轮
    system, run_id = _accepted(tmp_path)
    projection = _working(system.project(run_id), "engineering")
    basis = replace(work_basis(projection, "engineering"),
                    input_version=projection.input_version - 1)
    tightened = WATCHED_OUTPUTS.tool(TightenRequest(
        department="engineering", state=projection, basis=basis,
        tool={"id": "call", "name": "submit_delivery", "args": {}}))
    assert tightened.deferred and not tightened.accepted and not tightened.wait
    assert "not accepted now" in (tightened.reason or "")


def test_a_product_spec_waits_for_the_input_to_enter_product_work(tmp_path):
    # R3：新输入要先进入产品这一轮的模型输入，之后才能改要求
    system, run_id = _accepted(tmp_path)
    projection = system.project(run_id)
    newer = replace(projection, input_version=projection.input_version + 1)
    tightened = WATCHED_OUTPUTS.submission(_structured(newer, "product", product_spec(
        change_record={"rationale": "tightened the goal", "changed": ["goal"], "retained": [], "retired": []})))
    assert [field for field, _message in _errors(tightened)] == ["input_version"]


def test_a_revised_product_spec_must_explain_and_dispose_every_decision(tmp_path):
    # R3：修订要写改动说明，当前有效决定逐条保留、并入或退役（读 PRD 内容）
    system, run_id = _accepted(tmp_path)
    projection = system.project(run_id)
    basis = projection.product_spec.content_hash
    missing_record = WATCHED_OUTPUTS.submission(_structured(
        projection, "product", product_spec(basis_product_spec_hash=basis)))
    assert [field for field, _message in _errors(missing_record)] == ["change_record"]
    undeclared = WATCHED_OUTPUTS.submission(_structured(
        projection, "product",
        product_spec(basis_product_spec_hash=basis,
                     change_record={"rationale": "changed", "changed": [], "retained": [], "retired": []},
                     decision_changes=[{"decision_hash": "sha256:unknown", "disposition": "retain",
                                        "rationale": "keep it"}])))
    assert [field for field, _message in _errors(undeclared)] == ["decision_changes"]


def test_a_review_without_a_delivery_is_refused_as_an_exploration_round(tmp_path):
    # R3：探索轮没有可以核验的交付，交质检结论被拒绝
    system, run_id = _accepted(tmp_path)
    projection = replace(system.project(run_id),
                         department_bases={"quality": "sha256:basis"},
                         department_delivery_bases={"quality": None})
    tightened = WATCHED_OUTPUTS.submission(_structured(projection, "quality", review(
        "rework_engineering", "exploring", defects=[{"severity": "major", "summary": "进不去"}])))
    assert _errors(tightened) == [("delivery_spec", "this work has no delivery to review")]


def test_a_release_must_use_the_current_quality_test_material(tmp_path):
    # R3：测试材料变了以后，旧的检查回执不能拿来放行
    system, run_id = _accepted(tmp_path)
    projection, receipt = _delivery_ready(system.project(run_id), receipt_material="sha256:older")
    projection.check_materials_index = {"quality": CheckMaterials("sha256:current", {})}
    tightened = WATCHED_OUTPUTS.submission(_structured(
        projection, "quality",
        review("release", "verified", checks=["smoke"], basis_delivery_spec_hash=DELIVERY),
        facts=_facts(receipt)))
    assert _errors(tightened) == [("checks", "测试材料已经改变，用当前的测试材料重新运行检查")]


def test_a_release_waits_for_the_product_input_inside_the_commit(tmp_path):
    # R3（工单 #561）：工具许可之后、提交之前产品又收到输入时，提交事务里再判一次，结果是等待；
    # 写入口按安全节点等，醒来以后按此刻的 PRD 与交付重新裁决。
    # 当前交付的独立判断已经提交（工单 #358 的门），这里只核对等待本身
    system, run_id = _accepted(tmp_path)
    system.add_input(run_id, "one more requirement")
    projection, receipt = _delivery_ready(system.project(run_id))
    events = tuple(system.store.list_events(run_id))
    assert pending_product_input(projection, list(events))
    baseline = replace(receipt, exit_code=1, summary="baseline failed", baseline=True)
    tightened = WATCHED_OUTPUTS.submission(_structured(
        projection, "quality",
        review("release", "verified", checks=["smoke"], basis_delivery_spec_hash=DELIVERY),
        facts=_facts(receipt, baseline),
        events=(*events, _judgement_event(spec_hash=projection.product_spec.content_hash)), commit=True))
    assert tightened.wait and not tightened.accepted


def test_a_release_waits_for_the_input_the_definitions_in_force_give(tmp_path):
    # R3（工单 #1455）：提交事务里的这一次判断按事项所用的定义找接输入的部门，不按进程加载的默认定义。
    # 这份定义里工程接输入，工程还没处理过这一版输入：放行在提交事务里等。
    # 默认定义里接输入的是产品，而产品在第一次激活里就把这一版输入处理完了，所以判断用的是默认定义时
    # 这里不会等——两种读法的结果在这条用例里不同。
    definitions = _definitions_received_by_engineering(tmp_path)
    system, run_id = _accepted(tmp_path)
    projection, receipt = _delivery_ready(system.project(run_id))
    events = tuple(system.store.list_events(run_id))
    baseline = replace(receipt, exit_code=1, summary="baseline failed", baseline=True)
    tightened = WATCHED_OUTPUTS.submission(_structured(
        projection, "quality",
        review("release", "verified", checks=["smoke"], basis_delivery_spec_hash=DELIVERY),
        facts=_facts(receipt, baseline),
        events=(*events, _judgement_event(spec_hash=projection.product_spec.content_hash)),
        commit=True, definitions=definitions))
    assert tightened.wait and not tightened.accepted


def test_every_requirement_of_the_product_spec_is_recorded_exactly_once(tmp_path):
    # R3：现有结构说明按当前 PRD 的每条要求各记一次
    system, run_id = _accepted(tmp_path)
    base = system.project(run_id)
    receipt = _receipt("smoke", "engineering", spec_hash=base.product_spec.content_hash, activation="act")
    projection = replace(_working(replace(base, kind="onboarding", snapshot={"tree_digest": TREE},
                                         last_activations={"engineering": "act"}), "engineering"))
    tightened = WATCHED_OUTPUTS.submission(_structured(projection, "engineering", structure(
        requirement_locations=[{"requirement": "something else", "locations": ["src/echo.py"]}]),
        facts=_facts(receipt)))
    assert [field for field, _message in _errors(tightened)] == ["requirement_locations"]
    assert "missing:" in tightened.errors[0].message


def test_a_boundary_marked_design_not_implemented_is_not_an_existing_defect(tmp_path):
    # R3：带标记的边界条目是设计里描述、代码尚未实现的能力，不能记成现有缺陷
    system, run_id = _accepted(tmp_path, requirements=["login flow"],
                               boundaries=[f"login flow: {MARK}"])
    base = system.project(run_id)
    structure_record = {"content_hash": "sha256:" + "2" * 64, "revision": 1,
                       "product_spec_hash": base.product_spec.content_hash, "issuer": "engineering",
                       "code_tree_digest": TREE}
    receipt = _receipt("smoke", "quality", spec_hash=base.product_spec.content_hash, activation="act_q",
                       exit_code=1)
    projection = replace(_working(replace(base, kind="onboarding", structure=structure_record,
                                         snapshot={"tree_digest": TREE},
                                         last_activations={"quality": "act_q"}), "quality"))
    # 逐条结论覆盖当前 PRD 的每条要求（S1d 起这条检查也在这里）：这一条要求对应的能力还只是设计
    tightened = WATCHED_OUTPUTS.submission(_structured(projection, "quality", baseline_review(
        conclusions=[{"requirement": "login flow", "status": "existing_defect", "evidence": "smoke"}]),
        facts=_facts(receipt)))
    assert [field for field, _message in _errors(tightened)] == ["conclusions[0].status"]
    assert MARK in tightened.errors[0].message


def test_release_requires_every_verifier_to_conclude_on_the_same_delivery(tmp_path):
    # R3：同一套裁决必须区分第一份放行结论、旧版放行、当前版全部放行与打回。
    system, run_id = _accepted(tmp_path)
    try:
        projection, receipt = _delivery_ready(system.project(run_id))
        definitions = with_second_delivery_verifier()
        proposal = review("release", "通过", basis_delivery_spec_hash=DELIVERY)
        judgement = _judgement_event(spec_hash=projection.product_spec.content_hash)

        baseline = replace(receipt, department=INSPECTOR, exit_code=1, summary="other verifier baseline",
                           baseline=True)
        without_quality_baseline = WATCHED_OUTPUTS.submission(_structured(
            projection, "quality", proposal, facts=_facts(receipt, baseline),
            events=(judgement,), definitions=definitions))
        assert any("run_baseline_check" in error.message for error in without_quality_baseline.errors)

        baseline = replace(receipt, exit_code=1, summary="quality baseline", baseline=True)

        def decide():
            return WATCHED_OUTPUTS.submission(_structured(
                projection, "quality", proposal, facts=_facts(receipt, baseline),
                events=(judgement,), definitions=definitions))

        first = decide()
        assert first.accepted and not first.ends_run
        other = QAReview(
            id="rv_inspection", run_id=run_id, revision=1, parent_hash=None, content_hash="review-hash",
            issuer=INSPECTOR, status="active", created_event_id="evt_review", product_spec_hash=judgement.payload[
                "product_spec_hash"], effective_contract_hash=CONTRACT, delivery_spec_hash="older-delivery",
            code_snapshot_hash=TREE, verdict="release", rationale="通过", checks=[], defects=[], evidence_refs=[],
        )
        projection.reviews[:] = [other]
        old = decide()
        assert old.accepted and not old.ends_run
        projection.reviews[:] = [replace(other, delivery_spec_hash=DELIVERY)]
        last = decide()
        assert last.accepted and last.ends_run
        projection.reviews[:] = [replace(other, delivery_spec_hash=DELIVERY, verdict="rework_engineering")]
        assert not decide().accepted
    finally:
        system.close()


def test_a_verifier_cannot_release_using_another_verifiers_independent_judgement(tmp_path):
    # R3：独立判断属于提交它的角色；显式引用或省略编号都不能借用另一个角色的判断。
    system, run_id = _accepted(tmp_path)
    try:
        projection, receipt = _delivery_ready(system.project(run_id))
        definitions = with_second_delivery_verifier()
        other = replace(_judgement_event(spec_hash=projection.product_spec.content_hash), department=INSPECTOR)
        for cited in (None, other.event_id):
            decision = WATCHED_OUTPUTS.submission(_structured(
                projection, "quality", review("release", "通过", basis_delivery_spec_hash=DELIVERY,
                                              judgement_event=cited),
                facts=_facts(receipt), events=(other,), definitions=definitions))
            assert not decision.accepted
            assert {error.field for error in decision.errors} == {"judgement_event"}
    finally:
        system.close()
