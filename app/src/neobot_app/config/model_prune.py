"""模型条目的字段收敛：哪些字段对 Magpie 托管条目无意义，以及怎么清理它们。

Magpie 网关接管模型调用后，模型条目里有一批字段对 Magpie 条目**必然空转**：

- ``use_system_proxy``：加载期已对 Magpie 条目强制关闭（配置加载器按
  ``is_magpie_entry`` 判定后丢弃该值），配了也不生效；
- ``balance_query_hint``：余额查询要 NeoBot 侧直连上游供应商的 Key，而 Magpie
  网关不会把上游凭据交给宿主进程，无 Key 可用；
- ``pricing.billing_metric``：全仓只有写入点、没有任何读取点（与 provider 无关）。

**原生供应商条目一律不动**：``use_system_proxy``（Clash 场景）与
``balance_query_hint``（余额查询技能）对原生条目的是真开关；字段本身的定义也
留在 schema 里，只有 Magpie 条目不再保存这些键。

本模块是 P0（面板隐藏）/ P1（保存时清理）/ P2（配置迁移删除）三处的**唯一
真相源**：判据统一走 :func:`neobot_app.magpie.entry.is_magpie_entry`，清理规则
统一走 :func:`prune_entry`，避免「A 判据认为无用、B 判据仍在用」的错位。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from neobot_app.magpie.entry import is_magpie_entry

#: schema metadata 键：对 Magpie 条目隐藏的字段（原生条目仍展示）
MAGPIE_HIDDEN_META = "magpie_hidden"
#: schema metadata 键：对 Magpie 条目的补充说明（追加到字段描述后）
MAGPIE_NOTE_META = "magpie_note"
#: ``pricing`` 对 Magpie 条目的说明：本地只做估算，真正的账在网关侧
MAGPIE_PRICING_NOTE = "仅本地估算，网关另有账"

#: 只对 Magpie 条目无意义的顶层字段（原生供应商仍需要，绝不删原生条目的值）
MAGPIE_RETIRED_FIELDS: Tuple[str, ...] = (
    "use_system_proxy",
    "balance_query_hint",
)
#: ``pricing`` 下已无任何读者的字段（与 provider 无关，所有条目都清）
RETIRED_PRICING_FIELDS: Tuple[str, ...] = ("billing_metric",)


def _pricing_prune(pricing: Any) -> Tuple[Any, Dict[str, Any]]:
    """清掉 ``pricing`` 下已无读者的键；返回 (新 pricing, 被删的 {键: 值})。"""
    if not isinstance(pricing, dict):
        return pricing, {}
    removed = {name: pricing[name] for name in RETIRED_PRICING_FIELDS if name in pricing}
    if not removed:
        return pricing, {}
    rest = {name: value for name, value in pricing.items() if name not in removed}
    # 只剩空表就没有意义了：删键让 dataclass 默认值生效，也避免写空 TOML 表
    return rest, removed


def prune_entry(entry: Any) -> Tuple[Any, Dict[str, Any]]:
    """清理单个模型条目的无意义字段。

    返回 ``(新条目, 被删的 {键路径: 原值})``；不改动传入的 dict，非 dict 原样返回。
    只删「能看懂的形态」：``pricing`` 不是 dict、条目不是 dict 一律跳过。
    """
    if not isinstance(entry, dict):
        return entry, {}

    removed: Dict[str, Any] = {}
    pruned: Dict[str, Any] = dict(entry)

    if "pricing" in pruned:
        new_pricing, pricing_removed = _pricing_prune(pruned.get("pricing"))
        if pricing_removed:
            removed.update(
                {f"pricing.{name}": value for name, value in pricing_removed.items()}
            )
            if new_pricing:
                pruned["pricing"] = new_pricing
            else:
                pruned.pop("pricing", None)

    if is_magpie_entry(pruned):
        for name in MAGPIE_RETIRED_FIELDS:
            if name in pruned:
                removed[name] = pruned.pop(name)
        # 没有计价脚本时，脚本参数表纯属噪音：两者一起不落盘（有脚本则原样保留，
        # 可能是用户自建脚本）
        if not str(pruned.get("billing_script") or "").strip() and "billing_config" in pruned:
            removed["billing_config"] = pruned.pop("billing_config")

    if not removed:
        return entry, {}
    return pruned, removed


def prune_registry(entries: Any) -> Tuple[Any, List[Dict[str, Any]]]:
    """清理模型库列表；返回 ``(新列表, [{"model_ref", "removed"}, ...])``。"""
    if not isinstance(entries, list):
        return entries, []
    report: List[Dict[str, Any]] = []
    pruned_entries: List[Any] = []
    for index, entry in enumerate(entries):
        pruned, removed = prune_entry(entry)
        if removed:
            model_ref = ""
            if isinstance(entry, dict):
                model_ref = str(entry.get("model_ref") or "").strip()
            report.append(
                {
                    "model_ref": model_ref or f"#{index}",
                    "removed": removed,
                }
            )
        pruned_entries.append(pruned)
    return pruned_entries, report


def prune_config(config: Any) -> Tuple[Any, List[Dict[str, Any]]]:
    """清理整份配置字典里的 ``models.registry[*]``；返回 ``(新配置, 报告)``。

    形态不可识别（``models`` / ``registry`` 不是 dict / list）时原样返回，
    与配置迁移一贯的「看不懂就保留」策略一致。
    """
    if not isinstance(config, dict):
        return config, []
    models = config.get("models")
    if not isinstance(models, dict):
        return config, []
    registry = models.get("registry")
    if not isinstance(registry, list):
        return config, []
    pruned_registry, report = prune_registry(registry)
    if not report:
        return config, []
    return {**config, "models": {**models, "registry": pruned_registry}}, report


# ----------------------------------------------------------------------
# 面板展示：按条目类型隐藏字段 + 补说明
# ----------------------------------------------------------------------

def apply_entry_visibility(fields: Any, *, is_magpie: bool) -> Any:
    """按「是否 Magpie 条目」调整字段描述的可见性与文案（就地修改并返回）。

    - ``magpie_hidden`` 字段：Magpie 条目隐藏（``hidden=True``），原生条目照常展示；
    - ``magpie_note`` 字段：Magpie 条目把说明追加到 ``description``（例如 ``pricing``
      的「仅本地估算，网关另有账」）。
    """
    if not isinstance(fields, list):
        return fields
    for item in fields:
        if not isinstance(item, dict):
            continue
        if isinstance(item.get("fields"), list):
            apply_entry_visibility(item["fields"], is_magpie=is_magpie)
        if not is_magpie:
            continue
        if item.get(MAGPIE_HIDDEN_META):
            item["hidden"] = True
        note = str(item.get(MAGPIE_NOTE_META) or "").strip()
        if note:
            description = str(item.get("description") or "").strip()
            item["description"] = f"{description}（{note}）" if description else note
    return fields


def prune_config_document(document: Any) -> List[Dict[str, Any]]:
    """就地从「已生成的 TOML 文档」里删掉 Magpie 条目的无意义字段；返回报告。

    配置补全（``dataclass_to_toml``）会把条目缺的键按 dataclass 默认值补回来，
    所以只删内存里的值不够：写盘前要在文档上再删一次，否则
    ``use_system_proxy = false`` / ``balance_query_hint = ""`` 会被重新写进文件。
    与 0.11.6 迁移、面板保存共用 :func:`prune_entry` 同一份规则。
    """
    report: List[Dict[str, Any]] = []
    models = document.get("models") if hasattr(document, "get") else None
    registry = models.get("registry") if hasattr(models, "get") else None
    if not isinstance(registry, (list, tuple)):
        return report
    for index, entry in enumerate(registry):
        raw = entry.unwrap() if hasattr(entry, "unwrap") else entry
        if not isinstance(raw, dict):
            continue
        _pruned, removed = prune_entry(raw)
        if not removed:
            continue
        for path in removed:
            _document_delete(entry, path)
        report.append(
            {
                "model_ref": str(raw.get("model_ref") or "").strip() or f"#{index}",
                "removed": removed,
            }
        )
    return report


def _document_delete(entry: Any, path: str) -> None:
    """按 ``键`` / ``表.键`` 的形态在 tomlkit 文档节点上删键（不存在就跳过）。"""
    head, _, tail = path.partition(".")
    if tail:
        node = entry.get(head) if hasattr(entry, "get") else None
        if hasattr(node, "get"):
            _document_delete(node, tail)
        return
    if hasattr(entry, "get") and entry.get(head) is not None:
        del entry[head]


def _fields_provider(fields: Iterable[Any]) -> str:
    """从字段描述里取条目当前的 ``provider`` 值（本体配置页渲染路径的判据）。"""
    for item in fields:
        if isinstance(item, dict) and item.get("name") == "provider":
            return str(item.get("value") or item.get("default") or "").strip()
    return ""


def apply_config_schema_visibility(schema: Any) -> Any:
    """本体配置页 ``read()`` 的 schema：按每个条目自己的 provider 值过滤字段。

    条目字段有实例值，所以这一条渲染路径可以在服务端逐条目判定；模型库面板的
    ``entry_schema`` 没有实例值（``describe_dataclass(ModelDefinition, None)``），
    只能把 ``magpie_hidden`` 标记带给前端按草稿的 provider 过滤。
    """
    if not isinstance(schema, list):
        return schema
    for item in schema:
        if not isinstance(item, dict) or item.get("name") != "models":
            continue
        for group in item.get("fields") or []:
            if not isinstance(group, dict) or group.get("kind") != "model_list":
                continue
            for entry in group.get("items") or []:
                fields = entry.get("fields") if isinstance(entry, dict) else None
                if not isinstance(fields, list):
                    continue
                apply_entry_visibility(
                    fields,
                    is_magpie=is_magpie_entry(provider=_fields_provider(fields)),
                )
    return schema


# ----------------------------------------------------------------------
# 被删值快照（迁移的可逆备份）
# ----------------------------------------------------------------------

def prune_backup_dir() -> Path:
    """被删值快照的落盘目录（``<数据目录>/config_backup``）。

    单独抽成函数：测试可以就地替换，不依赖真实数据目录。
    """
    from neobot_app.core.constants import CONFIG_BACKUP_DIR

    return CONFIG_BACKUP_DIR


def record_prune_snapshot(
    version: str,
    report: List[Dict[str, Any]],
    *,
    backup_dir: Optional[Path] = None,
) -> Optional[Path]:
    """把被删字段写成 ``model_prune_<version>.json``（回滚用）；无内容则不写。

    写文件失败不影响迁移本身：快照只是可选的审计/回滚通道，真正的兜底是
    迁移前的整份 ``config_backup/config_<时间戳>.toml``。
    """
    if not report:
        return None
    target_dir = Path(backup_dir) if backup_dir is not None else prune_backup_dir()
    path = target_dir / f"model_prune_{version}.json"
    payload = {
        "version": version,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "entries": report,
    }
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
    except Exception as exc:  # pragma: no cover - 环境异常时降级为「不留快照」
        from neobot_app.utils.logger import get_module_logger

        get_module_logger("config_migration").warning(
            f"写出模型字段清理快照失败（忽略）: {exc}", path=str(path)
        )
        return None
    return path
