"""余额查询技能文档生成。

每个模型可在 config 中配置 balance_query_hint（查询方式文本）。
本模块把这些提示汇总成一份按需读取的 SKILL.md，并在配置重载时刷新：

- 只为配置了提示的模型生成条目；未配置的模型不会出现在文档里。
- 文档末尾固定追加「未显示查询方式则代表无查询提示」。
- 同时写入数据目录 skills/balance-query/SKILL.md（便于人工查看与 read_resource）。
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

SKILL_DIR_NAME = "balance-query"
SKILL_OWNER = "balance"
NO_HINT_NOTE = "未显示查询方式则代表无查询提示"

_DESCRIPTION = "查询各 AI 模型供应商账户余额的查询方式（按需读取，含请求地址与鉴权说明）"
_KEYWORDS = "余额 查询余额 账户余额 balance 充值 额度 用量"

#: 生成文档的首行标题；旧版生成文件没有指纹，靠它确认正文也出自本模块。
_DOCUMENT_HEADING = "# 余额查询方式"

#: 生成文件里的指纹标记；正文 sha256 对不上就说明被用户改过，不能删。
_GENERATED_MARKER_RE = re.compile(
    r"<!-- neobot-generated: balance-query sha256=([0-9a-f]{64}) -->"
)

#: hint 里出现的 http(s) 地址；用于生成「只允许访问这些主机」的白名单。
_URL_RE = re.compile(r"https?://[^\s\"'<>，,；;）)]+", re.IGNORECASE)


def _model_entries(config: Any) -> list[tuple[str, Any]]:
    """模型库里的全部模型（余额提示属于模型本身，与调用方无关）。"""
    models = getattr(config, "models", None)
    iterator = getattr(models, "iter_definitions", None)
    if not callable(iterator):
        iterator = getattr(models, "iter_registrations", None)
    if not callable(iterator):
        return []
    return [(str(name), model) for name, model in iterator()]


def _hint_entries(config: Any) -> list[tuple[str, Any, str]]:
    """返回 (模型 key, 模型定义, 非空 balance_query_hint) 列表。"""
    entries: list[tuple[str, Any, str]] = []
    for name, model in _model_entries(config):
        hint = str(getattr(model, "balance_query_hint", "") or "").strip()
        if hint:
            entries.append((name, model, hint))
    return entries


def balance_query_hint_count(config: Any) -> int:
    """配置了非空 balance_query_hint 的模型数量。"""
    return len(_hint_entries(config))


def balance_query_allowed_hosts(config: Any) -> set[str]:
    """从所有 hint 的 http(s) 地址里提取允许访问的主机名。"""
    hosts: set[str] = set()
    for _name, _model, hint in _hint_entries(config):
        for raw_url in _URL_RE.findall(hint):
            try:
                host = urlsplit(raw_url.rstrip("。.")).hostname
            except ValueError:
                continue
            if host:
                hosts.add(host.casefold())
    return hosts


def build_balance_query_document(config: Any) -> tuple[str, int]:
    """生成 SKILL.md 正文，返回 (内容, 带查询提示的模型数量)。"""
    lines = [
        _DOCUMENT_HEADING,
        "",
        "下面的查询方式由 config.toml 中每个模型的 balance_query_hint 提供。",
        "按需使用 balance_query__http_request 工具发起请求：把「查询方式」里的地址、方法、",
        "请求头与参数原样填入工具参数即可；响应里的余额字段按说明自行解析。",
        "",
        "注意：",
        "- 只在用户明确询问余额/额度，或需要判断是否需要充值时查询，不要频繁调用。",
        "- 提示里若给了自建/局域网地址，调用工具时需额外传 allow_private=true。",
        "- 密钥请从 .env 的平台配置或提示文本中读取，不要把密钥写进回复。",
        "",
    ]

    count = 0
    for name, model, hint in _hint_entries(config):
        count += 1
        description = str(getattr(model, "description", "") or "").strip()
        provider = str(getattr(model, "provider", "") or "").strip()
        model_name = str(getattr(model, "model_name", "") or "").strip()
        lines.append(f"## {name}")
        if description:
            lines.append(f"- 描述: {description}")
        lines.append(f"- 供应商: {provider or '未填写'}")
        lines.append(f"- 模型: {model_name or '未填写'}")
        lines.append("- 查询方式:")
        for hint_line in hint.splitlines() or [hint]:
            lines.append(f"  {hint_line}" if hint_line.strip() else "")
        lines.append("")

    lines.append(NO_HINT_NOTE)
    lines.append("")
    return "\n".join(lines), count


def _frontmatter(body: str = "") -> str:
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return "\n".join(
        [
            "---",
            f"name: {SKILL_DIR_NAME}",
            f"description: {_DESCRIPTION}",
            f"keywords: {_KEYWORDS}",
            "---",
            f"<!-- neobot-generated: balance-query sha256={digest} -->",
            "",
        ]
    )


def _legacy_frontmatter() -> str:
    """旧版本写出的 frontmatter：没有指纹标记，用于识别历史生成文件。"""
    return "\n".join(
        [
            "---",
            f"name: {SKILL_DIR_NAME}",
            f"description: {_DESCRIPTION}",
            f"keywords: {_KEYWORDS}",
            "---",
            "",
        ]
    )


def _is_legacy_generated_skill_file(text: str) -> bool:
    """没有指纹标记，但整份文件仍是旧版本写出的形态。

    指纹是后加的，升级前留在磁盘上的 SKILL.md 全都没有它；这些文件同样是本模块
    生成的，应当继续允许清理。旧版写入的是「旧 frontmatter + 文档正文」，正文首行
    固定是本模块的标题，所以要求紧随其后的内容也由本模块写出，避免把用户照抄
    frontmatter 的笔记当成生成物。其余无指纹文件一律视为用户文件。
    """
    prefix = _legacy_frontmatter()
    if not text.startswith(prefix):
        return False
    rest = text[len(prefix) :]
    if not rest.strip():
        # 旧版总是写入非空正文（至少含提示尾注），空骨架同样不是用户内容。
        return True
    return rest.startswith(_DOCUMENT_HEADING)


def _is_generated_skill_file(skill_path: Path) -> bool:
    """判断 SKILL.md 是否是本模块生成、且正文没被改动过。

    没有指纹标记的文件（用户自己写的）一律视为用户文件；有标记但正文
    sha256 对不上的（用户编辑过）同样视为用户文件。两种情况都不删。
    唯一例外是升级前遗留的旧版生成文件：它没有指纹，但形态与旧版写出的完全一致，
    仍然可以被清理（见 ``_is_legacy_generated_skill_file``）。
    """
    try:
        text = skill_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    match = _GENERATED_MARKER_RE.search(text)
    if match is None:
        return _is_legacy_generated_skill_file(text)
    body = text[match.end() :]
    if body.startswith("\n"):
        body = body[1:]
    return hashlib.sha256(body.encode("utf-8")).hexdigest() == match.group(1)


def _remove_balance_query_skill(
    *, registry: Any, data_dir: Path, logger: Any = None
) -> None:
    """未启用时清理注册项与已生成的 SKILL.md，避免残留文档继续被模型读到。"""
    if registry is not None:
        unregister = getattr(registry, "unregister_owner", None)
        if callable(unregister):
            try:
                unregister(SKILL_OWNER)
            except Exception as exc:
                if logger is not None:
                    logger.warning(f"注销余额查询技能失败: {exc}")
        # discover() 以裸名注册过同一份 SKILL.md，必须一并删掉，否则旧文档条目残留。
        unregister_one = getattr(registry, "unregister", None)
        if callable(unregister_one):
            try:
                unregister_one(SKILL_DIR_NAME)
            except Exception as exc:
                if logger is not None:
                    logger.warning(f"注销余额查询裸名技能失败: {exc}")
    skill_dir = Path(data_dir) / "skills" / SKILL_DIR_NAME
    skill_path = skill_dir / "SKILL.md"
    if skill_path.exists() and not _is_generated_skill_file(skill_path):
        # 未配置 hint 只说明本模块不该再注册，不代表可以删用户自己的文件。
        if logger is not None:
            logger.info(
                f"余额查询技能未启用，但 {skill_path} 不是本模块生成或已被修改，已保留"
            )
        return
    try:
        skill_path.unlink(missing_ok=True)
        if skill_dir.is_dir() and not any(skill_dir.iterdir()):
            skill_dir.rmdir()
    except OSError as exc:
        if logger is not None:
            logger.warning(f"删除余额查询技能文档失败: {exc}")


def sync_balance_query_skill(
    *,
    registry: Any,
    data_dir: Path,
    config: Any,
    logger: Any = None,
) -> bool:
    """刷新余额查询技能（写文件 + 注册到 Markdown Skill 注册表）。

    只有「至少一个模型配置了含 URL 的 balance_query_hint」时才注册；
    否则注销并删除**本模块生成且未被改动**的 SKILL.md，用户自己写的或改过的文件
    一律保留。返回是否成功（``registry=None`` 时以文档是否写成且生成成功为准）。
    """
    document, hint_count = build_balance_query_document(config)
    hosts = balance_query_allowed_hosts(config)
    if hint_count == 0 or not hosts:
        _remove_balance_query_skill(registry=registry, data_dir=data_dir, logger=logger)
        if logger is not None:
            reason = (
                "没有模型配置 balance_query_hint"
                if hint_count == 0
                else "balance_query_hint 中没有可解析的 http(s) 地址"
            )
            logger.info(f"余额查询技能未启用：{reason}")
        return False

    skill_dir = Path(data_dir) / "skills" / SKILL_DIR_NAME
    skill_path = skill_dir / "SKILL.md"
    try:
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_path.write_text(_frontmatter(document) + document, encoding="utf-8")
    except OSError as exc:
        if logger is not None:
            logger.warning(f"写入余额查询技能文档失败: {exc}")
        return False

    if registry is None:
        # 没有注册表（纯生成场景，如只校验文档或测试）时文档已经落盘，
        # 生成本身是成功的；注册失败才是 False。
        return True

    try:
        unregister = getattr(registry, "unregister_owner", None)
        if callable(unregister):
            unregister(SKILL_OWNER)
        unregister_one = getattr(registry, "unregister", None)
        if callable(unregister_one):
            unregister_one(SKILL_DIR_NAME)
        register_many = getattr(registry, "register_many", None)
        if not callable(register_many):
            return False
        register_many(
            SKILL_OWNER,
            [
                SimpleNamespace(
                    name=SKILL_DIR_NAME,
                    description=_DESCRIPTION,
                    content=document,
                    path=skill_path,
                    keywords=_KEYWORDS,
                    metadata={"models_with_hint": hint_count},
                )
            ],
        )
    except Exception as exc:
        if logger is not None:
            logger.warning(f"注册余额查询技能失败: {exc}")
        return False

    if logger is not None:
        logger.info(
            f"余额查询技能已就绪：{hint_count} 个模型配置了查询方式，"
            f"{len(hosts)} 个允许访问的主机"
        )
    return True
