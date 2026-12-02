---
name: yudao-reviewer-flow
description: 审查 yudao 仓库工单的完整流程：独立核对、测试验证、PR 创建、worktree 清理、主仓库日记追加与标签更新
---

# Yudao 审查者流程与收尾（自主推进模式）

工作目录固定为 `C:\project\yudao-worktrees\issue-<N>`。

## 1. 独立核对与验证

1. **规范检查**：worktree 与分支名为 `issue-<N>`；工单标签为 `needs-review`；最新评论以 `DELIVERY: 第 <k> 轮` 开头；`git status --short` 干净；确认本地提交（`git log origin/main..HEAD`）。
2. **内容核对**：读工单正文、最新任务评论与设计文档；用 `git diff origin/main...HEAD` 核对改动文件是否全部属于本工单；逐条核对验收标准；检查 mock、兼容层、绕过逻辑；扫描证据文件确认无真实凭据（仅 `credential_ref`）。
3. **行为复现技巧**：需要证实修复有效时，可提取 `main` 旧函数重放新测试场景确认复现旧行为，再对新实现跑同一场景；事件序列基准重写属有意改变时，在评论中列为架构师核对事项。
4. **测试（单进程，不加 `-n`）**：
   - `uv run python -m pytest harness/tests/test_layers.py harness/tests/test_openapi_snapshot.py` + 改动相关测试文件（`layers.toml` 未合入时按回退规则）。
   - `node --test harness/tests/test_web_ui.js`。
   - 全量端到端测试若报 `window.yudao?.xxx is not a function`，先检查 `client/out/` 构建产物是否落后于 `main`，先 `cd client && npm run build` 再重跑。

## 2. 审查结论与收尾

- **FAIL**：保留 worktree；发评论首行 `REVIEW: FAIL`，逐条写文件、行号、原因；标签 `needs-review` → `review-failed`。
- **PASS** 按顺序执行：
  1. 确认 worktree 工作区干净。
  2. 推送分支：`git push -u origin issue-<N>`。
  3. 创建 PR：`gh pr create --repo bender2333/yudao --head issue-<N> --base main --title "..." --body-file <文件>`（正文第 1 行工单标题，第 2 行 `Closes #<N>`）。
  4. 删除 worktree：`cd C:/project/yudao && git worktree remove C:/project/yudao-worktrees/issue-<N>`。
  5. 发工单评论：首行 `REVIEW: PASS`，附 PR 链接、每层计数行与失败项名称（不贴整段测试输出）。
  6. 更新标签：`gh issue edit <N> --repo bender2333/yudao --remove-label needs-review --add-label review-passed`。

## 3. 主仓库审查日记

审查日记追加到主仓库 `C:/project/yudao/agents_jour.md`，提交并推送 `main`（提交信息：`docs: 审查者记录 #<N> 的审查过程与结论`）：

- `main` 落后时先 `git fetch && git merge origin/main`；并发追加冲突保留两侧全部行，按非空行集合核对「缺 0 多 1（本会话记录）」。
- 注意 `core.autocrlf=true`，保持原有换行符不被整文件改写。

## 4. 本机环境注意

- `gh` 须在 git 仓库目录内执行；bash 偶发吞 stdout 时重定向到 `.tmp/` 文件再读。
- 删除 worktree 时若 `.venv\Scripts\python.exe` 报 `Permission denied`：只可结束本审查会话自己启动的进程，勿杀其他会话的进程；`git worktree list` 已无该项且已 `git worktree prune` 即视为 git 侧清理完成，残留空目录/venv 记录在评论与日记即可。
