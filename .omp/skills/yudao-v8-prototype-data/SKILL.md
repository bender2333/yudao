---
name: yudao-v8-prototype-data
description: 编写或核对 Yudao 原型 v8（docs/prototypes/v8）示例数据文件（js/contract/data/*.js）与质检试用截图：登记形状、折叠与补丁规则、档位陷阱、报告计数与交付物
---

# Yudao 原型 v8 示例数据工作手册

适用：`docs/prototypes/v8/js/contract/data/*.js`（项目数据、场景）与 `docs/prototypes/v8/assets/` 试用截图。规范以 `docs/prototypes/v8/BUILD.md` 第 5、7、8、9、10 节及任务说明为准，形状参照 `js/contract/data/system.js`。

## 1. 登记与编写顺序

1. 先固定跨文件标识（事项、run、动作、决定、槽位条目），全 `snake_case`，时间用带 `+08:00` 的 ISO 字符串，数组对象 `id` 唯一。
2. 每个文件一个 `Y8.data.define({ seed, history, scenarios })`。
3. **seed**：写 7 天窗口起点状态；窗口内新建对象写出现时刻状态并带 `born_at`；详细内容（`attempts`、`actions`、`contexts`、`prompts`、`compactions`、`messages`、`trials`、`materials` 原文）直接写最终内容进 seed。
4. **history**：每条事件带中文 `label`；`born_at` 对象须有同一 `at` 的出现事件（`project_registered`、`work_item_created`、`run_created`、`x_repair_created`、`x_decision_issued` 等）；补丁只改状态字段。
5. **scenarios**：每个 8–20 步，每步 `event` 或 `act`，场景事件不带档位。

## 2. 补丁与档位陷阱

- 补丁路径点号分隔，数组定位 `runs[id=r-x].field`；支持 `{path, value}`、`{path, push}`、`{path, remove: {key, value}}`、`{path, put: {key, value}}`（`put` 要求键不存在，`value` 要求键已存在）；被改对象带 `version`。
- **档位折叠陷阱**：带 `level`/`until` 的事件在低档位不参与折叠，但无档位事件照常执行。任何 `remove`/`put`/`value` 必须保证在**每一档**下目标条目已由同档或更低档事件/seed 创建；状态补丁应写在无档位的创建事件上，带档位事件只作标记。整个项目从某档起出现时，其所有对象与事件统一标该档位。
- `runtime.slots.used`：push/remove 档位须与占用生命周期一致，且不要整组替换覆盖其他项目的槽位。
- 跨天 run 的 `limit_sec` 必须大于真实经过时间。

## 3. 报告计数口径（`handlers/core.js`）

- 完成与放行事项：去重 `work_item_id`，来源 `qa_submitted`（`verdict === 'release'`）与 `deliverable_adopted`。
- 自动修复 `x_repair_created`、发现故障 `x_fault_recorded`、部署与回滚 `x_deployed + x_rolled_back`、等待模型服务 `x_provider_wait_entered`；无来源事件的汇总项不显示。
- 待你决定：`decisions.list` 中 `waiting` 数量，按档位过滤，隐藏用 `until`。
- 期望数字与事件语义冲突时，二选一并在交付说明「与 BUILD.md 不一致之处及理由」写明改法。

## 4. 截图与核对

- 示例页放 `.tmp/v8/todo-app/`，Playwright 宽 480 截图存 `docs/prototypes/v8/assets/todo-trial-N.png`；数据里写裸文件名。每拍一张前重新 `goto` 避免残留状态，拍完逐张查看。
- 先 `node --check` 全部数据文件，再按 `v8-prototype-verify` 跑九档 `Y8.backend.validate()`、核心查询（`system.status`、`decisions.list`、`home.away_report`、`project.loop`、`machines.list`）与场景单步到底（`while (Y8.scenario.step()) {}`）。
- 兄弟任务文件损坏阻断 `init()` 时，复制到 `.tmp` 去掉该 `<script>` 做隔离验证，并在交付说明标注外部错误。

## 5. 交付物

- `.tmp/v8/deliveries/<任务>.md`：改动文件、内容、测试命令与关键数字、需他人修改项、与 BUILD.md 差异及理由。
- `agents_jour.md` 末尾只追加一次；不改他人文件、不改变 git 状态。
