# 本机执行环境：run 的工作区所在的环境。控制核心经合同与它往来（actions.py），不直接读写工作区文件：
# establish 从封存快照建立工作区，open 打开已经建立的工作区，perform 执行环境工具的动作并交回回执，
# cancel 按动作身份取消，query 提供工作区事实的只读查询，snapshot 交回交付封存所需的带文件内容的公开树，
# verify_tree 核对当前公开树仍与判断所依据的快照一致。运行工作区与会话的检查工作区的来源、什么时候
# 建立或换成新的交付也在这一层（`Workspaces`，S4c 工单 #863）：薄驱动只问它这个会话用哪份工作区。
# 进程类动作（检查、bash 命令）以异步方式启动与等待；超时或取消时结束整个进程树，回执带截至结束时的输出；
# 取消在动作开始之前到达时不启动进程。

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re

import shutil
import subprocess
import threading

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path
import time
from threading import Lock
from typing import Any, Mapping

from .actions import (
    Action,
    ActionReceipt,
    FactsQuery,
    PathFacts,
    SnapshotRef,
    TreeChange,
    TreeFacts,
    WorkspaceFacts,
    snapshot_payload,
)
from .artifacts import ArtifactStore, ExternalSource
from .browser import (
    OUTPUT_DIR_NAME as BROWSER_OUTPUT_DIR,
    BrowserRefused,
    BrowserSessionFailed,
    BrowserSessions,
)
from .event_store import run_stream
from .fetch import EXTERNAL_CONTENT_NOTICE, FetchCancelled, FetchRefused, fetch_url
from .launch_rules import resolve_trial_launch
from .mcp_session import McpOutcome, McpRefused, UnknownToolAlias
from .models import ArtifactRef, EventType, hash_bytes, json_dumps, new_id
from .public_tree import (
    CapturedTree, IgnoreRulesUndecidable, UnrepresentableWorkspace, capture_public_tree, materialize_tree,
)
from .definitions import DEFINITIONS, DefinitionError
from .path_rules import CHECK_MATERIALS_DIR, QA_TESTS_DIR, TreeError  # QA_TESTS_DIR 是旧名，demo.py 还从这里取
from .process_tree import STOP_LIMIT_SEC, ProcessTree, spawn_options
from .redact import redact_text
from .tools import BROWSER_TOOL_NAMES, tool_action
from .tree_archive import artifact_run, load_tree, store_tree
from .trial_sessions import TrialSessionTable, TrialStartFailed
from .workspace import CHECKS_DIR, Workspace, WorkspaceSnapshot
# 一次工具结果的输出上限：运行中按本 run 建 run 时冻结的 tool_output_limit（_output_limit）；
# 这里的初值只是没有冻结字典时的回退（旧 run 与直接构造环境，工单 #1189、#1582）
_OUTPUT_LIMIT = DEFINITIONS.rule_value("tool_output_limit")
# 单页默认命中数；单页输出同样受 _OUTPUT_LIMIT 约束
SEARCH_DEFAULT_PAGE = 50
# 单行过长时保留的片段长度，避免一行占满整页输出
SEARCH_SNIPPET_LIMIT = 1000
# 超时与取消的退出码：124 与 timeout 命令相同，130 是被中断的进程的惯例
TIMEOUT_EXIT_CODE = 124
CANCELLED_EXIT_CODE = 130

_BASH_TIMEOUT_DEFAULT = DEFINITIONS.rule_value("bash_timeout_default_sec")
_BASH_TIMEOUT_MAX = DEFINITIONS.rule_value("bash_timeout_max_sec")
_CHECK_TIMEOUT_MAX = DEFINITIONS.rule_value("check_timeout_max_sec")
# 浏览器动作的调用时限：运行中按本 run 建 run 时冻结的 browser.call_timeout_sec 传给浏览器会话
# （工单 #1582）；这里的初值只是没有冻结字典时的回退（旧 run 与直接构造环境）
_BROWSER_CALL_TIMEOUT = DEFINITIONS.rule_value("browser.call_timeout_sec")

_BASH_PATH: str | None = None
_BASH_OUTPUT_SUBDIR = "tool-output"
INSPECTIONS_DIR = "inspections"
# Windows 句柄占用时清理目录的退避：3 次尝试，间隔按毫秒级递增（工单 #479 教训）
_CLEANUP_ATTEMPTS = 3
_CLEANUP_INITIAL_BACKOFF_SEC = 0.05


def inspection_root(run_root: str | Path, session_id: str) -> Path:
    # 每个会话的检查工作区根：<运行工作区同级>/inspections/<run_id>/<会话>。
    # 放在运行工作区外面以免被 capture_public_tree 当作运行内容（工单 #481）。
    # 每个会话一个（本地通用工具 docs/design/local-tools.md「工作区」）：主线会话与它在询问分支里的会话各用各的，
    # 嵌套询问时同一部门的两个会话不共用一个目录，也就不互相删除对方的检查工作区（工单 #473）
    path = Path(run_root)
    return path.parent / INSPECTIONS_DIR / path.name / session_id


def workspace_tree(run_root: str | Path) -> CapturedTree:
    # 运行工作区的当前公开树：建立检查工作区的源。放在执行环境里是因为控制核心不直接
    # 读写工作区文件（工作区边界的检查只看这里与工件、快照模块）
    return capture_public_tree(run_root, True)


def _prune_empty_inspection_parents(root: Path) -> None:
    # 空的上级目录一并删掉，不留空骨架目录。
    # 只删到 inspections 这一层：别的 run 的检查工作区还在时父目录非空，自然跳过
    for parent in root.parents:
        try:
            parent.rmdir()
        except OSError:
            return
        if parent.name == INSPECTIONS_DIR:
            break


def cleanup_run_inspections(run_root: str | Path) -> None:
    # 删除 run 的全部检查工作区：启动扫描用（进程异常退出时留下的目录以 run 已结束为信号删除）。
    # 目录不存在时是幂等的
    path = Path(run_root)
    root = path.parent / INSPECTIONS_DIR / path.name
    if not root.exists():
        return
    shutil.rmtree(root)
    _prune_empty_inspection_parents(root)


def cleanup_inspection_workspace(run_root: str | Path, session_id: str) -> None:
    # 删除会话的检查工作区：会话结束、取消、异常三种路径都调用。Windows 上有进程仍持有目录句柄时
    # shutil.rmtree 会抛 PermissionError（工单 #479）；按固定次数与递增退避重试，仍失败时把最后一次
    # 异常透传，由调用方决定是放行还是写进事件。多次调用与目录不存在都是幂等的
    root = inspection_root(run_root, session_id)
    if not root.exists():
        return
    backoff = _CLEANUP_INITIAL_BACKOFF_SEC

    for attempt in range(_CLEANUP_ATTEMPTS):
        try:
            shutil.rmtree(root)
            break
        except OSError as exc:
            if attempt + 1 >= _CLEANUP_ATTEMPTS:
                raise RuntimeError(
                    f"failed to remove inspection workspace for session {session_id} at {root} after "
                    f"{_CLEANUP_ATTEMPTS} attempts: {type(exc).__name__}: {exc}"
                ) from exc
            time.sleep(backoff)
            backoff *= 2
    _prune_empty_inspection_parents(root)


# ---------------------------------------------------------------------------
# 运行工作区与会话的检查工作区（骨架与应用 docs/design/skeleton-and-application.md「薄驱动」、本地通用工具 docs/design/local-tools.md「工作区」；S4c 工单 #863）
#
# 这一块从薄驱动搬来（工单 #473、#481、#558）：薄驱动只问两件事——这个部门在这个会话里用哪份工作区，
# 这一轮进行中检查工作区要不要换成新的交付。来源是哪份快照、什么时候建立或重建、检查回执绑定哪几样，
# 都在执行实现这里。
#
# 部门按定义里的事实分，代码里不写部门的名称（薄驱动不含部门与成果的名称，docs/design/skeleton-and-application.md「薄驱动」）：
#   · 交出交付的部门（它的工具清单里有提议成「交付」的那件工具）的主线会话用运行工作区；
#   · 核验角色（组织定义的核验声明里核验别人成果的角色）的检查工作区从被核验那一版封存的树建立，
#     那一版换了以后在它的下一步重建；其余部门的检查工作区从当前运行工作区建立。
# ---------------------------------------------------------------------------

# 交付这件提议的种类：交出交付的部门与它的封存路径按它认
DELIVERY_KIND = "delivery_spec"
# 组织定义里「关注交付」这一项：关注交付的部门的检查工作区从封存交付建立（三部门路径，不随 #1579 变）
DELIVERY_WATCHED = "delivery"


def handing_over_departments(definitions: Any = None) -> frozenset[str]:
    # 交出交付的部门（持有交接）：它的工具清单里有提议成交付的那件提交工具
    definitions = DEFINITIONS if definitions is None else definitions
    return frozenset(
        department for department in definitions.departments
        if any(tool in definitions.tools and definitions.tools[tool].proposal == DELIVERY_KIND
               for tool in definitions.tools_for(department))
    )


def delivery_inspecting_departments(definitions: Any = None) -> frozenset[str]:
    # 检查工作区从封存的交付建立的部门：组织定义里关注交付的那一个，或核验声明里核验交付的那一个
    definitions = DEFINITIONS if definitions is None else definitions
    return frozenset(department for department in definitions.departments
                     if DELIVERY_WATCHED in definitions.watched_outputs(department)) | frozenset(
        verifier for verifier, _verified, kind in definitions.rejection_edges() if kind == DELIVERY_KIND)


def verified_inspecting_departments(definitions: Any = None) -> frozenset[str]:
    # 检查工作区从封存成果建立的部门：从封存交付建立的那些，加上核验声明里核验别人成果的角色（工单 #1579）。
    # 哪一种成果由核验声明给出，不只认交付（docs/design/forms-and-verifier-role.md「核验角色」第 2 条：
    # 检查在独立副本上由主机跑，回执绑定被核验的那一版）
    definitions = DEFINITIONS if definitions is None else definitions
    return delivery_inspecting_departments(definitions) | frozenset(
        verifier for verifier, _verified, _kind in definitions.rejection_edges())


def sealed_outcome_departments(definitions: Any = None) -> frozenset[str]:
    # 交出的成果由核验角色核验的角色：它提交时主机封存这一版的树，供核验角色的检查副本使用（工单 #1579）。
    # 交付这一种成果的封存在提交交付时已经做过（submissions.py），这里管其余成果种类：直做的交完成等
    definitions = DEFINITIONS if definitions is None else definitions
    return frozenset(verified for _verifier, verified, kind in definitions.rejection_edges()
                     if kind != DELIVERY_KIND)


def check_material_paths(definitions: Any = None) -> dict[str, tuple[str, ...]]:
    # 写入范围是检查材料的角色与它们能写的目录（docs/design/forms-and-verifier-role.md「核验角色」中「写入范围是检查材料」，工单 #1390）：由定义声明，
    # 代码里没有部门名；保存检查材料、把检查材料放进检查副本、拒绝别的角色写这些目录，都按它判
    definitions = DEFINITIONS if definitions is None else definitions
    scopes = {department: definitions.write_scope(department) for department in definitions.departments}
    return {role: scope.paths for role, scope in scopes.items() if scope.scope == "check_materials"}


@dataclass(frozen=True)
class RoundWorkspace:
    # 一轮工作的会话用哪份工作区：这一轮的身份（检查回执要绑定的激活）、依据的合同，
    # 以及它有没有可能在进行中换成新的交付
    run_id: str
    department: str
    session_id: str
    activation_id: str
    effective_contract_hash: str | None = None


