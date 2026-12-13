---
name: v8-prototype-verify
description: 验证 docs/prototypes/v8 原型页面（九档矩阵、命令、场景）的 Playwright 检查流程
---

# v8 原型验证流程

工作目录 `docs/prototypes/v8`；中间结果与检查脚本放 `.tmp/v8/`（已被 git 忽略），截图在 `.tmp/v8-shots/`。

## 打开页面

- Playwright 在 `.tmp/v8/pw/node_modules/playwright`，浏览器可执行文件路径抄 `.tmp/v8/smoke.js` 的 `EXE`。
- 档位：`page.addInitScript((lv) => sessionStorage.setItem('y8.level', JSON.stringify(lv)), level)`。
- 页面地址 `file:///C:/project/yudao/docs/prototypes/v8/index.html` + hash。
- 一次只开一个浏览器；打开后 `waitForTimeout(900)` 再断言。

## 检查一个页面

收集 `page.on('console')` 中 type==='error' 与 `page.on('pageerror')`；断言 `document.documentElement.scrollWidth <= clientWidth`；需要时调 `Y8.backend.validate()`（在页面上下文里 try/catch，返回消息字符串）。

## 检查查询与命令

`page.evaluate` 里调 `Y8.api.query(name, params).data` 与 `Y8.api.command(name, params)`；命令写入后事件流延迟 `Y8.backend.latency`（默认 500 毫秒），等待 700–900 毫秒再读取状态或 DOM。版本冲突用同一 `base_version` 连续提交两次，第二次应 `accepted: false, reason: 'stale_base'`。

## 检查场景

`Y8.backend.scenarios()` 列出全部场景；`Y8.scenario.select(id)` 后对 `Y8.scenario.current().steps` 逐条 `Y8.scenario.step()` 并每次等待 300–400 毫秒。

## 界面约定（避免自造错误）

- `Y8.ui.block({query, command})` 在任一名字未登记时返回空串：不要用别人负责、尚未登记的命令门控区块；用 `Y8.cap.query/command` 判断后决定按钮是否出现。
- `ui.tabs` 只过滤 `show === false` 的页签；自己构造 `tabPanels` 时必须同样跳过隐藏项，否则会对未部署的查询发起调用。
- 状态标记 `Y8.ui.status(kind, text)` 的 kind 只接受 `Y8.STATUS_KINDS` 与 base.css 中列出的种类，未知 kind 会抛错。
- 截图必须自己看；`file://` 下对本地图片的 fetch 会被 CORS 拦，判断链接是否正确看 `link.href` 与磁盘文件即可。
