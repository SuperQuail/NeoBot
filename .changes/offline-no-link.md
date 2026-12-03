---
type: feat
scope: streaming-parser
packages:
  python@neobot-app: patch
---

下播通知不再附直播间链接：只发渲染卡片，官方通道也不再发图文卡片（其 url 即直播间链接）；卡片没发出去时补一条不含链接的纯文本。开播通知与 `/直播状态` 预览不变。
