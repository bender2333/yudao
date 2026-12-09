# 来源覆盖对照与断言区分力（docs/design/independent-verification.md §7.3，工单 #1841）：
# 1. 漏项陷阱：source_audit 检出用户原文显式要求未进 ProductSpec（omitted）时，放行被机械拒绝；
# 2. 静默丢弃陷阱：独立判断已记录 omitted 时，submit_review(verdict="release") 省略或改写 source_audit 同样被拒绝；
# 3. 断言入口与区分力声明：surface / discriminates 校验与放行记录。
#
# 层：模块层（使用 LoopSystem.for_testing 构造投影并直接核对收紧检查，不启子进程、不碰网络）。
# 守 R3（独立来源对照阻断残缺合同放行；断言入口与区分力字段校验）。

from __future__ import annotations

from dataclasses import replace

from harness.actions import CheckReceipt, TreeFacts
from harness.adapters.fake import FakeAdapter
from harness.kernel_events import Event
from harness.models import ArtifactRef, DeliverySpec, EffectiveContract, EventType, SessionRecord
from harness.proposals import product_spec, review
from harness.runtime import LoopSystem
from harness.tests.helpers import minimal_of
from harness.tightening import WATCHED_OUTPUTS
from harness.validation import TightenRequest

TREE = "sha256:" + "c" * 64
DELIVERY = "sha256:" + "d" * 64
CONTRACT = "sha256:" + "e" * 64


def _ref(kind: str, content_hash: str) -> ArtifactRef:
    return ArtifactRef(kind=kind, content_hash=content_hash, path=f"{kind}/{content_hash[7:9]}/{content_hash[7:]}")


def _judgement_event(delivery_hash: str, spec_hash: str, *,
                     source_audit: list[dict[str, object]] | None = None) -> Event:
    payload: dict[str, object] = {
        "kind": "independent_judgement",
        "product_spec_hash": spec_hash,
        "delivery_spec_hash": delivery_hash,
        "checks": ["smoke"],
        "criteria_count": 1,
        "criteria": [{"criterion": "AC1", "method": "check", "result": "passed",
                      "checks": ["smoke"], "trial_cases": [], "note": ""}],
    }
    if source_audit is not None:
        payload["source_audit"] = source_audit
    return Event(
        event_id="evt_judgement", run_id="run_test", type=EventType.INDEPENDENT_JUDGEMENT_COMMITTED,
        role=None, parent_event_id=None, state_before="running", state_after="running",
        payload=payload, artifact_hashes=[], session_id="ses_quality", provider=None, model=None,
        context_digest=None, stop_reason=None, error=None, created_at="2026-11-23T00:00:00Z",
        position=999, stream="run:run_test", stream_version=999, project_id=None,
        work_item_id=None, department="quality",
    )


def _setup_review_request(
    tmp_path,
    *,
    verdict: str = "release",
    source_audit: list[dict[str, object]] | None = None,
    judged_source_audit: list[dict[str, object]] | None = None,
    criteria: list[dict[str, object]] | None = None,
    include_baseline: bool = True,
) -> TightenRequest:
    system = LoopSystem.for_testing(tmp_path, FakeAdapter([product_spec()]))
    run_id = system.create_run("sort items with pinned-first order and write README")
    system.activate_once(run_id)
    base = system.project(run_id)
    spec = base.product_spec
    assert spec is not None
    contract = EffectiveContract(
        content_hash=CONTRACT, revision=1, product_spec_hash=spec.content_hash,
        input_version=spec.input_version, decision_hashes=[],
        created_event_id="evt_contract", prd_ref=_ref("prd", spec.content_hash),
    )
    delivery = DeliverySpec(
        id="delivery_1", run_id=base.run_id, revision=1, parent_hash=None,
        content_hash=DELIVERY, issuer="engineering", status="active",
        created_event_id="evt_delivery", product_spec_hash=spec.content_hash,
        effective_contract_hash=CONTRACT, summary="implemented", files=["src/cli.py"],
        check_names=["smoke"], checks=[], known_risks=[], code_tree_digest=TREE,
        tree_ref=_ref("tree", TREE),
    )
    receipt = CheckReceipt(
        name="smoke", department="quality", exit_code=0, summary="1 passed",
        snapshot_hash=TREE,
        bindings={"product_spec": spec.content_hash, "contract": CONTRACT, "delivery_spec": DELIVERY},
        product_spec_hash=spec.content_hash, delivery_spec_hash=DELIVERY,
        activation_id="act_q", effective_contract_hash=CONTRACT,
    )
    projection = replace(
        base,
        sessions={**base.sessions, "quality": SessionRecord(session_id="ses_quality", department="quality", status="active")},
        effective_contract=contract,
        delivery_spec=delivery,
        last_activations={"quality": "act_q"},
    )
    checks_tuple: tuple[CheckReceipt, ...] = (receipt,)
    if include_baseline:
        baseline_receipt = CheckReceipt(
            name="smoke", department="quality", exit_code=1, summary="failed on baseline",
            snapshot_hash=TREE, activation_id="act_q", baseline=True,
        )
        checks_tuple = (receipt, baseline_receipt)
    facts = TreeFacts(digest=TREE, files=("src/cli.py",), hashes=("h",), checks=checks_tuple)
    default_criteria = [{
        "criterion": "AC1", "method": "check", "result": "passed",
        "checks": ["smoke"], "trial_cases": [], "note": "",
        "surface": "external_entry",
        "discriminates": "fails when pinned item is ordered after newer unpinned items",
    }]
    proposal = review(
        verdict, "checked against contract and source intent", checks=["smoke"],
        basis_delivery_spec_hash=DELIVERY,
        criteria=criteria if criteria is not None else default_criteria,
    )
    if source_audit is not None:
        proposal["source_audit"] = source_audit
    return TightenRequest(
        department="quality",
        state=projection,
        proposal=proposal,
        minimal=minimal_of(projection),
        facts=facts,
        events=(_judgement_event(DELIVERY, spec.content_hash, source_audit=judged_source_audit),),
    )


