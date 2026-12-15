---
type: perf
scope: magpie
packages:
  python@neobot-app: patch
  python@neobot-chat: patch
---

修复 httpx 默认客户端每次重建 SSLContext 造成的约 1.5 秒阻塞：Magpie 目录、模型探针、Magpie 启动探测、安装下载、chat provider 以及音频 TTS/ASR、绘图、网页搜索、余额查询、沙箱下载等 HTTP 客户端缓存/复用 SSLContext（纯 HTTP 目标跳过 SSLContext）；顺手修复 Magpie 目录轮询阻塞面板事件循环导致 `/magpie/` 代理与页面接口变慢的问题。同源代理到 Magpie 的上游连接改为每次请求独立连接（禁用 keep-alive 复用），避免上游回收空闲连接时偶发 `ServerDisconnectedError` /「Magpie 页面暂不可用」，并记录代理失败原因。代理透传上游 gzip/br 压缩响应（i18n.js 从约 3.1MB 降到约 957KB），并为带版本号的 Magpie 静态资源启用浏览器长期缓存，显著降低远端带宽占用。
