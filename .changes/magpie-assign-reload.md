---
type: fix
scope: dashboard
packages:
  python@neobot-app: patch
---

模型分配页保存分配（以及一键转为 Magpie 托管）后现在会自动重载运行配置并重建 provider，不再需要手动到配置页点重载；否则选择 Magpie 来源模型后运行期仍会沿用旧 provider，Magpie 网关不会出现调用记录。