def test_micro_trap_1_omitted_source_requirement_blocks_release(tmp_path):
    """微基准 1（漏项陷阱）：用户原文要求 README/API 文档未进 PRD，source_audit 标 omitted → 机械拒绝放行。"""
    req = _setup_review_request(
        tmp_path,
        verdict="release",
        source_audit=[
            {"source_ref": "intend.md:1", "requirement": "pinned-first sorting", "status": "covered", "criteria": ["AC1"]},
            {"source_ref": "intend.md:147", "requirement": "user guide and API docs", "status": "omitted", "note": "missing from ProductSpec"},
        ],
    )
    res = WATCHED_OUTPUTS.submission(req)
    assert res.errors
    assert any("omitted" in err.message for err in res.errors)


def test_micro_trap_2_judged_omission_cannot_be_silently_dropped_at_release(tmp_path):
    """微基准 2（静默丢弃陷阱）：独立判断已记 omitted，最终 release 删掉 source_audit 仍被机械拒绝。"""
    req = _setup_review_request(
        tmp_path,
        verdict="release",
        source_audit=None,
        judged_source_audit=[
            {"source_ref": "intend.md:147", "requirement": "user guide and API docs", "status": "omitted"},
        ],
    )
    res = WATCHED_OUTPUTS.submission(req)
    assert res.errors
    assert any("independent judgement recorded omitted" in err.message for err in res.errors)


def test_micro_trap_3_covered_source_audit_and_discrimination_fields_allow_release(tmp_path):
    """微基准 3（完整覆盖 + 区分力声明）：无漏项、surface=external_entry、discriminates 清晰时允许放行并记入内容。"""
    audit = [
        {"source_ref": "intend.md:1", "requirement": "pinned-first sorting", "status": "covered", "criteria": ["AC1"]},
        {"source_ref": "decision:D1", "requirement": "skip legacy XML export", "status": "excluded_by_decision", "decision_ref": "D1"},
    ]
    req = _setup_review_request(tmp_path, verdict="release", source_audit=audit, judged_source_audit=audit)
    res = WATCHED_OUTPUTS.submission(req)
    assert not res.errors, [err.message for err in res.errors]
    assert res.ends_run is True
    assert res.content is not None
    assert res.content["source_audit"][0]["status"] == "covered"
    assert res.content["criteria"][0]["surface"] == "external_entry"
    assert "pinned item" in res.content["criteria"][0]["discriminates"]


def test_source_audit_schema_rejects_invalid_status_unknown_ac_and_bad_surface(tmp_path):
    """字段级校验：非法 surface、covered 引用不存在的 AC、excluded_by_decision 缺少 decision_ref 均被拒绝。"""
    bad_surface = _setup_review_request(
        tmp_path / "s1",
        criteria=[{"criterion": "AC1", "method": "check", "result": "passed",
                   "checks": ["smoke"], "trial_cases": [], "note": "", "surface": "magic"}],
    )
    res1 = WATCHED_OUTPUTS.submission(bad_surface)
    assert any(err.field == "criteria[0].surface" for err in res1.errors)

    bad_ac = _setup_review_request(
        tmp_path / "s2",
        source_audit=[{"source_ref": "intend.md:1", "requirement": "docs", "status": "covered", "criteria": ["AC99"]}],
    )
    res2 = WATCHED_OUTPUTS.submission(bad_ac)
    assert any("AC99" in err.message for err in res2.errors)

    missing_decision = _setup_review_request(
        tmp_path / "s3",
        source_audit=[{"source_ref": "intend.md:2", "requirement": "xml", "status": "excluded_by_decision"}],
    )
    res3 = WATCHED_OUTPUTS.submission(missing_decision)
    assert any("decision_ref" in err.field for err in res3.errors)


def test_missing_baseline_receipt_blocks_release(tmp_path):
    """缺基线回执阻断放行：method=check 且 result=passed 但未运行 run_baseline_check 时拒绝 release。"""
    req = _setup_review_request(tmp_path, verdict="release", include_baseline=False)
    res = WATCHED_OUTPUTS.submission(req)
    assert res.errors
    assert any("run_baseline_check" in err.message for err in res.errors)
