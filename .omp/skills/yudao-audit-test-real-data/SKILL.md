---
name: yudao-audit-test-real-data
description: 在 Yudao 审计测试中用真实保存的事件行、投影与工件模拟篡改（不替换读取函数）时使用；含辅助 API、插入事件行的版本处理与验收检查口径
---

# 在 Yudao 审计测试中改写真实保存的数据

适用：测试要证明「审计/核对能发现保存的事实被改动」时，改写真实保存的数据而不是把读取方法换成修改过的副本（工单 #115 的口径）。

## 范围判定

- 只改写「把运行状态、事件或工件换成修改过的副本」的写法：`monkeypatch.setattr(system, "project")`、`store.list_events`、`store.get_event`、`artifacts.get_for_run`、`writes.read`、`git_versions.show` 这类替换。
- 并发时序用、且调用真实读取并原样交回结果的包装（如 `orchestrator.project`、`writes.transact`）保留；故障注入（`store.commit` 协同、`artifacts.put` 抛错、`subprocess.run`、`Path.open`）保留。判定标准：被审计的数据是否来自真实保存的事实。
- 每项篡改测试先在未改写时核对审计通过（`isolation_fields(...)["model_input_audit"]["status"] == "verified"` 或 `summarize_run(...)` 的对应字段），再改写并核对 `unverified`。

## 辅助实现（harness/tests/saved_rewrite.py）

- `rewrite_saved_event(store, event)` / `rewrite_saved_events(store, events)`：`UPDATE events SET payload_json=?, context_digest=?, artifact_hashes_json=? WHERE event_id=?`，用 `harness.models.json_dumps` 序列化；改到的行数必须为 1，否则断言失败。
- `rewrite_saved_projection(store, run_id, projection)`：`UPDATE projections SET state=? WHERE stream='run:<id>'`，用 `harness.projection.dump_projection` 序列化。
- `delete_saved_events(store, event_ids)`：`DELETE FROM events`。
- `insert_saved_event_after(store, source_event_id, after_event_id)`：复制 `SELECT *`（去掉 `position`），换新 `event_id`，`stream_version = after+1`；因为 `UNIQUE(stream, stream_version)`，先把 `stream_version > after` 的行整体取反（负数），再加 1 恢复，最后插入。
- 连接用 `sqlite3.connect(store.path, timeout=30)`；`with` 只提交不关闭，必须用 `contextlib.closing` 或自己的 contextmanager 关闭连接。
- 事件行以整行复制即可（`state_before/state_after` 等列照抄），工件改写直接写工件库中的文件（`artifacts.put` 本来就会写真实文件，可继续使用）。

## 验证

- 只跑相关文件不够：`uv run --frozen python -m pytest harness/tests -q`（项目环境用 `uv sync --frozen` 建立）+ `node --test harness/tests/test_web_ui.js`。
- 复核读取替换是否清零：`grep -rn "monkeypatch.setattr(" harness/tests --include=*.py | grep -E '"(project|list_events|get_event|get_for_run|get_text|read|show)"'`，并把结果与范围判定写进工单评论。
