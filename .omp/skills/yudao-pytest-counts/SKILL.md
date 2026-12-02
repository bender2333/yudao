---
name: yudao-pytest-counts
description: 在 yudao 仓库（含 Windows 多 worktree 并行）运行 pytest / 前端测试并取得可引用的准确通过/失败计数与表述口径
---

# Yudao 测试计数取得与表述

## 1. 取得可引用计数

- **直接读末尾汇总行**（`pyproject.toml` 默认 `addopts=-q` 会吞掉汇总，需覆盖）：
  ```bash
  uv run python -m pytest harness/tests/<文件> -o addopts="" 2>&1 | tail -2
  ```
  统计收集数用 `--collect-only -o addopts="" | tail -2`（`-q` 会输出空行）。
- **批量或 Windows 管道丢汇总行时用 JUnit XML**（写入已 gitignore 的 `.tmp/`，单次跑完即可，不必重复跑）：
  ```bash
  cd <worktree 绝对路径>
  uv run python -m pytest harness/tests/<文件A> harness/tests/<文件B> -q -p no:warnings \
    --junitxml=.tmp/counts-a.xml 1>.tmp/counts-a.txt 2>.tmp/counts-a.txt
  echo "EXIT=$?"
  ```
  用 `xml.etree.ElementTree` 读 `testsuite` 的 `tests` / `failures` / `errors` / `skipped` 与按 `classname` 拆分的计数。
- **前端测试**：重定向到文件时用 `--test-reporter=tap`（`dot` 只在 TTY 输出汇总）：
  ```bash
  node --test --test-reporter=tap harness/tests/test_web_ui.js 1>.tmp/webui.txt 2>.tmp/webui.txt
  grep -E "^# (tests|pass|fail)" .tmp/webui.txt
  ```

## 2. 表述与并行注意

- 交付评论与 `agents_jour.md` 只写计数（如 `87 passed`），**不写耗时**（多会话并行导致耗时抖动大，且禁止把工具的 `Wall clock seconds` 当作 pytest 的 `in Xs`）。
- 同仓库并行跑两组 pytest 会争用 `.pytest_cache` 与临时目录，请顺序执行或写入不同 XML。
- 清理时只删本轮自己创建的 `.tmp/*` 文件。
