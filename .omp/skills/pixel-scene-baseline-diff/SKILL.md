---
name: pixel-scene-baseline-diff
description: 在 yudao 原型（docs/prototypes/v8、v9）里验证像素画面改动与基线版本表现一致的两层做法：冻结画面做逐像素确定性比较，随机截图以同版本自身差异为噪声上限
---

# 像素画面与基线版本的一致性验证

适用：`docs/prototypes/*/js/pixel/` 下的画面文件被改写后，需要证明「跟基线版本逐页对比看不出差异」。

## 环境

- Playwright 复用 `.tmp/v8/pw/node_modules/playwright`，可执行文件 `C:/Users/BA_H3C_Pad/AppData/Local/ms-playwright/chromium-1223/chrome-win64/chrome.exe`；脚本与截图放 `.tmp/`。
- 档位 `sessionStorage['y8.level']` 写 JSON 字符串，主题 `localStorage['y8.theme']` 写 JSON 字符串。
- 截取元素而非整页：楼 `.y8-building-wrap canvas`，机房与机器页 `.y8-machine-room canvas`。整页会带上随时间变化的文字，噪声过大。

## 第一层：确定性逐像素比较（要求差异为 0）

两版页面里用同一份模型数据建画面，然后统一冻结：

```js
sc.frozen = true; sc.reduced = false;
sc.animT = 2400; sc.realT = 2400;
sc.particles.length = 0; sc.flyers.length = 0; sc.timers.length = 0; sc.tweens.length = 0;
sc.actors.forEach((a, i) => { a.script = null; a.step = null; a.x = …; a.anim = 'idle'; a.facing = -1; a.clock = 0; a.hold = null; a.sign = null; a.bubble = null; a.icon = null; });
sc.drawNow();
```

截同一块 canvas，交给浏览器 canvas 逐像素比。只有把时间基准与小人位置钉住之后，才允许要求差异像素为 0。

自检（必做，否则可能是两张空白图假通过）：同一版本把 `animT`／`realT` 换成另一个值再截一次，两版应有可见差异（本仓库实测 64 个像素，来自状态灯格）；同时统计画面里非近黑的像素数，确认非空白。

## 第二层：随机截图比较（以自身差异为上限）

同一版本同一参数间隔约 2 秒截两次得到自身差异 `noisy`，交叉比较 v 前缀与 v 后版本同一参数的截图 `cross`，判定 `cross <= noisy * 2 + 少量余量`。走廊横带之外的差异同样与同版本横带之外的自身差异比，不要断言「差异只在走廊横带」——状态灯、管线光点在横带之外也闪。

## 行为断言（比截图更硬）

直接在页面里取 `createBuildingScene(...)` 返回对象的 `.scene`，采样 `scene.actors`：id 形状、`anims` 出现过的种类、`a.speed` 的取值集合、到位后的 `x` 与 `facing`、层数变化后的清理、连续两帧都在 `walk` 时量到的位移速率中位数（与基线版本同测对照）。
