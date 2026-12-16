---
type: feat
scope: memory
packages:
  python@neobot-app: minor
  python@neobot-storage: patch
  python@neobot-contracts: patch
---

用户档案与好感度每 2 小时做一次注入基线 diff：好感度变化时把最新数值与等级注入提示词；档案/长期档案变化时注入提醒，并告知可按需使用 `user_profile__read_user_info` / `archive_crud__read_archive` 查看。好感度 Skill 新增 `search_favorability` 工具，支持按昵称、QQ号或官方 openid 搜索并查看好感度。
