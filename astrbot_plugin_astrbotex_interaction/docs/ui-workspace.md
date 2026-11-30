# AEB 工作台前端

2026-11-28 起，`pages/upper-control/` 使用侧栏工作台布局，页面路径和 `upper/*` 管理 API 保持兼容。

## 页面

- 概览：来自现有 API 的动作条目、规范文档、已载入计划、上位编排配置、通道/EX 状态及最近计划。
- 动作目录：从 EX 获取、搜索、编辑动作名称和大脑提示词、保存与草稿保护。
- 提示词规范：完整有效文本、分别保存/恢复默认、预览、字符数和专注编辑窗口。
- 连接设置：会话模型继承说明、模型超时、上位编排与 control 配置。
- 计划记录：可键盘打开的计划详情、已发前缀、本地未发后缀与投递状态。

首屏为概览。侧栏支持方向键、Home、End；窄屏改为横向导航。深浅外观由 AstrBot 页面桥接统一驱动，所有图标和样式随插件本地交付。

## 数据与边界

所有请求继续通过 `AstrBotPluginPage`。概览不添加后端接口，不假定模型在线，不将目录条目启用视为实际执行就绪。计划数量表示已载入的数据，存在后续分页时明确提示。

注册目录初始为空。需要在可信 Control 连接可用时点击「从 EX 获取」：按 EX 动作 ID 新增或移除条目，保留仍存在的 ID 的本地名称和提示词。打开页面和普通刷新只读取本地目录。同步失败保留原列表。EX 注册 ID 只读；EX 动作页维护小脑提示词，A.E.B 动作页维护大脑提示词。

读取失败显示不可用，不能以零值或绿色状态替代。专注编辑只同步草稿；关闭或按 Escape 不自动保存，仍由原有保存按钮提交。恢复默认和一份规范保存时保留另一份草稿的行为保持不变。

任务取消、执行判断、求助回复和固定观测管理尚属后端统一设计范围，本次前端不添加调用未实现 API 的按钮。旧投递记录继续按旧协议解释。

## 视觉参考

参考用户本地 `D:/Code/NapCatQQ`（检查时提交 `72912f2`）的：

- `packages/napcat-webui-frontend/src/layouts/default.tsx`
- `src/components/sidebar/index.tsx`
- `src/pages/dashboard/index.tsx`
- `tailwind.config.js` 与 `src/styles/globals.css`

参考侧栏组织、粉色强调色、圆角卡片与柔和背景。AEB 的 HTML/CSS/JS 和 SVG 图标独立编写，不复制 NapCat 组件或图片，也不引入其 React/HeroUI 运行时依赖。

## 验证

运行 `node --test tests/ui/upper_control.spec.mjs`。可通过 `PLAYWRIGHT_MODULE` 指定宿主已有的 Playwright，`UPPER_UI_EVIDENCE_DIR` 指定仓库外截图目录。

回归覆盖显式同步、保留编辑、失败保护、版本冲突、默认规范、窄屏和深浅主题。`fake_bridge` 截图用于界面及请求契约验证。
