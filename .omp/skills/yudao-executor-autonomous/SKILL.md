---
name: yudao-executor-autonomous
description: 按 AGENTS.md 自主推进模式处理 Yudao 工单（执行者角色）：worktree 准备/恢复、合入 main 与冲突处理、测试与交付收尾
---

# Yudao 执行者自主推进模式

适用：仓库 `bender2333/yudao`（`C:\project\yudao`，Python 包 `harness/`），被要求按 AGENTS.md「执行者」一节自主推进处理工单 `#N`。

## 1. 准备与核对现状

- worktree 固定为 `C:\project\yudao-worktrees\issue-<N>`，分支同名 `issue-<N>`；所有文件编辑必须用指向该 worktree 的**绝对路径**（相对路径会落到主工作区或会话 cwd）。
- 先核对状态：
  ```bash
  git -C C:/project/yudao worktree list
  git -C C:/project/yudao-worktrees/issue-<N> status --short
  git -C C:/project/yudao-worktrees/issue-<N> rev-list --count HEAD..origin/main
  ```
  - **已有 worktree**：在原 worktree 上继续，不另起新 worktree；核对上一轮残留的未提交改动是有效实现还是旧基线半成品。
  - **目录成空壳**（无 `.git` 文件、仅剩 `.omo/` 等残留）：备份所需残留后移走/删除目录，再 `git -C C:/project/yudao worktree add C:/project/yudao-worktrees/issue-<N> issue-<N>`。
  - **新建 worktree**：`git -C C:/project/yudao worktree add C:/project/yudao-worktrees/issue-<N> -b issue-<N> main`，并在 worktree 内 `uv sync --frozen`。
- 读工单与上下文：`gh issue view <N> --comments`（以工单正文与**最新一条任务评论**为准，常有追加验收项）；核对 blocked-by 工单全部 `CLOSED`；读链接的 `docs/design/`、`CONTEXT.md` 与相关 ADR。
- 认领与切标签：`gh issue edit <N> --add-assignee @me --remove-label ready-for-agent --add-label in-progress`。
- 查交付轮次 `k`：`gh issue view <N> --json comments --jq '.comments[].body' | grep -c "^DELIVERY:"`（无则 `k=1`）。

## 2. 陈旧 worktree 恢复与合入 `origin/main`

- **陈旧未提交改动**：若 `git diff <旧提交> --stat` 列出大量文件说明建立在旧基线，不能直接 `git apply`：
  ```bash
  git diff > .tmp/<N>-stale-wt.patch
  git stash push -u -m "stale snapshot"
  git fetch origin && git merge --ff-only origin/main
  ```
  再在当前 `main` 上按改动清单逐处重做。
- **合入 `origin/main`**（先提交本地改动再 merge）：
  ```bash
  git fetch origin main && git merge origin/main --no-edit
  git merge-base --is-ancestor origin/main HEAD   # 退出码 0 才算落在最新 main
  ```
- **冲突处理准则**（不发明第三种内容）：
  - 追加型文档（`agents_jour.md`、`docs/CHANGELOG.md`）：保留双方追加（`@both`）。
  - 同文件两侧各增不同字段/方法：检查签名后两侧都保留；一边新增字段/函数、另一边已删除/重构替代：保留生效的一边。
  - `pyproject.toml` 的 `allowed_importers` 取 `main` 侧。
  - 冲突解决后 `git add <文件> && git commit --no-edit`；用 `git grep -n "^<<<<<<< " HEAD -- harness/ docs/` 确认无残留标记（`git status` 偶发 `UU` 假象时以此为准），并核对 `git diff --stat origin/main...HEAD` 仅覆盖本工单范围。

## 3. 实现、基准与测试

- 测试先行（先跑出预期失败再实现），复用 `harness/tests/protocol_helpers.py` 与 `helpers.py`。跨层改签名/字段名时全局 grep 源码与测试里的 `SimpleNamespace` 替身。不用 mock、不写兼容层。
- 进程中断用关闭 `LoopSystem` 后对同一数据目录重开新实例模拟；改写 `events.sqlite` 后必须 `DELETE FROM projections` 避免读到过期投影。
- **基准/快照用官方 flag 重写，不手改**：
  - 事件序列：`uv run python -m pytest harness/tests/test_event_sequence.py -q --write-event-baselines`
  - OpenAPI：`uv run python -m pytest harness/tests/test_openapi_snapshot.py -q --write-openapi-snapshot`
  重写后去掉 flag 重跑确认通过，并用 `git diff` 核对差异面仅限预期字段；无意改动事件序列时确认 `git diff --name-only origin/main...HEAD -- harness/tests/event_sequences/` 为空。
- **测试命令（单进程、不加 `-n`、不在同一 worktree 并发跑多个 pytest）**：
  - `harness/tests/layers.toml` 未合入时，`-m "unit or module"` 会 `0 selected`，按回退规则跑改动相关测试文件 + 必跑项：
    ```bash
    uv run --frozen python -m pytest harness/tests/<相关文件> harness/tests/test_layers.py harness/tests/test_openapi_snapshot.py -o addopts=""
    node --test harness/tests/test_web_ui.js
    ```
  - OpenAPI 客户端检查：`cd harness/tests/openapi && npm install && npm run check`（跑完核对 `git status --short` 未弄脏 `generated/` 或 `package-lock.json`）。
  - 真实 Provider smoke 缺 `YUDAO_OPENCODE_GO_KEY` 或 `.yudao/providers.json` 时不发外网请求，在交付评论如实注明并给本地替代证据。
  - 多 worker 负载抖动偶发失败时，单进程与并行各复跑验证，确认为抖动则不改代码、如实记录。

## 4. 交付收尾

- **日记与 CHANGELOG（CRLF 安全）**：`core.autocrlf=true` 下用 Python 按 UTF-8 读字节、替换 `\r\n`→`\n` 追加后再还原 `\r\n` 写回，立刻 `git diff --numstat` 确认仅增加本轮行数。
  - `agents_jour.md` 格式：`模型 ID / 时间（到分钟） / 角色：内容`（或开头写明角色）。
  - 涉及 `docs/` 改动时在 `docs/CHANGELOG.md` 追加一行；发现设计空白/架构冲突登记 `docs/architecture-issues.md`（不私自绕过）。
- **提交**：仅本地小步提交，不建 PR、不关闭工单（默认不推送；若任务评论明确要求更新既有 PR 分支才 `git push`）。
- **发 DELIVERY 评论**：正文写入 `<worktree绝对路径>/.tmp/delivery.md`（`--body-file` 必须用绝对路径），首行 `DELIVERY: 第 <k> 轮`，含改动清单、合并/冲突说明、测试命令与每层结尾计数行（不粘贴整段输出）、逐条验收核对、提交号。
  ```bash
  gh issue comment <N> --body-file C:/project/yudao-worktrees/issue-<N>/.tmp/delivery.md
  gh issue edit <N> --remove-label in-progress --remove-label ready-for-agent --add-label needs-review
  ```
- **已知陷阱**：`test_layers` 中 `demo`/`smoke` 导入 `harness.app` 由 `allowed_importers` 放行，合并 `main` 即解；`test_events_api.py` live 片段挂起常因遗漏 `DeltaPump.drain()`；`gh` 须在 git 仓库目录内执行。
