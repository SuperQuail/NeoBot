---
type: feat
scope: dashboard
packages:
  python@neobot-app: minor
---

Magpie 独立页面改为经控制台同源 `/magpie/` 反向代理访问：已登录且允许远端管理的会话可以在远端直接打开 Magpie，无需暴露 9982 端口或手动建立双端口隧道。代理在服务端注入 Magpie 每次启动生成的 web key Cookie，不向浏览器暴露密钥，并保留登录鉴权、管理权限与跨站写请求校验。
