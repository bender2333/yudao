---
name: yudao-v8-prototype-contract
description: 在 Yudao 原型 v8（docs/prototypes/v8）里写查询、命令处理函数或界面视图时，按这些约定与常见崩溃点核对
---

## 适用

Yudao 原型 v8 的 `js/contract/handlers/*.js` 与 `js/ui/views/*.js`。核心代码（`y8.js`、`backend.js`、`registry.js`、`kit.js`、`app.js`、`shell.js`）只读，遇到限制要绕开而不是修改。

## 查询与命令的数据形状

- 查询处理函数拿到的 `db` 没有 `raw`（后端只给命令挂 `{ raw: state }`）。查询路径里的辅助函数一律读 `db.data`、`catalogOf(db)`、`db.workItem/db.run/db.settings/db.workItemsOf`；写 `db.raw.x` 会让页面查询直接抛 `Cannot read properties of null`。
- 命令可以读 `db.raw`（按 id 查找、比较旧值、算补丁）。同时被查询与命令调用的辅助函数要用 `db.data`。
- 查询结果字段用 snake_case；档位未到的字段不返回（`if (db.atLeast('3.4A')) …`）。

## 事件补丁

- 补丁 `path` 以点号分段；数组里按 id 找对象写作 `work_items[id=w-1].status`，其中**值里不能有分隔点**。定义标识含点（`opencode-go-responses/mimo-v2.5`）时不要拼 `[id=…]` 路径，改成整表替换：`{ path: 'catalog.definitions', value: nextDefs }`、`{ path: 'catalog.model_tests', value: nextTests }`。
- `Y8.path.set` 在键不存在时抛「路径中找不到」：延迟写入（`setTimeout` + `Y8.backend.emit`）的事件不要对同一命令开始事件里刚 `put` 出来的键再用 `put`，否则「已有键」。
- 命令返回 `{ events, refs, message }`；拒绝用 `B.helpers.reject(reason, message)`，原因必须在 `registry.js` 的命令清单里声明。

## 视图辅助函数

- `Y8.ui.table`：单元格默认 `Y8.esc`，带 HTML 的列必须写 `render`（否则页面上出现转义后的标签文本）。
- `Y8.ui.modal`：`actions` 数组的每一项会再经 `Y8.ui.button`，所以传按钮参数对象（`{ label, act, cmd, close, data }`），不传已渲染的 HTML 字符串。
- `Y8.ui.kv`：值已经是 HTML 字符串，传 `Y8.esc(...)` 或构造好的 HTML。
- 区块用 `Y8.ui.block({ title, subtitle, query, command, body, id, className })`；`query`/`command` 不在能力清单里时区块自动隐藏，所以逐区块列名即可，页面 `needs` 只列页面自身直接调用的查询。
- 动作经 `Y8.actions.register('前缀.动作', (el) => …)`，元素上写 `data-act`；`data-cmd` 会把 `data-*` 转成 snake_case 参数直接执行命令。输入框用 `data-draft` 在重绘后恢复。

## 验证

在 `.tmp/v8` 下写 Playwright 脚本（参照 `smoke.js`），一次只开一个浏览器：

- 页面扫描：`smoke.js` 单页单档位，或写循环脚本覆盖档位 × 宽度 × 主题，检查控制台错误与 `document.documentElement.scrollWidth`。
- 命令与界面：`page.evaluate(() => Y8.api.command(...))`、`Y8.api.query(...)`、`Y8.scenario.select(id)/step()`、`Y8.backend.setup(patches, label)`（静默准备）与 `Y8.backend.reset()`（恢复默认数据）。
- 场景单步是同步的：`while (Y8.scenario.step()) {}` 后读状态。