class Workspaces:
    """运行工作区与会话的检查工作区（执行实现的一部分）。

    薄驱动在 `__init__` 里接上它，之后只调 `environment_for`（这个会话用哪份工作区）与
    `refresh_for`（这一轮进行中检查工作区要不要换成新的交付），以及 `bind`（检查回执绑定哪几样）。
    """


    def __init__(
        self,
        root: str | Path,
        *,
        view: Callable[[str], Any],
        writes: Any,
        artifacts: Any,
        sessions: Any = None,
        check_timeout: Callable[[str], int] | None = None,
        definitions: Any = None,
        # 按 run 取这个事项冻结的那份定义（工单 #1509）：工作区政策（谁交出交付、谁从封存交付建立检查副本、
        # 检查材料写在哪里）按事项所用的定义推，不按进程加载的那一份；不给时用上面那一份
        definitions_for: Callable[[str], Any] | None = None,
        trial_events: Callable[[str, str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.root = Path(root)
        # 运行状态投影由薄驱动给（它只读最小投影，运行状态投影是它自己的事实）
        self._view = view
        # 读运行流的事件：会话用过文件工具或命令没有，决定检查工作区按会话保留还是每次建立
        self._writes = writes
        # 封存交付与项目起点的树
        self._artifacts = artifacts
        self.sessions = sessions
        # 检查的时限按这个 run 创建时冻结的取值（迭代底座 B3，工单 #351）
        self._check_timeout = check_timeout or (lambda run_id: DEFINITIONS.rule_value("check_timeout_sec"))
        # 构造时给的那份定义（没有按 run 取定义时用它）：工作区政策由它推
        self._definitions = DEFINITIONS if definitions is None else definitions
        # 写入范围是检查材料的角色与它们能写的目录（工单 #1390）：由定义声明，检查副本按它带上这些目录
        self.check_materials = check_material_paths(definitions)
        # 按事项冻结的定义算出来的政策（工单 #1509）：键是定义版本，同一份定义只算一次
        self._definitions_for = definitions_for
        self._policies: dict[str, tuple[frozenset[str], frozenset[str], dict[str, tuple[str, ...]]]] = {}
        # 交出的成果由核验角色核验的角色：键是定义版本，同一份定义只算一次（工单 #1579）
        self._sealing: dict[str, frozenset[str]] = {}
        # 每个会话的检查工作区是从哪一份交付建立的（工单 #558）：新的交付封存以后据此判断要不要重建
        self._source: dict[tuple[str, str], str | None] = {}
        # 这个进程里全部 run 的试用会话表（工单 #1182）：会话跨激活保留，一个部门同一时刻最多一个；
        # 程序探测用真实的那一份，测试可以自己构造一张表交给 LocalEnvironment。
        # 表与会话工厂共用同一张（工单 #1183）：run 进入终态时 cleanup_run 先结束会话再删工作区。
        # 会话的开始与结束由薄驱动的写入方写一条应用事件（trial_events），与 MCP 会话的生命周期同一个做法
        self._trials = getattr(sessions, "trials", None) or TrialSessionTable()
        self._trial_events = trial_events
        if trial_events is not None:
            self._trials.bind_events(trial_events)
        # 这个进程里全部 run 的浏览器会话表（工单 #1184）：网页种类的试用会话启动与关闭 Playwright MCP，
        # 截图存进这个 run 的工件库；测试同样可以换成自己构造的一张表
        self.browsers = BrowserSessions(self._artifacts)

    @property
    def trials(self) -> TrialSessionTable:
        return self._trials

    @trials.setter
    def trials(self, table: TrialSessionTable) -> None:
        # 换一张会话表（测试用）：会话工厂与执行环境用同一张，run 结束时 cleanup_run 结束的就是它。
        # 新的表接上同一份写入方：换表不该让会话事件消失
        self._trials = table
        if self._trial_events is not None:
            table.bind_events(self._trial_events)
        if self.sessions is not None:
            self.sessions.trials = table

    # ---- 运行工作区 ----
    def definitions_of(self, run_id: str) -> Any:
        # 这个事项冻结的那份定义（工单 #1509）：没有按 run 取定义时用构造时那一份
        return self._definitions if self._definitions_for is None else self._definitions_for(run_id)

    def policies(self, run_id: str) -> tuple[frozenset[str], frozenset[str], dict[str, tuple[str, ...]]]:
        """这个 run 的三样工作区政策：交出交付的部门、检查副本从封存成果建立的核验角色、检查材料写在哪里。

        按这个事项冻结的那份定义推（工单 #1509）：换一份把部门改了名的定义，改名后的交交付的部门照常
        在自己的运行工作区工作、改名后的核验角色照常从封存的被核验成果建立检查副本。核验角色按核验声明取，
        交付以外的成果种类同样（工单 #1579）。
        """
        definitions = self.definitions_of(run_id)
        key = getattr(definitions, "version", "")
        cached = self._policies.get(key)
        if cached is None:
            cached = (handing_over_departments(definitions),
                      verified_inspecting_departments(definitions),
                      check_material_paths(definitions))
            self._policies[key] = cached
        return cached

    def sealing_departments(self, run_id: str) -> frozenset[str]:
        # 交出的成果由核验角色核验的角色：它们提交时封存这一版的树（工单 #1579）
        definitions = self.definitions_of(run_id)
        key = getattr(definitions, "version", "")
        cached = self._sealing.get(key)
        if cached is None:
            cached = sealed_outcome_departments(definitions)
            self._sealing[key] = cached
        return cached

    def parameters_for(self, run_id: str) -> dict[str, Any]:
        # 这个 run 冻结的参数取值（工单 #1189）：执行环境的输出上限、命令与检查的时限上限读它，
        # 建 run 之后改参数事件不影响已经创建的 run。旧 run 没有冻结字典时按定义初值解释
        from .parameters import frozen_run_parameters

        return frozen_run_parameters(self._view(run_id))

    # ---- 运行工作区 ----
    def run_environment(self, run_id: str, *, session_id: str | None = None,
                        jobs: Any | None = None) -> LocalEnvironment:
        return LocalEnvironment.open(
            self.root / run_id,
            check_timeout_sec=self._check_timeout(run_id),
            jobs=jobs,
            session_id=session_id,
            artifacts=self._artifacts,
            run_id=run_id,
            parameters=self.parameters_for(run_id),
            check_materials=self.policies(run_id)[2],
            trials=self.trials,
            browsers=self.browsers,
            run_root=self.root / run_id,
        )

    # ---- 会话用哪份工作区 ----
    def environment_for(self, run_id: str, department: str, *, refresh: bool = False) -> LocalEnvironment:
        # 持有交接的部门的主线会话使用运行工作区，其他会话使用检查工作区。
        # refresh 只在激活开始时为真：按会话保留检查工作区（会话建立阶段从当前源建立，
        # 用过以后保留）；提案提交时为假，沿用激活内的同一份工作区，
        # 使写入与检查回执在提交判断时仍然可见
        projection = self._view(run_id)
        session_id, jobs = self.session_of(run_id, department)
        if self.hands_over(department, session_id, projection):
            environment = self.run_environment(run_id, session_id=session_id, jobs=jobs)
        elif refresh:
            environment = self.session_inspection(run_id, department, session_id=session_id, jobs=jobs)
        else:
            environment = self.inspection_environment(run_id, department, session_id=session_id, jobs=jobs)
        return self._attach_seal(environment, run_id, department)

    def _attach_seal(self, environment: LocalEnvironment, run_id: str, department: str) -> LocalEnvironment:
        # 交出的成果由核验角色核验的角色：提交时封存这一版的树（工单 #1579），
        # 核验角色的检查副本按它建立。谁由谁核验按这个事项冻结的定义推
        if department in self.sealing_departments(run_id):
            environment.bind_seal(lambda snapshot: self.seal_tree(run_id, snapshot))
        return environment

    def session_of(self, run_id: str, department: str) -> tuple[str | None, Any]:
        # 这个部门在这个 run 里的会话与它自己的后台命令表；还没有会话时按事实里的会话编号建立
        if self.sessions is None:
            return None, None
        try:
            session = self.sessions.get(run_id, department)
        except KeyError:
            projection = self._view(run_id)
            ids = ({item.department: item.session_id for item in projection.sessions.values()}
                   if projection.sessions else None)
            # 补建的会话按这个事项冻结的形态的部门建（工单 #1509）：run_created 里记下的会话已经是那一份的，
            # 没有记下时按投影里的部门
            sessions = self.sessions.create_run_sessions(run_id, ids, departments=ids.keys() if ids else None)
            session = sessions[department]
        return session.session_id, getattr(self.sessions, "jobs", None)

    def hands_over(self, department: str, session_id: str | None, projection: Any) -> bool:
        # 产出进入运行工作区的主线会话：交出交付的部门，且不在询问分支里。
        # 谁交出交付按这个事项冻结的定义推（工单 #1509）
        if department not in self.policies(projection.run_id)[0]:
            return False
        return session_id not in projection.branch_sessions

    # ---- 检查工作区 ----
    def inspection_environment(self, run_id: str, department: str, *, session_id: str | None = None,
                               jobs: Any | None = None) -> LocalEnvironment:
        # 打开会话已经有的检查工作区：激活开始与提案提交都按同一根打开，不重新建立，
        # 激活里写入的文件与检查回执在提交判断时仍然可见
        if not session_id:
            raise RuntimeError(f"inspection workspace for {department} needs a session id")
        environment = LocalEnvironment.open(
            inspection_root(self.root / run_id, session_id),
            check_timeout_sec=self._check_timeout(run_id),
            jobs=jobs,
            session_id=session_id,
            artifacts=self._artifacts,
            run_id=run_id,
            parameters=self.parameters_for(run_id),
            check_materials=self.policies(run_id)[2],
            trials=self.trials,
            browsers=self.browsers,
            run_root=self.root / run_id,
        )
        return self._attach_trial_source(environment, run_id, department, self._view(run_id))

    def _attach_trial_source(self, environment: LocalEnvironment, run_id: str, department: str,
                             projection: Any) -> LocalEnvironment:
        # 从封存交付建立的部门（质检）的试用副本按交付快照的清单建立（docs/design/browser-and-computer-use.md「试用工具」）；
        # 其他部门的试用副本在 trial_start 时封存运行工作区。
        # 两处打开检查工作区的地方都走这里：激活开始时新建（new_inspection），以及会话用过文件工具以后
        # 检查工作区按会话保留、后面一次激活重新打开（session_inspection → inspection_environment）。
        # 谁从封存交付建立检查副本按这个事项冻结的定义推（工单 #1509）
        if department in self.policies(run_id)[1]:
            environment.bind_trial_source(self.source_tree(department, projection))
            # 基线副本与起点到交付的改动清单（检验的有效性 docs/design/independent-verification.md「检验的有效性」，工单 #1181）：
            # 起点树是事项开始时的项目起点，返工后保持不变；改动清单从这里一次算好。
            # 同名检查的命令与声明文件的内容取自当前交付的说明与封存树
            start, changed = self._baseline_facts(projection)
            environment.bind_baseline_source(start, changed)
            delivery = projection.delivery_spec
            if delivery is not None and delivery.tree_ref is not None:
                try:
                    sealed = load_tree(self._artifacts, artifact_run(delivery.tree_ref.path), delivery.tree_ref)
                except (ValueError, OSError):
                    sealed = None
                environment.bind_delivery_checks(getattr(delivery, "checks", None), sealed)
            else:
                environment.bind_delivery_checks(None, None)
        return environment

    def _baseline_facts(self, projection: Any) -> tuple[CapturedTree | None, tuple[str, ...]]:
        # 事项起点树与起点到交付的改动清单：起点是 run_created 记下的采纳成果或起始文件夹快照
        # （还没有交付时为空树），改动清单是交付封存的树相对起点多出或改了内容的文件，按路径排序。
        # 两者都由封存树算出，不读运行工作区（工单 #1181）
        start = self._start_tree(projection)
        delivery = projection.delivery_spec
        if delivery is None or delivery.tree_ref is None:
            return start, ()
        try:
            sealed = load_tree(self._artifacts, artifact_run(delivery.tree_ref.path), delivery.tree_ref)
        except (ValueError, OSError):
            return start, ()
        start_hashes = {item.path: hash_bytes(item.data) for item in start.files}
        changed = sorted(item.path for item in sealed.files
                         if item.path not in start_hashes
                         or start_hashes[item.path] != hash_bytes(item.data))
        return start, tuple(changed)

    def _start_tree(self, projection: Any) -> CapturedTree:
        # 事项起点树：run_created 写下的采纳成果或项目的起始文件夹快照，两者都没有时为空树；
        # 封存的交付本身不是起点。读不出来时按没有基线处理（基线检查会拒绝执行并写明原因）
        for record in (projection.baseline, projection.snapshot):
            if not record:
                continue
            start_ref = ArtifactRef(**record["tree_ref"])
            try:
                return load_tree(self._artifacts, artifact_run(start_ref.path), start_ref)
            except (ValueError, OSError):
                return None
        return CapturedTree(directories=(), files=())

    def session_inspection(self, run_id: str, department: str, *, session_id: str | None = None,
                           jobs: Any | None = None) -> LocalEnvironment:
        # 会话还没有用过文件工具或命令时，每次激活都从当前源建立（会话建立阶段，源是最新的）；
        # 会话用过以后就保留，不再每次激活重建；工作区不在了（会话结束清理过）时重新建立
        if not session_id:
            raise RuntimeError(f"inspection workspace for {department} needs a session id")
        root = inspection_root(self.root / run_id, session_id)
        if root.exists() and self.used_inspection(run_id, session_id):
            return self.inspection_environment(run_id, department, session_id=session_id, jobs=jobs)
        return self.new_inspection(run_id, department, session_id=session_id, jobs=jobs)

    def used_inspection(self, run_id: str, session_id: str) -> bool:
        # 这个会话用过文件工具或命令没有：用过以后它的检查工作区按会话保留（工单 #558）
        events = self._writes.read(run_stream(run_id)).events()
        return any(event.type == EventType.TOOL_CALLED and event.session_id == session_id
                   and tool_action(str((event.payload or {}).get("name") or "")) is not None
                   for event in events)

    def inspects_delivery(self, department: str, projection: Any) -> bool:
        # 这个部门的检查工作区从封存交付建立：关注交付或核验交付（三部门路径，工单 #1509 的口径不变）
        return department in delivery_inspecting_departments(self.definitions_of(projection.run_id))

    def latest_verified_version(self, department: str, projection: Any) -> dict[str, Any] | None:
        # 这个核验角色当前面对的被核验成果：交付以外的那几种取最近一次被接纳的那一版。
        # 交付由运行状态投影给出；其余种类在这里从事件折出。哪一种成果、由谁交出按定义里的核验声明取，
        # 不按成果种类名写判断（工单 #1579）
        definitions = self.definitions_of(projection.run_id)
        pairs = tuple((verified, kind) for verifier, verified, kind in definitions.rejection_edges()
                      if verifier == department and kind != DELIVERY_KIND)
        if not pairs or self._writes is None or self._artifacts is None:
            return None
        latest = None
        for event in self._writes.read(run_stream(projection.run_id)).events():
            payload = event.payload or {}
            if event.type != EventType.ARTIFACT_ACCEPTED:
                continue
            if (payload.get("artifact_issuer"), payload.get("artifact_kind")) in pairs:
                latest = payload
        return latest

    def source_hash(self, department: str, projection: Any) -> str | None:
        # 核验角色的检查工作区：被核验那一版的摘要就是工作区的来源（交付取当前交付的摘要，
        # 其余成果种类取最近一次被接纳的那一版）；其他会话的检查工作区来自运行工作区，不随成果变化
        # （还没有可核验的那一版时为空）。谁核验谁按这个事项冻结的定义推（工单 #1509、#1579）
        if department not in self.policies(projection.run_id)[1]:
            return None
        if self.inspects_delivery(department, projection):
            delivery = projection.delivery_spec
            if delivery is not None:
                return delivery.content_hash
        version = self.latest_verified_version(department, projection)
        return None if version is None else version.get("content_hash")

    def source_tree(self, department: str, projection: Any) -> CapturedTree:
        # 检查工作区的建立源：核验角色取当前面对的被核验那一版封存的树——交付取最新封存的交付，
        # 其余成果种类取最近一次被接纳的那一版（直做的交完成），两者都还没有时是事项开始时的项目起点
        # （采纳成果或项目的起始文件夹快照，都没有时为空树），不读运行工作区；其他会话从当前运行工作区快照建立。
        # 封存的树读不出来（归档缺失或损坏）时不退回运行工作区：ADR-0038 与 docs/design/local-tools.md「工作区」
        # 要求核验在独立副本上检查，退回会让核验角色在并非那一版的树上检查；这个失败由激活开始的
        # host_commit_error 正式报告。谁核验哪几种成果按这个事项冻结的定义推（工单 #1509、#1579）
        if department in self.policies(projection.run_id)[1]:
            if self.inspects_delivery(department, projection):
                delivery = projection.delivery_spec
                if delivery is not None and delivery.tree_ref is not None:
                    tree_ref = delivery.tree_ref
                    return load_tree(self._artifacts, artifact_run(tree_ref.path), tree_ref)
            version = self.latest_verified_version(department, projection)
            if version is not None:
                digest = version.get("artifact_tree_digest")
                if not isinstance(digest, str) or not digest:
                    raise TreeError(f"The verified outcome {version.get('artifact_kind')!r} records no tree; "
                                    "the inspection copy cannot be built from it")
                return self.sealed_tree(projection.run_id, digest)
            for record in (projection.baseline, projection.snapshot):
                # 事项开始时的项目起点：run_created 写下的采纳成果或起始文件夹快照，两者都没有时为空树
                if not record:
                    continue
                start_ref = ArtifactRef(**record["tree_ref"])
                return load_tree(self._artifacts, artifact_run(start_ref.path), start_ref)
            return CapturedTree(directories=(), files=())
        return workspace_tree(self.root / projection.run_id)

    # ---- 被核验那一版树的封存（工单 #1579） ----
    def seal_tree(self, run_id: str, snapshot: WorkspaceSnapshot) -> None:
        # 由核验角色核验的角色提交时封存这一版的树：核验角色的检查副本从它建立。
        # 同一棵树只封存一次；引用记在运行工作区的 .checks 下（主机私有，不进公开树），
        # 恢复以后核验角色照样找得到它
        if self._artifacts is None:
            return
        path = self._sealed_tree_path(run_id, snapshot.digest)
        if path.is_file():
            return
        ref = store_tree(self._artifacts, run_id, snapshot.tree)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        temporary.write_text(json_dumps(asdict(ref)), encoding="utf-8")
        os.replace(temporary, path)

    def sealed_tree(self, run_id: str, digest: str) -> CapturedTree:
        # 读一封封存的树：引用缺失或归档读不出来时就地失败，不退回运行工作区
        record = json.loads(self._sealed_tree_path(run_id, digest).read_text(encoding="utf-8"))
        ref = ArtifactRef(**record)
        return load_tree(self._artifacts, artifact_run(ref.path), ref)

    def _sealed_tree_path(self, run_id: str, digest: str) -> Path:
        return self.root / run_id / CHECKS_DIR / "sealed-trees" / f"{digest.split(':', 1)[-1]}.json"

    def new_inspection(self, run_id: str, department: str, *, session_id: str | None = None,
                       jobs: Any | None = None) -> LocalEnvironment:
        # 旧的检查工作区按工单的重试清理删除，再按当前源建立；源可能在上一次激活后被新交付覆盖，
        # 从交付建立的部门必须看到最新交付而不是上一次的副本
        projection = self._view(run_id)
        run_root = self.root / run_id
        if session_id is None:
            session_id, table = self.session_of(run_id, department)
            jobs = jobs if jobs is not None else table
        if session_id is None:
            raise RuntimeError(f"inspection workspace for {department} needs a session id")
        root = inspection_root(run_root, session_id)
        if jobs is None and self.sessions is not None:
            jobs = getattr(self.sessions, "jobs", None)
        if jobs is not None:
            jobs.stop_and_remove_for_workspace(session_id, root)
        if root.exists():
            cleanup_inspection_workspace(run_root, session_id)
        env = LocalEnvironment.establish(
            root,
            self.source_tree(department, projection),
            check_timeout_sec=self._check_timeout(run_id),
            jobs=jobs,
            session_id=session_id,
            artifacts=self._artifacts,
            run_id=run_id,
            parameters=self.parameters_for(run_id),
            check_materials=self.policies(run_id)[2],
            trials=self.trials,
            browsers=self.browsers,
            run_root=run_root,
        )
        if department in self.policies(run_id)[1]:
            materials = projection.check_materials(department, lambda: self._writes.read(run_stream(run_id)).events())
            if materials is not None:
                ref = ArtifactRef(**materials.archive_ref)
                env.place_qa_tests(load_tree(self._artifacts, artifact_run(ref.path), ref))
            else:
                env.place_qa_tests(None)
        self._attach_trial_source(env, run_id, department, projection)
        self._source[(run_id, session_id)] = self.source_hash(department, projection)
        return env

    def forget(self, run_id: str, session_id: str) -> None:
        # 检查工作区删掉以后不再记它的来源
        self._source.pop((run_id, session_id), None)

    # ---- 检查回执绑定的身份与交付到达时的重建 ----
    def bind(self, environment: LocalEnvironment, projection: Any, *, activation_id: str | None,
             effective_contract_hash: str | None = None) -> None:
        # 检查回执随这一刻的运行状态身份记录：哪一份合同、哪一份产品合同与哪一份交付。
        # 薄驱动不知道哪几份成果参与，这里按运行状态投影取
        environment.bind_check(
            activation_id=activation_id,
            product_spec_hash=(None if projection.product_spec is None
                               else projection.product_spec.content_hash),
            delivery_spec_hash=(None if projection.delivery_spec is None
                                else projection.delivery_spec.content_hash),
            effective_contract_hash=effective_contract_hash,
        )
        # 质检的 trial_open 只接受当前交付说明里的启动方式（docs/design/browser-and-computer-use.md「试用工具」）：激活开始时交到执行环境
        environment.bind_launch_methods(
            None if projection.delivery_spec is None else projection.delivery_spec.launch)

    def refresh_for(self, round: RoundWorkspace) -> Callable[[], LocalEnvironment | None]:
        # 检查工作区按会话保留（工单 #558）：从封存交付建立的部门进行中有新的交付封存时，
        # 在它的下一步从这份交付重建；询问与通知都不重建。谁从封存交付建立检查副本按这个事项
        # 冻结的定义推（工单 #1509）
        def refresh() -> LocalEnvironment | None:
            if round.department not in self.policies(round.run_id)[1]:
                return None
            projection = self._view(round.run_id)
            current = self.source_hash(round.department, projection)
            if current is None:
                return None
            if self._source.get((round.run_id, round.session_id)) == current:
                return None
            environment = self.new_inspection(round.run_id, round.department, session_id=round.session_id)
            self.bind(environment, projection, activation_id=round.activation_id,
                      effective_contract_hash=round.effective_contract_hash)
            return environment

        return refresh


def _bash_slice(full: str, start: int, limit: int) -> tuple[str, int | None]:
    # 从字符偏移 start 取一页：尽量在 limit（这个 run 冻结的 tool_output_limit）个字符内不断行；
    # 取完返回 (剩余全文, None)，否则返回 (页, 下一页的字符偏移)
    end = start + limit
    if end >= len(full):
        return full[start:], None
    newline = full.rfind("\n", start, end)
    cut = newline + 1 if newline > start else end
    return full[start:cut], cut


def _locate_expected(text: str, expected: str, rel: str,
                     start: int | None, end: int | None) -> int:
    """按原文定位要替换的那一段的字符偏移（工单 #719）。

    原文在文件里只出现一次时直接用它——行号可以是过期的（文件的上半部分改过以后行号会移动，
    这时候按行号定位会把后面的编辑全部拒掉）。
    出现多次时用 start_line 消歧：取起点落在那一行的那一处；没有这样的一处就拒绝，并写明匹配了几次。
    """
    offsets = [match.start() for match in re.finditer(re.escape(expected), text)]
    if not offsets:
        raise ValueError(f"expected text does not occur in {rel}; re-read the file before editing")
    if len(offsets) == 1:
        return offsets[0]
    starts = [text.count("\n", 0, offset) + 1 for offset in offsets]
    if start is None:
        raise ValueError(f"expected text is ambiguous: it matches {len(offsets)} times in {rel}; "
                         "pass start_line to choose one")
    candidates = [offset for offset, line in zip(offsets, starts) if line == start]
    if not candidates:
        raise ValueError(f"expected text is ambiguous: it matches {len(offsets)} times in {rel}; "
                         f"none of them starts at line {start}; re-read with a unique span")
    if len(candidates) > 1 and end is not None:
        # 同一行里出现多次时用 end_line 再收一次
        narrowed = [offset for offset in candidates
                    if text.count("\n", 0, offset + len(expected) - 1) + 1 == end]
        if narrowed:
            candidates = narrowed
    if len(candidates) > 1:
        raise ValueError(f"expected text is ambiguous: it matches {len(candidates)} times at line {start} in {rel}; "
                         "pass end_line to choose one")
    return candidates[0]


def _resolve_bash() -> str:
    # 找到可执行的 bash：Windows 上先看 Git 安装目录，再看 PATH；POSIX 上只认 /bin/bash。
    # 找不到就直接报错，不回退到 cmd 或 PowerShell。
    global _BASH_PATH
    if _BASH_PATH is not None:
        return _BASH_PATH
    if os.name == "nt":
        candidates = [
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
            os.path.expandvars(r"%LOCALAPPDATA%\Programs\Git\bin\bash.exe"),
            shutil.which("bash.exe"),
            shutil.which("bash"),
        ]
        for candidate in candidates:
            if candidate and os.path.isfile(candidate):
                _BASH_PATH = candidate
                return candidate
        raise FileNotFoundError("Git for Windows bash not found; install Git for Windows or add bash.exe to PATH")
    posix = "/bin/bash"
    if os.path.isfile(posix):
        _BASH_PATH = posix
        return posix
    raise FileNotFoundError(f"bash not found at {posix}")

# 环境工具与执行它的方法：直接执行的工具，与以进程执行、可以超时与取消的工具
_HANDLERS = {
    "read_file": "_read_file",
    "list_files": "_list_files",
    "search": "_search",
    "read_range": "_read_range",
    "read_external_source": "_read_external_source",
    "write_file": "_write_file",
    "edit_range": "_edit_range",
    "delete_file": "_delete_file",
    "move_file": "_move_file",
    "read_output": "_read_output",
    "stop_job": "_stop_job",
}
_PROCESSES = {"run_check": "_run_check", "run_baseline_check": "_run_baseline_check", "bash": "_bash", "fetch_url": "_fetch", "mcp": "_mcp",
              "browser": "_browser",
              "trial_start": "_trial_start", "trial_open": "_trial_open",
              "trial_output": "_trial_output", "trial_stop": "_trial_stop"}

# MCP 调用的参数里执行环境自己写的键（现在没有）：保留这个清单供以后扩展，模型给出的其余键原样交回服务器
_MCP_PRIVATE_ARGUMENTS = frozenset({})

# 动作类别与属于它的工具：执行环境按类别分派，再从上面两种执行方式里按实际工具名取执行方法。
# 实际工具名仍供工具许可、提案与装配读取；新增的类别由各自的处理分支提供（网络取回与 MCP docs/design/network-and-mcp.md「本机的做法」）。
# MCP 类别的工具名是各事项自己的动态别名，静态清单列不出它们：类别进入唯一的处理方法（_PROCESSES["mcp"]），
# 由会话表核对别名并还原原名
_KIND_TOOLS = {
    "read": frozenset({"read_file", "list_files", "search", "read_range", "read_external_source"}),
    "fetch": frozenset({"fetch_url"}),
    "write": frozenset({"write_file", "edit_range", "delete_file", "move_file"}),
    "check": frozenset({"run_check", "run_baseline_check"}),
    "command": frozenset({"bash", "read_output", "stop_job"}),
    "mcp": frozenset(),
    "trial": frozenset({"trial_start", "trial_open", "trial_output", "trial_stop"}),
    # 浏览器类别的工具由 #147 从 Playwright MCP 的 tools/list 生成，#1184 起能执行：分派按类别进入
    # 唯一的处理方法（_PROCESSES["browser"]），地址与路径的拒绝在那一边
    "browser": frozenset(BROWSER_TOOL_NAMES),
}

# 定义中的环境工具，只要出现在某个部门或事项种类的工具清单里（模型可能被提供它），就要在它动作类别的
# 分派里有执行方法，否则启动失败。试用与浏览器工具的定义先随系统发布（工单 #147），到 #1182、#1184 能执行时
# 才放进工具清单：只写进定义、还没有在任何清单里出现的工具不需要实现。一个类别共用一个处理方法时
# （MCP 的别名、浏览器工具），分派表里的键是动作类别，不是工具名
_OFFERED_TOOLS = frozenset(tool for role in DEFINITIONS.roles.values() for tool in role.tools) | frozenset(
    tool for kind in DEFINITIONS.work_items.kinds.values()
    for work in kind.departments.values() for tool in work.tools)
_UNIMPLEMENTED = sorted(name for name, tool in DEFINITIONS.tools.items()
                        if tool.kind == "environment" and name in _OFFERED_TOOLS
                        and (name not in _KIND_TOOLS.get(tool.action, ())
                             or (name not in _HANDLERS and name not in _PROCESSES
                                 and tool.action not in _PROCESSES)))
if _UNIMPLEMENTED:
    raise DefinitionError([("tools.json", name, "执行环境没有这个环境工具的实现") for name in _UNIMPLEMENTED])


@dataclass(frozen=True)
class _Finished:
    # 一个进程的结束：completed、timeout 或 cancelled，以及截至结束时的输出。
    # stopped 说明整棵进程树确实停了没有（确实杀不掉时回执要说清楚，不把「已停止」当结论写出去），
    # left_behind 说明命令结束时它留下了子进程（那些进程随这次调用一起结束了）
    status: str
    returncode: int | None
    stdout: str
    stderr: str
    stopped: bool = True
    left_behind: bool = False

class _Job:
    def __init__(
        self,
        job_id: str,
        output_path: Path,
        process: subprocess.Popen[Any] | None = None,
        file_handle: Any = None,
        status: str = "running",
        exit_code: int | None = None,
        timer: threading.Timer | None = None,
        session_id: str | None = None,
        workspace_root: Path | None = None,
        tree: ProcessTree | None = None,
    ) -> None:
        self.job_id = job_id
        self.output_path = output_path
        self.process = process
        self.file_handle = file_handle
        self.status = status
        self.exit_code = exit_code
        self.timer = timer
        self.session_id = session_id
        self.workspace_root = workspace_root
        # 这个后台作业的整棵进程树（工单 #1215）：直接子进程退出以后它留下的子进程还在树里，
        # 按直接子进程的进程号结束打不到它们
        self.tree = tree
        self.read_offset = 0
        # 上一次结束整棵树时它是否确实停了下来
        self._tree_stopped = True
        # 后台作业的时限到了由计时器线程调 stop()，读输出与停止来自另一条线程：状态与句柄只能
        # 在锁里改，否则两边同时关同一个句柄会关到别人刚拿到的那一个
        self._lock = Lock()
        # 已经结束过时的回执：重复调 stop() 交回同一条，不再动已经放掉的资源
        self._stop_receipt: dict[str, Any] | None = None

    def read(self) -> dict[str, Any]:
        with self._lock:
            return self._read()

    def _read(self) -> dict[str, Any]:
        if self.status == "running" and self.process is not None:
            ret = self.process.poll()
            if ret is not None:
                self.status = "exited"
                self.exit_code = ret
                if self.timer is not None:
                    self.timer.cancel()
                    self.timer = None
                if self.file_handle is not None:
                    self.file_handle.close()
                    self.file_handle = None

        chunk = ""
        if self.output_path.exists():
            full_text = redact_text(_text(self.output_path.read_bytes()))
            if self.read_offset < len(full_text):
                chunk = full_text[self.read_offset:]
                self.read_offset = len(full_text)

        return {
            "job_id": self.job_id,
            "output": chunk,
            "status": self.status,
            "exit_code": self.exit_code,
        }

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if self._stop_receipt is not None:
                return dict(self._stop_receipt)
            receipt = self._stop()
            self._stop_receipt = dict(receipt)
            return receipt

    def _stop(self) -> dict[str, Any]:
        if self.status == "running" and self.process is not None:
            ret = self.process.poll()
            if ret is not None:
                self.status = "exited"
                self.exit_code = ret
            else:
                self.status = "stopped"
        elif self.status == "running":
            self.status = "stopped"
        # 直接子进程已经退出时它留下的子进程还在树里：无论哪一种都结束整棵树（工单 #1215）
        left_behind = self.status == "exited" and self._tree_has_processes()
        self._stop_tree()

        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.file_handle is not None:
            self.file_handle.close()
            self.file_handle = None

        if self.status == "exited":
            output_msg = f"job {self.job_id} has already exited"
            if self.exit_code is not None:
                output_msg += f" with exit code {self.exit_code}"
            if left_behind:
                output_msg += "; the processes it left behind were stopped"
            return {
                "job_id": self.job_id,
                "output": output_msg,
                "status": self.status,
                "exit_code": self.exit_code,
            }
        stopped = self._tree_stopped
        return {
            "job_id": self.job_id,
            "output": (f"job {self.job_id} was stopped; the process tree was stopped" if stopped
                       else f"job {self.job_id} was stopped; some processes from the job could not be stopped"),
            "status": self.status,
            "exit_code": self.exit_code,
        }

    def _tree_has_processes(self) -> bool:
        return self.tree is not None and self.tree.has_live_processes()

    def _stop_tree(self) -> None:
        # 结束整棵树并等它真正停下；停不下来时记下来，回执里如实写
        if self.tree is None:
            return
        self.tree.stop()
        stopped = self.tree.wait_stopped(STOP_LIMIT_SEC)
        if self.process is not None and self.process.poll() is None:
            try:
                self.process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                pass
        self.tree.close()
        self._tree_stopped = stopped
        self.tree = None


class BackgroundJobTable:
    def __init__(self) -> None:
        self._jobs: dict[str, _Job] = {}
        self._lock = Lock()

    def register(self, job: _Job) -> None:
        with self._lock:
            self._jobs[job.job_id] = job

    def read_output(self, job_id: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.session_id != session_id:
                return {"job_id": job_id, "output": "", "status": "ended", "exit_code": None}
            return job.read()

    def stop_job(self, job_id: str, session_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.session_id != session_id:
                return {"job_id": job_id, "output": f"job {job_id} has ended", "status": "ended", "exit_code": None}
            return job.stop()

    def stop_for_sessions(self, session_ids: Iterable[str]) -> None:
        targets = set(session_ids)
        with self._lock:
            for job in list(self._jobs.values()):
                if job.session_id in targets:
                    job.stop()

    def stop_and_remove_for_workspace(self, session_id: str, workspace_root: Path | str) -> None:
        target_root = Path(workspace_root).resolve()
        with self._lock:
            matching = [
                job_id for job_id, job in self._jobs.items()
                if job.session_id == session_id and job.workspace_root is not None and job.workspace_root.resolve() == target_root
            ]
            for job_id in matching:
                job = self._jobs.pop(job_id)
                job.stop()

    def get_status(self, job_id: str) -> str | None:
        # 只读状态查询：不读取输出、不移动 read_output 读取位置
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            if job.status == "running" and job.process is not None:
                if job.process.poll() is not None:
                    return "exited"
            return job.status


class LocalEnvironment:
    def __init__(
        self,
        workspace: Workspace,
        check_timeout_sec: int = DEFINITIONS.rule_value("check_timeout_sec"),
        *,
        jobs: BackgroundJobTable | None = None,
        session_id: str | None = None,
        artifacts: ArtifactStore | None = None,
        run_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        mcp_sessions: Any | None = None,
        check_materials: Mapping[str, tuple[str, ...]] | None = None,
        trials: TrialSessionTable | None = None,
        browsers: BrowserSessions | None = None,
        run_root: str | Path | None = None,
    ) -> None:
        self.workspace = workspace
        self._check_timeout_sec = check_timeout_sec
        self._jobs = jobs
        self._session_id = session_id
        # 写入范围是检查材料的角色与它们能写的目录（工单 #1390）：调用方交的是这个事项所用的那份定义
        # 推出的结果，没有交时是当前加载的那份定义
        self._check_materials = dict(check_material_paths() if check_materials is None else check_materials)
        self._material_dirs = {directory for paths in self._check_materials.values() for directory in paths}
        # 这个 run 的检查材料目录：定义声明的第一个目录，没有声明时是旧定义的那一个
        self._materials_dir = next((paths[0] for paths in self._check_materials.values() if paths),
                                   CHECK_MATERIALS_DIR)
        # 这个 run 的外部来源工件：read_external_source 只读这个 run 的工件库
        self._artifacts = artifacts
        self._run_id = run_id
        # 这个 run 冻结的参数取值（工单 #1189）；直接构造环境（测试、没有冻结字典的旧 run）时为空
        self._parameters = dict(parameters or {})
        # 这个 run 的 MCP 会话表（网络与 MCP docs/design/network-and-mcp.md「运行规则」，工单 #1175）：
        # 每个 run 每台服务器一个实例，第一次 MCP 调用时启动，run 结束时由持有它的一方关闭；
        # 没有 MCP 设置的 run（大多数 run 与旧事项）为空，环境工具的分派不受影响
        self.mcp_sessions = mcp_sessions
        # 这个 run 的试用会话表（浏览器与 computer use docs/design/browser-and-computer-use.md「试用工具」，工单 #1182）：
        # 会话跨激活保留（一个部门同一时刻最多一个会话），由 Workspaces 持有；直接构造环境时各自一份
        self._trials = trials if trials is not None else TrialSessionTable()
        # 这个 run 的浏览器会话表（工单 #1184）：网页种类的试用会话建立与结束时
        # 由这里启动与关闭 Playwright MCP；动作按（run、部门）找到会话。与试用会话一样由 Workspaces 持有
        self.browsers = browsers if browsers is not None else BrowserSessions(artifacts)
        # 运行工作区的根：试用副本放在它旁边的 trials/ 下，与检查工作区同一种摆法
        self._run_root = Path(run_root) if run_root is not None else self.workspace.root
        # 质检的试用副本来源：这次检查的交付快照的清单（由 Workspaces 在激活开始时交来）；
        # 工程没有这一项，trial_start 时封存当前的运行工作区
        self._trial_source: CapturedTree | None = None
        # 基线副本的来源：事项起点树与起点到交付的改动清单（由 Workspaces 在激活开始时交来，工单 #1181）；
        # 没有绑定时基线检查拒绝执行
        self._baseline_source: CapturedTree | None = None
        self._baseline_changed: tuple[str, ...] = ()
        # 基线命令与声明文件内容的来源：当前交付的说明（同名检查的命令）与封存的交付树（声明文件的内容），
        # 由 Workspaces 在激活开始时交来；没有绑定时基线检查按没有交付记录拒绝执行
        self._delivery_checks: tuple[dict[str, Any], ...] = ()
        self._delivery_tree: CapturedTree | None = None
        # 当前交付说明里的启动方式（由 Workspaces 在激活开始时交来）：trial_open 只接受这里的名称。
        # 复核由引擎在工具许可时已经做过一次，这里是执行之前的同一套核对
        self._launch_methods: list[dict[str, Any]] = []
        # 提交时封存这一版的树（工单 #1579）：交出的成果有核验角色核验的角色才有，由 Workspaces 在
        # 这个部门的环境上绑定；其余角色没有这一项，snapshot 照旧只读取
        self._seal: Callable[[WorkspaceSnapshot], None] | None = None
        # 正在进行的动作与它的停止信号；取消在动作开始之前到达时先记下，开始时不执行
        self._lock = Lock()
        self._running: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Event]] = {}
        self._cancelled: set[str] = set()
        self._handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            name: getattr(self, method) for name, method in _HANDLERS.items()}
        self._processes: dict[str, Callable[[Action, asyncio.Event], Awaitable[tuple[Any, str]]]] = {
            name: getattr(self, method) for name, method in _PROCESSES.items()}
    def _limit(self, name: str, default: Any) -> Any:
        # 这个 run 冻结的参数取值；没有冻结字典时用定义文件里的初始值（工单 #1189）
        value = self._parameters.get(name)
        return default if value is None else value

    def _output_limit(self) -> int:
        return int(self._limit('tool_output_limit', _OUTPUT_LIMIT))


    @classmethod
    def establish(
        cls,
        root: str | Path,
        tree: CapturedTree | None,
        *,
        check_timeout_sec: int = DEFINITIONS.rule_value("check_timeout_sec"),
        jobs: BackgroundJobTable | None = None,
        session_id: str | None = None,
        artifacts: ArtifactStore | None = None,
        run_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        mcp_sessions: Any | None = None,
        check_materials: Mapping[str, tuple[str, ...]] | None = None,
        trials: TrialSessionTable | None = None,
        browsers: BrowserSessions | None = None,
        run_root: str | Path | None = None,
    ) -> LocalEnvironment:
        # 从封存快照建立工作区：快照给出时按它的内容新建目录并核对，没有快照时建立空的工作区
        if tree is not None:
            Path(root).parent.mkdir(parents=True, exist_ok=True)
            materialize_tree(tree, root)
        return cls(Workspace(root), check_timeout_sec=check_timeout_sec, jobs=jobs, session_id=session_id,
                   artifacts=artifacts, run_id=run_id, parameters=parameters, mcp_sessions=mcp_sessions,
                   check_materials=check_materials, trials=trials, browsers=browsers, run_root=run_root)

    @classmethod
    def open(
        cls,
        root: str | Path,
        *,
        check_timeout_sec: int = DEFINITIONS.rule_value("check_timeout_sec"),
        jobs: BackgroundJobTable | None = None,
        session_id: str | None = None,
        artifacts: ArtifactStore | None = None,
        run_id: str | None = None,
        parameters: Mapping[str, Any] | None = None,
        mcp_sessions: Any | None = None,
        check_materials: Mapping[str, tuple[str, ...]] | None = None,
        trials: TrialSessionTable | None = None,
        browsers: BrowserSessions | None = None,
        run_root: str | Path | None = None,
    ) -> LocalEnvironment:
        # 打开已经建立的工作区
        return cls(Workspace(root), check_timeout_sec=check_timeout_sec, jobs=jobs, session_id=session_id,
                   artifacts=artifacts, run_id=run_id, parameters=parameters, mcp_sessions=mcp_sessions,
                   check_materials=check_materials, trials=trials, browsers=browsers, run_root=run_root)

    def _limit(self, name: str, default: Any) -> Any:
        # 这个 run 冻结的参数取值；没有冻结字典时用定义文件里的初始值（工单 #1189）
        value = self._parameters.get(name)
        return default if value is None else value

    def _output_limit(self) -> int:
        return int(self._limit('tool_output_limit', _OUTPUT_LIMIT))

    def bind_check(self, *, activation_id: str | None, product_spec_hash: str | None,
                   delivery_spec_hash: str | None, effective_contract_hash: str | None = None) -> None:
        # 这次激活的运行状态身份随检查回执记录，供 U 判断回执是否属于当前有效的合同与快照
        self.workspace.bind_check(
            activation_id=activation_id, product_spec_hash=product_spec_hash,
            delivery_spec_hash=delivery_spec_hash, effective_contract_hash=effective_contract_hash,
        )

    def bind_trial_source(self, tree: CapturedTree | None) -> None:
        # 这个会话的试用副本来源（浏览器与 computer use docs/design/browser-and-computer-use.md「试用工具」）：质检按当前交付快照的清单
        # 建立副本，工程没有这一项，trial_start 时封存运行工作区
        self._trial_source = tree

    def bind_baseline_source(self, tree: CapturedTree | None, changed: tuple[str, ...] = ()) -> None:
        # 基线副本的来源（检验的有效性 docs/design/independent-verification.md「检验的有效性」，工单 #1181）：事项起点树的引用，以及起点到
        # 交付的改动清单（声明涉及的交付文件必须属于它）。事项返工时起点树保持不变（run_created 里
        # 记下的采纳成果或起始文件夹快照），由 Workspaces 在激活开始时交来；
        # 直接构造环境的测试没有绑定时按没有基线处理
        self._baseline_source = tree
        self._baseline_changed = tuple(changed)

    def bind_delivery_checks(self, checks: list[dict[str, Any]] | None,
                             tree: CapturedTree | None) -> None:
        # 基线命令与声明文件内容的来源（工单 #1181）：交付说明里记录的检查（name → command）与封存的交付树。
        # 质检声明文件时内容从封存树取，不读检查工作区
        self._delivery_checks = tuple(dict(item) for item in (checks or ()) if isinstance(item, dict))
        self._delivery_tree = tree

    def bind_launch_methods(self, methods: list[dict[str, Any]] | None) -> None:
        # 当前交付说明里的启动方式：trial_open 的名称按它解析（docs/design/browser-and-computer-use.md「试用工具」）
        self._launch_methods = [dict(item) for item in (methods or []) if isinstance(item, dict)]

    def bind_seal(self, seal: Callable[[WorkspaceSnapshot], None] | None) -> None:
        # 提交时封存这一版的树（工单 #1579）：交出的成果有核验角色核验的角色（按定义里的核验声明取），
        # 主机在它为提交读取快照时把这棵树存下来，核验角色的检查副本从它建立。
        # 谁绑这一项由 Workspaces 按事项冻结的定义判，执行环境不认部门名与成果种类名
        self._seal = seal

    def verify_tree(self, snapshot: WorkspaceSnapshot) -> None:
        # 交付核对：当前公开树仍与判断所依据的快照一致
        if self.workspace.snapshot().tree.manifest != snapshot.tree.manifest:
            raise TreeError("Public tree does not match the complete recorded manifest")

    def capture_qa_tests(self) -> CapturedTree:
        qa_dir = self.workspace.root / self._materials_dir
        if qa_dir.is_dir():
            return capture_public_tree(qa_dir)
        return CapturedTree((), ())
    def qa_tests_digest(self) -> str | None:
        return qa_tests_digest(self.capture_qa_tests())


    def place_qa_tests(self, tree: CapturedTree | None) -> None:
        qa_dir = self.workspace.root / self._materials_dir
        if tree is not None:
            materialize_tree(tree, qa_dir)
        else:
            qa_dir.mkdir(parents=True, exist_ok=True)

    async def perform(self, action: Action) -> ActionReceipt:
        # 按动作类别分派（总图第四节「动作」缝）：同一类里按实际工具名取执行方法；新的动作类别不在本机执行
        # 环境的处理分支里，立刻失败。工具的执行出错时回执为 failed，错误说明交回模型；工作区出现公开树无法
        # 表示的条目时（UnrepresentableWorkspace），按原样传出，由步骤驱动以 workspace_unrepresentable 暂停运行。
        # MCP 动作的动态别名不在静态清单里：分派按类别交给唯一的处理方法，别名与原名由会话表核对
        # 执行过的动作在回执里带动作前后的两个树摘要与终点快照的引用（工单 #1398）；拒绝与动作开始
        # 之前的取消没有执行，回执里这两项为空
        tools = _KIND_TOOLS.get(action.kind)
        if tools is None:
            raise ValueError(f"the local environment does not execute {action.kind} actions")
        if action.kind != "mcp" and action.tool not in tools:
            raise ValueError(f"{action.tool} is not a {action.kind} action")
        process = self._processes.get(action.tool)
        if process is None and action.kind in {"mcp", "browser"}:
            # 这两类的执行方法按动作类别取（_PROCESSES 里的 "mcp"、"browser"）：MCP 的别名与浏览器工具名
            # 都不到分派表里逐项登记，名称的核对在处理方法里
            process = self._processes.get(action.kind)
        if process is None:
            handler = self._handlers.get(action.tool)
            if handler is None:
                raise ValueError(f"{action.tool} is not a {action.kind} action")
        else:
            handler = None
        if action.department not in self._check_materials and action.tool in self._handlers:
            # 检查材料目录只由写入范围是检查材料的角色读写（工单 #1390）：别的角色连读都拒绝
            for key in ("path", "source", "destination", "prefix"):
                val = action.input.get(key)
                if isinstance(val, str) and (val.replace("\\", "/").strip("/").split("/")[0] in self._material_dirs):
                    return ActionReceipt(action_id=action.action_id, status="failed",
                                         error=f"拒绝访问 {val}：这是检查材料")
        stop = asyncio.Event()
        with self._lock:
            if action.action_id in self._cancelled:
                self._cancelled.discard(action.action_id)
                return ActionReceipt(action_id=action.action_id, status="cancelled",
                                     error="The action was cancelled before it started.")
            self._running[action.action_id] = (asyncio.get_running_loop(), stop)
        before: TreeFacts | None = None
        try:
            # 动作前的公开树（工单 #1398）：与动作结束以后的读取一起构成回执里的前后差异
            before = await asyncio.to_thread(self._tree_facts)
            if process is not None:
                result = await process(action, stop)
                # 登记命令结束后主机立即取得的公开树核对结果随回执交回：附在回执上，步骤驱动在
                # 回执照常记录之后按它以 workspace_unrepresentable 暂停
                output, status, workspace_error = result if len(result) == 3 else (*result, None)
                if workspace_error is not None:
                    output = {**output, "workspace_unrepresentable": workspace_error}
            else:
                output, status = await asyncio.to_thread(handler, action.input), "completed"
        except UnrepresentableWorkspace:
            raise
        except IgnoreRulesUndecidable:
            # 主机判断不了忽略规则：动作路径上遇到它不交失败回执，交给步骤驱动以 host_commit_error 停止事项
            # （docs/design/local-tools.md「工具边界」，工单 #604）
            raise
        except TrialStartFailed as exc:
            # 试用会话没有建立（缺少程序、就绪超时、进程提前退出、启动方式不可用）：
            # 失败回执带启动输出，会话不建立（浏览器与 computer use docs/design/browser-and-computer-use.md「试用工具」与故障矩阵）；
            # 开始之前被取消时按取消交回，进程树已经结束
            tree_change, after_ref = await asyncio.to_thread(self._tree_evidence, before)
            if exc.cancelled:
                return ActionReceipt(action_id=action.action_id, status="cancelled", output=exc.output,
                                     tree_change=tree_change, after_snapshot_ref=after_ref)
            return ActionReceipt(action_id=action.action_id, status="failed", output=exc.output,
                                 error=str(exc), tree_change=tree_change, after_snapshot_ref=after_ref)
        except FetchRefused as exc:
            # 地址指向服务自己：动作被拒绝，回执标 refused 并带原因，作为工具结果交回（工单 #1170）
            return ActionReceipt.refusal(action.action_id, str(exc))
        except BrowserRefused as exc:
            # 浏览器动作的拒绝（工单 #1184）：导航目标指向服务自己的地址与端口，或本地文件路径在
            # 试用副本之外。回执标 refused，原因作为工具结果交回
            return ActionReceipt.refusal(action.action_id, str(exc))
        except BrowserSessionFailed as exc:
            # 浏览器会话没有建立、已经中断，或执行时 Playwright MCP 退出：
            # 回执为失败，带会话记录（状态已记为中断）
            tree_change, after_ref = await asyncio.to_thread(self._tree_evidence, before)
            return ActionReceipt(action_id=action.action_id, status="failed", output=exc.output,
                                 error=str(exc), tree_change=tree_change, after_snapshot_ref=after_ref)
        except McpRefused as exc:
            # 工具许可与名称表（网络与 MCP docs/design/network-and-mcp.md「工具许可」）：别名不在这个事项的名称表里等拒绝情形，
            # 回执标 refused 并带原因，作为工具结果交回（工单 #1170 的回执字段）
            return ActionReceipt.refusal(action.action_id, str(exc))
        except Exception as exc:
            # 动作没有完成时同样带上前后差异：读回执的一方据此判断工作区有没有被改动（工单 #1398）
            tree_change, after_ref = await asyncio.to_thread(self._tree_evidence, before)
            return ActionReceipt(action_id=action.action_id, status="failed", error=str(exc),
                                 tree_change=tree_change, after_snapshot_ref=after_ref)
        finally:
            with self._lock:
                self._running.pop(action.action_id, None)
        tree_change, after_ref = await asyncio.to_thread(
            self._tree_evidence, before, reuse_before=action.kind == "read")
        return ActionReceipt(action_id=action.action_id, status=status, output=output,
                             tree_change=tree_change, after_snapshot_ref=after_ref)

    def _tree_facts(self) -> TreeFacts | None:
        # 公开树事实取自与 query 同一次读取。工作区里有无法表示的条目时为空：动作照常执行，
        # 能修好工作区的动作（例如删掉那个条目）不因为取不到快照而被挡住
        try:
            return self.workspace.snapshot().facts
        except TreeError:
            return None

    def _tree_evidence(
        self, before: TreeFacts | None, *, reuse_before: bool = False,
    ) -> tuple[TreeChange | None, SnapshotRef | None]:
        # 回执里的前后差异与终点快照的引用（工单 #1398）：动作结束以后读一次公开树，与动作前的那次
        # 配成一对；纯读动作不改动工作区，直接复用动作前快照避免大仓库双倍全树哈希；两次读数有一次取不到时这两项都为空
        after = before if reuse_before else self._tree_facts()
        change = None if before is None or after is None else TreeChange(
            before_digest=before.digest, after_digest=after.digest)
        return change, None if after is None else self._snapshot_ref(after)

    def _snapshot_ref(self, tree: TreeFacts) -> SnapshotRef | None:
        # 终点快照存进这个 run 的工件区域：与事件 tool_called 上的 after_snapshot_ref 是同一份内容、
        # 同一种引用，读回执的一方不用再去事件载荷里找快照。没有工件区域时只交回两个树摘要
        if self._artifacts is None or self._run_id is None:
            return None
        ref = self._artifacts.put(self._run_id, "snapshot/after", json_dumps(snapshot_payload(tree)),
                                  media_type="application/json")
        return SnapshotRef(kind=ref.kind, content_hash=ref.content_hash, path=ref.path,
                           media_type=ref.media_type)

    def cancel(self, action_id: str) -> None:
        # 可以从任何线程调用。在锁内安排停止：登记在动作结束时于它的事件循环中移除，持有锁期间事件循环一定仍在运行
        with self._lock:
            running = self._running.get(action_id)
            if running is None:
                self._cancelled.add(action_id)
                return
            loop, stop = running
            loop.call_soon_threadsafe(stop.set)

    def query(self, query: FactsQuery) -> WorkspaceFacts:
        tree = self.workspace.snapshot().facts if query.tree else None
        return WorkspaceFacts(tree=tree, paths={path: self._path(path) for path in query.paths})

    def snapshot(self) -> WorkspaceSnapshot:
        # 带文件内容的公开树与检查回执：提交交付时封存这份内容，判断使用同一次读取的事实（snapshot().facts）。
        # 交出的成果有核验角色核验的角色（按定义里的核验声明取）在这一刻把树交给封存（工单 #1579）：
        # 核验角色的检查副本从这一版建立，与提交判断所依据的树是同一棵
        snapshot = self.workspace.snapshot()
        if self._seal is not None:
            self._seal(snapshot)
        return snapshot

    def _path(self, rel: str) -> PathFacts:
        # 规范形式：按公开树规则解析以后在工作区中的相对路径；私有、逃逸、链接与歧义的名称给出原因
        try:
            target = self.workspace.resolve(rel)
            canonical = target.relative_to(self.workspace.root).as_posix()
            kind = ("missing" if not os.path.lexists(target)
                    else "directory" if target.is_dir() else "file")
        except (OSError, ValueError) as exc:
            return PathFacts(error=str(exc))
        return PathFacts(canonical=canonical, kind=kind)

    def _read_file(self, args: dict[str, Any]) -> str:
        return self.workspace.read_file(str(args["path"]))

    def _list_files(self, args: dict[str, Any]) -> list[str]:
        prefix = args.get("prefix")
        return self.workspace.list_files(None if prefix in (None, "") else str(prefix))

    def _search(self, args: dict[str, Any]) -> dict[str, Any]:
        pattern = args.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError("search requires a non-empty pattern")
        compiled = re.compile(pattern)
        scope = args.get("path")
        scope_rel = None if scope in (None, "") else str(scope).rstrip("/")
        page_size = _page_size(args.get("max_results"))
        offset = 0
        cursor_arg = args.get("cursor")
        cursor: dict[str, Any] | None = None
        if cursor_arg not in (None, ""):
            cursor = _decode_cursor(str(cursor_arg), kind="search")
            if cursor.get("pattern") != pattern or cursor.get("path") != scope_rel or cursor.get("page_size") != page_size:
                raise ValueError("cursor does not match the current search arguments")
            offset = cursor["offset"]
        snapshot = self.workspace.snapshot()
        digest = snapshot.digest
        if cursor is not None and cursor.get("digest") != digest:
            raise ValueError("workspace changed since the cursor was issued; start a new search")
        if scope_rel is None:
            files = list(snapshot.tree.files)
        else:
            # 作用域同样走公开路径校验，私有、逃逸、链接与歧义路径直接报错
            target = self.workspace.resolve(scope_rel)
            if not os.path.lexists(target):
                raise FileNotFoundError(f"search scope not found: {scope_rel}")
            if target.is_dir():
                files = [item for item in snapshot.tree.files
                         if item.path == scope_rel or item.path.startswith(scope_rel + "/")]
            else:
                files = [item for item in snapshot.tree.files if item.path == scope_rel]
                if not files:
                    raise FileNotFoundError(f"search scope not found: {scope_rel}")
        matches: list[dict[str, Any]] = []
        for item in files:
            # 二进制内容按替换字符解码后同样参与匹配，作用域内不静默跳过任何文件
            for number, line in enumerate(item.data.decode("utf-8", errors="replace").splitlines(), 1):
                if compiled.search(line):
                    matches.append({"path": item.path, "line": number, "snippet": _clip_snippet(line)})
        page = matches[offset:offset + page_size]
        truncated = offset + len(page) < len(matches)
        page, truncated = _fit_match_page(page, truncated, self._output_limit())
        return {
            "pattern": pattern,
            "path": scope_rel,
            "digest": digest,
            "matches": page,
            "total_matches": len(matches),
            "truncated": truncated,
            "next_cursor": _encode_cursor({
                "kind": "search", "pattern": pattern, "path": scope_rel,
                "page_size": page_size, "offset": offset + len(page), "digest": digest,
            }) if truncated else None,
        }

    def _read_range(self, args: dict[str, Any]) -> dict[str, Any]:
        rel = args.get("path")
        if not isinstance(rel, str) or not rel:
            raise ValueError("read_range requires a path")
        start = args.get("start_line")
        if type(start) is not int or start < 1:
            raise ValueError("start_line must be an integer >= 1")
        end = args.get("end_line")
        if end is not None and (type(end) is not int or end < start):
            raise ValueError("end_line must be an integer >= start_line")
        offset = start
        cursor: dict[str, Any] | None = None
        cursor_arg = args.get("cursor")
        if cursor_arg not in (None, ""):
            cursor = _decode_cursor(str(cursor_arg), kind="read_range")
            if cursor.get("path") != rel or cursor.get("start_line") != start or cursor.get("end_line") != end:
                raise ValueError("cursor does not match the current read_range arguments")
            offset = cursor["offset"]
        self.workspace.resolve_readable(rel)
        snapshot = self.workspace.snapshot()
        digest = snapshot.digest
        if cursor is not None and cursor.get("digest") != digest:
            raise ValueError("workspace changed since the cursor was issued; start a new read")
        raw = next((item.data for item in snapshot.tree.files if item.path == rel), None)
        if raw is None:
            raise FileNotFoundError(f"file not found: {rel}")
        # 与 read_file 一致使用严格解码，二进制内容直接报错而不猜测
        numbered = list(enumerate(raw.decode("utf-8").splitlines(), 1))
        total = len(numbered)
        wanted = [(number, text) for number, text in numbered if number >= offset and (end is None or number <= end)]
        entries, consumed = _fit_line_entries(wanted, self._output_limit())
        truncated = consumed < len(wanted)
        next_offset = offset + consumed
        last = offset + consumed - 1
        return {
            "path": rel,
            "digest": digest,
            "content_hash": hash_bytes(raw),
            "start_line": offset,
            "end_line": last if consumed else min(total, offset - 1),
            "total_lines": total,
            "lines": entries,
            "truncated": truncated,
            "next_cursor": _encode_cursor({
                "kind": "read_range", "path": rel, "start_line": start, "end_line": end,
                "offset": next_offset, "digest": digest,
            }) if truncated else None,
        }

    def _read_external_source(self, args: dict[str, Any]) -> dict[str, Any]:
        # 读一份已经存下来的外部来源（网络取回与 MCP docs/design/network-and-mcp.md「内容与保存」）：按来源编号与行范围读，
        # 不重新取回；游标做法与 read_range 相同，并绑定这份正文的摘要
        source = args.get("source")
        if not isinstance(source, str) or not source:
            raise ValueError("read_external_source requires a source")
        start = args.get("start_line")
        if type(start) is not int or start < 1:
            raise ValueError("start_line must be an integer >= 1")
        end = args.get("end_line")
        if end is not None and (type(end) is not int or end < start):
            raise ValueError("end_line must be an integer >= start_line")
        offset = start
        cursor: dict[str, Any] | None = None
        cursor_arg = args.get("cursor")
        if cursor_arg not in (None, ""):
            cursor = _decode_cursor(str(cursor_arg), kind="read_external_source")
            if cursor.get("source") != source or cursor.get("start_line") != start or cursor.get("end_line") != end:
                raise ValueError("cursor does not match the current read_external_source arguments")
            offset = cursor["offset"]
        entry = self._external_source(source)
        if cursor is not None and cursor.get("content_hash") != entry.content_hash:
            raise ValueError("external source changed since the cursor was issued; start a new read")
        numbered = list(enumerate(entry.text.splitlines(), 1))
        total = len(numbered)
        wanted = [(number, text) for number, text in numbered if number >= offset and (end is None or number <= end)]
        entries, consumed = _fit_line_entries(wanted, self._output_limit())
        truncated = consumed < len(wanted)
        last = offset + consumed - 1
        return {
            "source": entry.source,
            "content_hash": entry.content_hash,
            "final_url": entry.final_url,
            "status_code": entry.status_code,
            "content_type": entry.content_type,
            "fetched_at": entry.fetched_at,
            "start_line": offset,
            "end_line": last if consumed else min(total, offset - 1),
            "total_lines": total,
            "lines": entries,
            "truncated": truncated,
            "next_cursor": _encode_cursor({
                "kind": "read_external_source", "source": source, "start_line": start, "end_line": end,
                "offset": offset + consumed, "content_hash": entry.content_hash,
            }) if truncated else None,
        }

    def _external_source(self, source: str) -> ExternalSource:
        # 这个 run 的外部来源工件：执行环境没有接上工件库时直接报错，不猜
        if self._artifacts is None or self._run_id is None:
            raise ValueError("external sources are not available in this environment")
        return self._artifacts.external_source(self._run_id, source)

    async def _fetch(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 取回一个网页（网络与 MCP docs/design/network-and-mcp.md「放置」、「网络取回」）：取回本身在 fetch 模块里，这里把正文存成
        # 这个 run 的外部来源工件，再把工件的第一页按 read_external_source 的同一套分页交回。
        # 地址指向服务自己时 fetch 模块抛 FetchRefused，由 perform 变成 refused 的回执
        url = action.input.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("fetch_url requires a url")
        if self._artifacts is None or self._run_id is None:
            raise ValueError("fetching requires an environment with an artifact store")
        try:
            receipt = await fetch_url(url.strip(), run_id=self._run_id, artifacts=self._artifacts, stop=stop)
        except FetchCancelled:
            return {"url": url.strip(), "reason": "the fetch was cancelled"}, "cancelled"
        page = self._read_external_source({"source": receipt.content_hash, "start_line": 1})
        return {
            "url": receipt.url,
            "final_url": receipt.final_url,
            "status_code": receipt.status_code,
            "content_type": receipt.content_type,
            "bytes": receipt.bytes,
            "download_truncated": receipt.download_truncated,
            "content_hash": receipt.content_hash,
            "ref": asdict(receipt.source_ref),
            "redirects": list(receipt.redirects),
            "duration_ms": receipt.duration_ms,
            "external_content": True,
            "notice": EXTERNAL_CONTENT_NOTICE,
            **page,
        }, "completed"

    async def _mcp(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 调用项目设置中 MCP 服务器的工具（网络与 MCP docs/design/network-and-mcp.md「工具许可」、「运行规则」、「调用与结果」，工单 #1175）。
        # 执行环境只认识这一个处理键（分派按动作类别进入，再按工具名取处理方法）；
        # 别名与原名由会话表还原：别名不在这个事项的名称表里时拒绝，原因作为工具结果交回。
        # 结果保存为这个 run 的外部来源工件（docs/design/network-and-mcp.md「调用与结果」，接 #1171 的工件路径），第一页按
        # read_external_source 的同一套分页交回；工具失败（is_error）交回错误文本，动作记为已完成
        alias = action.tool
        if self.mcp_sessions is None:
            raise McpRefused("这个 run 没有 MCP 会话表（没有冻结的 MCP 设置）")
        try:
            server, tool = self.mcp_sessions.original(alias)
        except UnknownToolAlias as unknown:
            raise McpRefused(str(unknown)) from unknown
        # 模型给出的参数就是工具的参数（事项定义里的参数结构按快照原样交给模型）
        arguments = {key: value for key, value in action.input.items() if key not in _MCP_PRIVATE_ARGUMENTS}
        outcome: McpOutcome = await self.mcp_sessions.call(alias, server, tool, arguments, stop=stop)
        if self._artifacts is None or self._run_id is None:
            raise RuntimeError("mcp results require an environment with an artifact store")
        source = f"mcp:{server}:{tool}"
        ref = self._artifacts.put_external_source(
            self._run_id, outcome.result_text, source=source, content_type="text/plain")
        page = self._read_external_source({"source": ref.content_hash, "start_line": 1})
        return {
            "server": server,
            "tool": tool,
            "alias": alias,
            "transport": outcome.transport,
            "is_error": outcome.is_error,
            "error_code": outcome.error_code,
            "duration_ms": outcome.elapsed_ms,
            "external_content": True,
            "notice": EXTERNAL_CONTENT_NOTICE,
            "ref": asdict(ref),
            **page,
        }, "completed"

    def _write_file(self, args: dict[str, Any]) -> str:
        return self.workspace.write_file(str(args["path"]), str(args["content"]))

    def _edit_range(self, args: dict[str, Any]) -> dict[str, Any]:
        rel = args.get("path")
        if not isinstance(rel, str) or not rel:
            raise ValueError("edit_range requires a path")
        # 行号是消歧用的提示，不再是必填（工单 #719）：原文唯一时按原文定位，行号可以过期
        start = args.get("start_line")
        if start is not None and (type(start) is not int or start < 1):
            raise ValueError("start_line must be an integer >= 1 when given")
        end = args.get("end_line")
        if end is not None and (type(end) is not int or end < 1):
            raise ValueError("end_line must be an integer >= 1 when given")
        if start is not None and end is not None and end < start:
            raise ValueError("end_line must be >= start_line when both are given")
        expected = args.get("expected_text")
        if not isinstance(expected, str) or not expected:
            raise ValueError("expected_text must be a non-empty string")
        new_text = args.get("new_text")
        if not isinstance(new_text, str):
            raise ValueError("new_text must be a string")
        expected_digest = args.get("expected_digest")
        if expected_digest is not None and (not isinstance(expected_digest, str) or not expected_digest):
            raise ValueError("expected_digest must be a file content hash string when given")
        for label, value in (("expected_text", expected), ("new_text", new_text)):
            try:
                value.encode("utf-8", errors="strict")
            except (UnicodeEncodeError, ValueError) as exc:
                raise ValueError(f"encoding difference: {label} cannot be encoded as UTF-8 identically") from exc
        # 路径校验复用公开树规则，私有、逃逸、链接与歧义名称直接报错；被忽略规则排除的路径拒绝编辑
        target = self.workspace.resolve_writable(rel)
        if not os.path.lexists(target):
            raise FileNotFoundError(f"file not found: {rel}")
        if not target.is_file():
            raise ValueError(f"edit_range requires an existing regular file: {rel}")
        # 原文按目标文件本身读取：公开树不含质检的测试材料目录（本地工具 docs/design/local-tools.md「工作区」），
        # 区间编辑与写入工具作用在同一批可写的目标文件上
        raw = target.read_bytes()
        # 文件级摘要只绑定目标文件，其它文件的改动不影响本次核对
        if expected_digest is not None and hash_bytes(raw) != expected_digest:
            raise ValueError("file changed since the read; re-read the span before editing")
        try:
            text = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError(f"encoding difference: {rel} is not valid UTF-8; re-read and use matching bytes") from exc
        # 与 read_range 一致按通用换行分行，落盘时保留原换行格式
        crlf = "\r\n" in text
        normalized = text.replace("\r\n", "\n")
        # 按原文定位要替换的那一段（工单 #719）：原文唯一时直接用它，行号可以是过期的
        offset = _locate_expected(normalized, expected, rel, start, end)
        new_lines = new_text.split("\n")
        # 命中的那一段按字符替换：前后的内容原样保留，尾换行也跟着保留
        replaced = normalized[:offset] + new_text + normalized[offset + len(expected):]
        if crlf:
            replaced = replaced.replace("\n", "\r\n")
        new_raw = replaced.encode("utf-8")
        # 全部核对通过后才落盘；任一拒绝都不触碰文件字节
        self.workspace.resolve(rel).write_bytes(new_raw)
        final = self.workspace.snapshot()
        first_line = normalized.count("\n", 0, offset) + 1
        return {
            "path": rel,
            "start_line": first_line,
            "end_line": first_line + len(new_lines) - 1,
            "total_lines": len(replaced.splitlines()),
            "digest": final.digest,
            "content_hash": hash_bytes(new_raw),
        }

    def _delete_file(self, args: dict[str, Any]) -> str:
        _require_reason(args)
        return self.workspace.delete_file(args["path"])

    def _move_file(self, args: dict[str, Any]) -> dict[str, str]:
        _require_reason(args)
        return self.workspace.move_file(args["source"], args["destination"])

    async def _bash(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str, str | None]:
        args = action.input
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("bash requires a non-empty command string")
        timeout_sec = args.get("timeout_sec")
        if timeout_sec is None:
            timeout_sec = self._limit("bash_timeout_default_sec", _BASH_TIMEOUT_DEFAULT)
        else:
            if type(timeout_sec) is not int or timeout_sec < 1:
                raise ValueError("timeout_sec must be a positive integer")
            timeout_sec = min(timeout_sec, self._limit("bash_timeout_max_sec", _BASH_TIMEOUT_MAX))
        snapshot = self.workspace.snapshot()
        expected = action.preconditions.tree_digest
        if expected is not None and snapshot.digest != expected:
            raise ValueError("the workspace changed after the tool permission; call bash again")

        if args.get("background") is True:
            if self._jobs is None or self._session_id is None:
                raise RuntimeError("background commands require an environment with a session context")
            job_id = new_id("job")
            directory = self.workspace.root / CHECKS_DIR / _BASH_OUTPUT_SUBDIR
            directory.mkdir(parents=True, exist_ok=True)
            output_path = directory / f"{job_id}.output"
            file_handle = open(output_path, "wb")

            spawn: dict[str, Any] = spawn_options()
            process = subprocess.Popen(
                [_resolve_bash(), "-c", command],
                cwd=str(self.workspace.root),
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                stdin=subprocess.DEVNULL,
                stdout=file_handle,
                stderr=subprocess.STDOUT,
                **spawn,
            )
            # 整棵树收进容器：stop_job 与会话结束时一次停掉它，包括直接子进程退出以后留下的子进程
            tree = ProcessTree()
            try:
                tree.attach(process.pid)
            except BaseException:
                # 放不进容器也放不出去的时候：结束它、关掉输出文件，不留在机器上
                tree.stop()
                tree.close()
                file_handle.close()
                raise
            job = _Job(
                job_id=job_id,
                output_path=output_path,
                process=process,
                file_handle=file_handle,
                status="running",
                session_id=self._session_id,
                workspace_root=self.workspace.root,
                tree=tree,
            )
            timer = threading.Timer(timeout_sec, job.stop)
            timer.daemon = True
            timer.start()
            job.timer = timer
            self._jobs.register(job)
            return {"job_id": job_id, "status": "running"}, "completed", None

        finished = await _run_process(
            [_resolve_bash(), "-c", command], self.workspace.root,
            {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}, timeout_sec, stop,
        )
        text = "\n".join(part for part in (finished.stdout.strip(), finished.stderr.strip()) if part)
        if finished.status == "timeout":
            exit_code, status = TIMEOUT_EXIT_CODE, "timeout"
            text = ((text + "\n") if text else "") + _tree_stopped_note("command timed out", timeout_sec,
                                                                      finished.stopped)
        elif finished.status == "cancelled":
            exit_code, status = CANCELLED_EXIT_CODE, "cancelled"
            text = ((text + "\n") if text else "") + _tree_stopped_note("command cancelled", None,
                                                                      finished.stopped)
        else:
            exit_code = finished.returncode
            status = "ok" if exit_code == 0 else "failed"
            if finished.left_behind:
                # 命令自己退出了，它留下的子进程随这次调用一起结束：要长期运行的服务用 background（工单 #1215）
                text = ((text + "\n") if text else "") + (
                    "the command left processes running; they were stopped with this call "
                    "(use background for a service that should keep running)")
        text = redact_text(text)
        meta = {"command": command, "exit_code": exit_code, "status": status,
                "snapshot_hash": snapshot.digest, "executor": "host"}

        workspace_error = None
        try:
            self.workspace.snapshot()
        except UnrepresentableWorkspace as exc:
            workspace_error = {"message": str(exc), "paths": list(exc.paths)}

        if len(text) <= self._output_limit():
            return {**meta, "output": text, "truncated": False}, finished.status, workspace_error

        if self._jobs is None or self._session_id is None:
            raise RuntimeError("truncated output requires an environment with a session context")

        job_id = new_id("job")
        directory = self.workspace.root / CHECKS_DIR / _BASH_OUTPUT_SUBDIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{job_id}.output"
        path.write_text(text, encoding="utf-8")

        page, cut = _bash_slice(text, 0, self._output_limit())
        job = _Job(
            job_id=job_id,
            output_path=path,
            process=None,
            file_handle=None,
            status="exited",
            exit_code=exit_code,
            session_id=self._session_id,
            workspace_root=self.workspace.root,
        )
        job.read_offset = cut
        self._jobs.register(job)

        truncated_marker = (
            f"\n...output truncated at {self._output_limit()} chars; the full output is saved, "
            f"use read_output with job_id {job_id!r} to read the rest"
        )
        return {
            **meta,
            "job_id": job_id,
            "output": page + truncated_marker,
            "truncated": True,
        }, finished.status, workspace_error

    def _read_output(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = args.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_id is required")
        if self._jobs is None or self._session_id is None:
            return {"job_id": job_id, "output": "", "status": "ended", "exit_code": None}
        return self._jobs.read_output(job_id, self._session_id)

    def _stop_job(self, args: dict[str, Any]) -> dict[str, Any]:
        job_id = args.get("job_id")
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("job_id is required")
        if self._jobs is None or self._session_id is None:
            return {"job_id": job_id, "output": f"job {job_id} has ended", "status": "ended", "exit_code": None}
        return self._jobs.stop_job(job_id, self._session_id)

    async def _run_check(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        args = action.input
        name = str(args.get("name") or "").strip()
        if not name:
            raise ValueError("check name is required")
        command = args.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError("run_check requires a non-empty command string; argv is not accepted")
        timeout_sec = args.get("timeout_sec")
        if timeout_sec is None:
            timeout_sec = self._check_timeout_sec
        else:
            if type(timeout_sec) is not int or timeout_sec < 1:
                raise ValueError("timeout_sec must be a positive integer")
            timeout_sec = min(timeout_sec, self._limit("check_timeout_max_sec", _CHECK_TIMEOUT_MAX))
        # 模型自报 exit_code 不是证据：这里只读主机执行结果，从不读取该字段
        snapshot = self.workspace.snapshot()
        original_digest = snapshot.digest
        with self.workspace.check_copy(snapshot.tree) as copy_root:
            # 检查副本里带上这个角色声明的那几个检查材料目录（工单 #1390）：写入范围是检查材料的角色
            # 才在副本里看得到自己的材料
            for directory in self._check_materials.get(action.department, ()):
                source = self.workspace.root / directory
                if source.exists():
                    shutil.copytree(source, copy_root / directory, dirs_exist_ok=True)
            finished = await _run_process(
                [_resolve_bash(), "-c", command], copy_root,
                {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                timeout_sec, stop,
            )
            if finished.status == "completed":
                exit_code = finished.returncode
                output = _summarize_output(finished.stdout, finished.stderr, self._output_limit())
            else:
                if finished.status == "timeout":
                    exit_code, output = TIMEOUT_EXIT_CODE, f"check timed out after {timeout_sec}s"
                else:
                    exit_code, output = CANCELLED_EXIT_CODE, "check cancelled; the process tree was stopped"
                if finished.stdout:
                    output += "\n" + finished.stdout
                if finished.stderr:
                    output += "\n" + finished.stderr
            snapshot_hash = original_digest
            verification_errors = []
            # A process result remains evidence even when its tested bytes cannot be verified.
            # 两处读取都按项目的忽略规则取得公开树；说明文字只出现标签，主机路径不进入模型可见的回执
            for label, root in (("tested tree", copy_root), ("source workspace", self.workspace.root)):
                try:
                    observed_digest = capture_public_tree(root, True).digest
                    if label == "tested tree":
                        snapshot_hash = observed_digest
                    if observed_digest != original_digest:
                        verification_errors.append(f"{label} changed")
                except IgnoreRulesUndecidable:
                    # 核对检查副本时主机判断不了忽略规则：不是「这一项没核对成」，而是整个事项没法继续读公开树，
                    # 以 host_commit_error 停止（docs/design/local-tools.md「工具边界」，工单 #604）
                    raise
                except Exception as exc:
                    verification_errors.append(f"{label} could not be verified: {exc}")
            tree_changed = bool(verification_errors)
            if tree_changed:
                output = (output + "\n" if output else "") + "; ".join(verification_errors)
                output += "; pass is not bound to the original snapshot"
            summary = redact_text(
                f"host-executed command={command} exit={exit_code}\n{output}".strip()
            )
            qa_tests_hash = None
            if action.department in self._check_materials:
                # 检查回执绑定这一刻的检查材料摘要：只有写检查材料的角色有
                qa_tests_hash = qa_tests_digest(self.capture_qa_tests())
            receipt = self.workspace.record_check(
                action.department,
                name,
                exit_code,
                summary,
                snapshot_hash=snapshot_hash,
                tree_changed=tree_changed,
                qa_tests_hash=qa_tests_hash,
                command=command,
            )
            return {
                "name": receipt.name,
                "exit_code": receipt.exit_code,
                "summary": receipt.summary,
                "snapshot_hash": receipt.snapshot_hash,
                "executor": "host",
                "tree_changed": receipt.tree_changed,
                "activation_id": receipt.activation_id,
                "product_spec_hash": receipt.product_spec_hash,
                "delivery_spec_hash": receipt.delivery_spec_hash,
                "effective_contract_hash": receipt.effective_contract_hash,
                "qa_tests_hash": receipt.qa_tests_hash,
                "command": receipt.command,
                "baseline": receipt.baseline,
            }, finished.status

    def _delivery_check_command(self, name: str, department: str | None = None) -> str | None:
        # 同名交付检查已经记录的命令：传入 department 时优先取主机在当前交付工作区上为该部门记录的
        # 非基线、未改树 run_check 命令（含质检编写 .yudao-qa-tests/ 后跑过的检查），
        # 未命中再回退交付封存时主机一起记下的工程 run_check 命令（DeliverySpec.checks）。
        # 基线运行不能改写命令：这里只取记录，模型给不出 command 这个参数
        if department:
            tree = self.query(FactsQuery(tree=True)).tree
            receipt = None if tree is None else tree.latest_check(department, name)
            if receipt is not None and isinstance(receipt.command, str) and receipt.command.strip():
                return receipt.command
        for check in getattr(self, "_delivery_checks", ()) or ():
            if isinstance(check, dict) and check.get("name") == name and isinstance(check.get("command"), str):
                return check["command"]
        return None

    async def _run_baseline_check(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 基线检查（检验的有效性 docs/design/independent-verification.md「检验的有效性」，工单 #1181）：主机在基线副本上运行同名交付检查，
        # 回执先写进检查工作区，提交放行决定读取事实时它已经在了。基线副本由事项起点树、这个部门的
        # 检查材料与声明的交付文件组成；命令取交付检查记录的那一条。时限、输出截断、进程树清理与
        # 树变化核对与 run_check 相同。退出码非零且不是 124（超时）或 130（取消）时基线失败，
        # 交付检查通过才有资格计入检验覆盖；124 与 130 记为无法运行。
        args = action.input
        name = str(args.get("name") or "").strip()
        if not name:
            raise ValueError("check name is required")
        declared = args.get("files")
        if declared is None:
            declared = []
        if not isinstance(declared, list) or any(not isinstance(item, str) or not item.strip()
                                                 for item in declared):
            raise ValueError("files must be a list of workspace-relative delivery file paths")
        declared = [item.strip().replace("\\", "/") for item in declared]
        if self._baseline_source is None:
            raise ValueError("the work item's start tree is not available for a baseline check; "
                             "the item started without a start tree or the archive cannot be read")
        start_paths = {item.path: hash_bytes(item.data) for item in self._baseline_source.files}
        unknown = sorted(set(declared) - set(self._baseline_changed))
        if unknown:
            raise ValueError("declared files must be paths changed between the start tree and the delivery: "
                             + ", ".join(unknown))
        command = self._delivery_check_command(name, action.department)
        if command is None:
            raise ValueError(f"the delivery records no check named {name!r}; run the delivery check first, "
                             "the baseline runs the same command")
        timeout_sec = self._check_timeout_sec
        # 两处动作前的读取（与 run_check 相同的树变化核对口径）：源工作区（检查工作区）在动作前的那次读取，
        # 与基线副本本身的摘要
        workspace_digest = self.workspace.snapshot().digest
        with self.workspace.check_copy(self._baseline_source) as copy_root:
            for directory in self._check_materials.get(action.department, ()):
                source = self.workspace.root / directory
                if source.exists():
                    shutil.copytree(source, copy_root / directory, dirs_exist_ok=True)
            for relative in declared:
                content = self._delivery_file(relative)
                if content is None:
                    raise ValueError(f"declared delivery file {relative!r} is not in the sealed delivery tree")
                target = copy_root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            original_digest = capture_public_tree(copy_root, True).digest
            finished = await _run_process(
                [_resolve_bash(), "-c", command], copy_root,
                {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
                timeout_sec, stop,
            )
            if finished.status == "completed":
                exit_code = finished.returncode
                output = _summarize_output(finished.stdout, finished.stderr, self._output_limit())
            else:
                if finished.status == "timeout":
                    exit_code, output = TIMEOUT_EXIT_CODE, f"check timed out after {timeout_sec}s"
                else:
                    exit_code, output = CANCELLED_EXIT_CODE, "check cancelled; the process tree was stopped"
                if finished.stdout:
                    output += "\n" + finished.stdout
                if finished.stderr:
                    output += "\n" + finished.stderr
            snapshot_hash = original_digest
            verification_errors = []
            # 树变化核对与 run_check 相同（说明文字只出现标签，主机路径不进入模型可见的回执）：
            # 基线副本与源工作区任何一个改了内容，通过都不绑定到原来的快照
            for label, root, expected in (("tested tree", copy_root, original_digest),
                                          ("source workspace", self.workspace.root, workspace_digest)):
                try:
                    observed_digest = capture_public_tree(root, True).digest
                    if label == "tested tree":
                        snapshot_hash = observed_digest
                    if observed_digest != expected:
                        verification_errors.append(f"{label} changed")
                except IgnoreRulesUndecidable:
                    # 与 run_check 的核对同口径（工单 #604）
                    raise
                except Exception as exc:  # noqa: BLE001 - 与 run_check 的核对同口径
                    verification_errors.append(f"{label} could not be verified: {exc}")
            tree_changed = bool(verification_errors)
            if tree_changed:
                output = (output + "\n" if output else "") + "; ".join(verification_errors)
                output += "; pass is not bound to the original snapshot"
            summary = redact_text(
                f"host-executed baseline command={command} exit={exit_code}\n{output}".strip()
            )
            qa_tests_hash = None
            if action.department in self._check_materials:
                qa_tests_hash = qa_tests_digest(self.capture_qa_tests())
            receipt = self.workspace.record_check(
                action.department,
                name,
                exit_code,
                summary,
                snapshot_hash=snapshot_hash,
                tree_changed=tree_changed,
                qa_tests_hash=qa_tests_hash,
                baseline=True,
                command=command,
            )
            return {
                "name": receipt.name,
                "exit_code": receipt.exit_code,
                "summary": receipt.summary,
                "snapshot_hash": receipt.snapshot_hash,
                "executor": "host",
                "tree_changed": receipt.tree_changed,
                "activation_id": receipt.activation_id,
                "product_spec_hash": receipt.product_spec_hash,
                "delivery_spec_hash": receipt.delivery_spec_hash,
                "effective_contract_hash": receipt.effective_contract_hash,
                "qa_tests_hash": receipt.qa_tests_hash,
                "baseline": receipt.baseline,
            }, finished.status

    def _delivery_file(self, relative: str) -> bytes | None:
        # 声明的交付文件在封存交付树里的内容：Workspaces 把封存树交给这里（bind_delivery_checks），
        # 直接构造环境的测试没有绑定时按没有这份文件处理
        tree = getattr(self, "_delivery_tree", None)
        if tree is None:
            return None
        return next((item.data for item in tree.files if item.path == relative), None)


    # ---- 试用会话（工单 #1182）----
    def _trial_source_tree(self) -> CapturedTree:
        # 质检的试用副本按这次检查的交付快照建立（激活开始时由 Workspaces 交来，工单 #1182 与 docs/design/browser-and-computer-use.md「试用工具」）；
        # 工程没有这一项，在 trial_start 时封存当前的运行工作区。直接构造环境的测试没有 bind 时用当前工作区
        if self._trial_source is not None:
            return self._trial_source
        return capture_public_tree(self.workspace.root, True)

    def _trial_source_name(self) -> str:
        return "delivery_snapshot" if self._trial_source is not None else "workspace_seal"

    async def _trial_start(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 工程的试用：结束本部门原来的会话，按这次调用给出的启动方式建立会话（trial_start 不看当前交付说明）
        launch, reason = resolve_trial_launch("trial_start", action.input, [])
        if reason is not None:
            raise TrialStartFailed(reason, output={"session": None})
        return await self._start_trial(action, launch, stop)

    async def _trial_open(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 质检的试用：启动方式按当前交付说明里的名称解析（引擎在工具许可时已经核对过一次，
        # 这里是执行之前的同一套核对）
        launch, reason = resolve_trial_launch("trial_open", action.input, self._launch_methods)
        if reason is not None:
            raise TrialStartFailed(reason, output={"session": None})
        return await self._start_trial(action, launch, stop)

    async def _start_trial(self, action: Action, launch: dict[str, Any],
                           stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        result = await self._trials.start(
            run_id=self._run_id, department=action.department, launch=launch,
            source_tree=self._trial_source_tree(), run_root=self._run_root,
            source=self._trial_source_name(), output_limit=self._output_limit(), stop=stop,
        )
        session = result.get("session")
        if session is not None and session.get("kind") == "web":
            # 网页种类的会话：启动 Playwright MCP 并打开就绪地址，回执带页面的可访问性结构与截图
            # （docs/design/browser-and-computer-use.md「试用工具」）。浏览器没有起来时会话不保留：结束交付软件的进程树再按失败交回
            try:
                page = await self._open_browser(action, session)
            except BrowserSessionFailed as failure:
                self._trials.stop(self._run_id, action.department,
                                  reason="the browser session could not be started")
                failure.output.setdefault("session", session)
                raise
            session["browser"] = page["session"]
            result["accessibility"] = page["accessibility"]
            result["images"] = page["images"]
        return result, "completed"

    async def _open_browser(self, action: Action, session: dict[str, Any]) -> dict[str, Any]:
        # 浏览器会话的目录：试用副本旁边的 mcp-output/<会话身份>，会话结束时删掉（docs/design/browser-and-computer-use.md「运行方式」）
        copy_root = Path(str(session["copy"]))
        return await self.browsers.start(
            run_id=self._run_id, department=action.department, copy_root=copy_root,
            tree_digest=str(session["tree_digest"]), ready_url=str(session["ready_url"]),
            output_dir=copy_root.parent / BROWSER_OUTPUT_DIR / str(session["session_id"]),
            # 浏览器动作的调用时限按本 run 建 run 时冻结的取值（工单 #1582）：参数事件只作用于之后创建的 run
            call_timeout_sec=float(self._limit("browser.call_timeout_sec", _BROWSER_CALL_TIMEOUT)),
        )

    async def _trial_output(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 交付软件到目前为止的输出末尾部分；字节数取模型给出的，缺省用这个 run 的工具输出上限
        limit = action.input.get("bytes")
        if limit is None:
            limit = self._output_limit()
        if type(limit) is not int or limit < 1:
            raise ValueError("bytes must be a positive integer")
        return self._trials.read_output(self._run_id, action.department, min(limit, self._output_limit())), "completed"

    async def _trial_stop(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 结束本部门的会话：先关 MCP 与浏览器，再结束交付软件的进程树、删掉试用副本、
        # 交回结束方式与输出末尾
        browser = await self.browsers.stop(self._run_id, action.department, reason="stopped")
        result = self._trials.stop(self._run_id, action.department, limit=self._output_limit())
        result["browser"] = browser
        return result, "completed"

    # ---- 浏览器动作（工单 #1184）----
    async def _browser(self, action: Action, stop: asyncio.Event) -> tuple[dict[str, Any], str]:
        # 一次浏览器动作（设计说明第 4 章）：会话来自这个部门网页种类的试用会话；导航目标按服务地址规则
        # 检查、本地文件路径按试用副本检查，被拒绝时 browser 模块抛 BrowserRefused，由 perform 变成
        # refused 的回执；MCP 进程退出或调用超时让会话记为中断，回执照常为失败
        output = await self.browsers.call(
            run_id=self._run_id, department=action.department, tool=action.tool,
            args=dict(action.input), structure_limit=self._output_limit(), stop=stop,
        )
        return output, "completed"

    def browser_session(self, department: str) -> dict[str, Any] | None:
        # 这个部门当前的浏览器会话记录（恢复时据此把结果未知的动作与会话对上）
        return self.browsers.record(self._run_id, department)

    def trial_session(self, department: str) -> dict[str, Any] | None:
        # 这个部门进行中的试用会话记录（浏览器与 computer use docs/design/browser-and-computer-use.md「试用用例」，工单 #1180）：
        # trial_case_begin 记下会话身份与试用副本的树摘要，放行时按后者核对用例属于当前交付
        session = self._trials.session_of(self._run_id, department)
        return None if session is None else session.record()


async def _run_process(argv: list[str], cwd: Path, env: dict[str, str], timeout_sec: float,
                       stop: asyncio.Event) -> _Finished:
    # 命令在整棵进程树里启动（Windows 作业对象、POSIX 新会话的进程组，见 process_tree.py）：
    # 超时、取消与命令自己结束以后都一次结束整棵树，包括「直接子进程已经退出、它起的子进程还在」
    # 这一种。回执的返回不依赖输出管道关闭（工单 #1215）：命令留下的后台进程手里那根写端可能一直
    # 开着，读完输出不能等它关；直接子进程退出以后输出只再收这么久，到点就带已有输出返回。
    # 标准输入接空设备：bash 调用与检查都不读输入，若继承服务进程的标准输入（一根打开但无人写入的
    # 管道），解释器启动时对该句柄取状态会一直等待
    tree = ProcessTree()
    process = await asyncio.create_subprocess_exec(
        *argv, cwd=str(cwd), env=env, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, **spawn_options(),
    )
    try:
        tree.attach(process.pid)
    except BaseException:
        # 放不进容器也放不出去的时候不让挂起的子进程留在机器上
        tree.stop()
        tree.close()
        raise
    out: bytearray = bytearray()
    err: bytearray = bytearray()
    readers = [asyncio.ensure_future(_collect_output(process.stdout, out)),
               asyncio.ensure_future(_collect_output(process.stderr, err))]
    left_behind = False
    stopped = False
    try:
        status = await _wait_for_end(process, stop, timeout_sec)
        left_behind = status == "completed" and tree.has_live_processes()
        tree.stop()
        stopped = await _wait_tree_stopped(tree, STOP_LIMIT_SEC)
        await _finish_readers(readers, _OUTPUT_DRAIN_SEC, process)
    finally:
        tree.close()
    return _Finished(status, process.returncode, _text(bytes(out)), _text(bytes(err)),
                     stopped=stopped, left_behind=left_behind)


# 直接子进程退出以后等输出收尾的上限（秒）
_OUTPUT_DRAIN_SEC = 3.0
# 等直接子进程退出的轮询间隔（秒）；取消与时限仍按事件到达的时刻生效
_EXIT_POLL_SEC = 0.05


async def _wait_tree_stopped(tree: ProcessTree, limit: float) -> bool:
    # 等整棵树真正停下，最多等 limit 秒；到点还没停就交回 False，回执里如实写。
    # 这一条不占住事件循环（同时还有别的会话在跑）
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while True:
        if tree.stopped():
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_EXIT_POLL_SEC)


async def _collect_output(stream: asyncio.StreamReader | None, sink: bytearray) -> None:
    # 读自己这一端的输出，读到管道关闭为止
    if stream is None:
        return
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            return
        sink.extend(chunk)


async def _wait_for_end(process: asyncio.subprocess.Process, stop: asyncio.Event,
                        timeout_sec: float) -> str:
    # 直接子进程退出、时限到点、停止信号到达三者先到的是哪一个。
    # 不 await process.wait()：它要等输出管道一起关闭才返回，命令留下的后台进程还开着管道时等不到
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec
    stopper = asyncio.ensure_future(stop.wait())
    try:
        while True:
            if process.returncode is not None:
                return "completed"
            remaining = deadline - loop.time()
            if remaining <= 0:
                return "timeout"
            await asyncio.wait({stopper}, timeout=min(_EXIT_POLL_SEC, remaining))
            if stopper.done() and process.returncode is None:
                return "cancelled"
    finally:
        stopper.cancel()


async def _finish_readers(readers: list[asyncio.Future[Any]], limit: float,
                          process: asyncio.subprocess.Process) -> None:
    # 整棵树停下以后输出应该很快就读完；等不到就关掉自己这一端，带着已经收到的输出返回
    pending = [reader for reader in readers if not reader.done()]
    if not pending:
        return
    _done, still = await asyncio.wait(pending, timeout=limit)
    for reader in still:
        reader.cancel()
    if still:
        await asyncio.gather(*still, return_exceptions=True)
        _close_read_side(process)


def _close_read_side(process: asyncio.subprocess.Process) -> None:
    # 关掉自己这一端的读管道：有进程逃出了容器、一直开着写端时，调用不能跟着它一起挂着
    transport = getattr(process, "_transport", None)
    getter = getattr(transport, "get_pipe_transport", None)
    if getter is None:
        return
    for fd in (1, 2):
        pipe = getter(fd)
        if pipe is not None:
            try:
                pipe.close()
            except Exception:
                pass


def _tree_stopped_note(headline: str, timeout_sec: float | None, stopped: bool) -> str:
    # 超时与取消的说明：整棵树确实停了才写「已停止」；确实杀不掉时写明，不把「已停止」当结论写出去
    lead = headline if timeout_sec is None else f"{headline} after {timeout_sec}s"
    if stopped:
        return f"{lead}; the process tree was stopped"
    return f"{lead}; some processes from the command could not be stopped"


def _text(raw: bytes) -> str:
    # 与文本方式读取子进程输出相同：UTF-8 解码（无法解码的字节换成替换字符），换行统一为 \n
    return io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="replace", newline=None).read()


def qa_tests_digest(tree: CapturedTree | None) -> str | None:
    if tree is not None and (tree.files or tree.directories):
        return tree.digest
    return None

def _require_reason(args: dict[str, Any]) -> None:
    reason = args.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("a non-empty reason is required for deleting or moving files")


def _summarize_output(stdout: str, stderr: str, limit: int = _OUTPUT_LIMIT) -> str:
    text = "\n".join(part for part in (stdout.strip(), stderr.strip()) if part)
    if len(text) > limit:
        text = text[:limit] + "\n...truncated..."
    return text


def _page_size(value: Any) -> int:
    if value is None:
        return SEARCH_DEFAULT_PAGE
    if type(value) is not int or value < 1:
        raise ValueError("max_results must be an integer >= 1")
    return value


def _clip_snippet(line: str) -> str:
    if len(line) > SEARCH_SNIPPET_LIMIT:
        return line[:SEARCH_SNIPPET_LIMIT] + "\n...truncated..."
    return line


def _encode_cursor(payload: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json_dumps(payload).encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str, *, kind: str) -> dict[str, Any]:
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise ValueError(f"invalid cursor: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("kind") != kind or type(payload.get("offset")) is not int:
        raise ValueError("invalid cursor")
    return payload


def _result_size(result: dict[str, Any]) -> int:
    return len(json_dumps(result))


def _fit_match_page(page: list[dict[str, Any]], truncated: bool,
                    limit: int = _OUTPUT_LIMIT) -> tuple[list[dict[str, Any]], bool]:
    # 按输出上限 limit 收缩本页，挤出去的命中留给下一页游标，不丢弃也不合并。
    # 每收缩一条都重新量剩下的这一页：一页放几条由这一页自己的大小决定
    while len(page) > 1 and _result_size({"matches": page, "truncated": True}) > limit:
        page = page[:-1]
        truncated = True
    if len(page) == 1 and _result_size({"matches": page, "truncated": True}) > limit:
        only = dict(page[0])
        snippet = only["snippet"]
        while len(snippet) > 1 and _result_size({"matches": [{**only, "snippet": snippet}], "truncated": True}) > limit:
            snippet = snippet[:len(snippet) // 2]
        only["snippet"] = snippet + "\n...truncated..."
        page = [only]
        truncated = True
    return page, truncated


def _fit_line_entries(wanted: list[tuple[int, str]],
                      limit: int = _OUTPUT_LIMIT) -> tuple[list[dict[str, Any]], int]:
    # 逐行累加直到输出上限；单行超限则截断该行文本，保证每页至少返回一行或空
    entries: list[dict[str, Any]] = []
    for number, text in wanted:
        candidate = entries + [{"line": number, "text": text}]
        if _result_size({"lines": candidate, "truncated": True}) > limit:
            break
        entries = candidate
    if not entries and wanted:
        number, text = wanted[0]
        clipped = text
        while len(clipped) > 1 and _result_size({"lines": [{"line": number, "text": clipped}], "truncated": True}) > limit:
            clipped = clipped[:len(clipped) // 2]
        entries = [{"line": number, "text": clipped + "\n...truncated..."}]
        return entries, 1
    return entries, len(entries)
