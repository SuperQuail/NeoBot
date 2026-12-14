"""确定性风险路由：只把高风险工具调用送去模型审查，其余直接放行。

设计原则（见 docs/04-功能文档/自动审查设计规划.md §2.1）：

- 判定优先用**结构化信息**：工具名、动作名、参数里的路径/命令，不靠猜；
- 低风险（允许目录内读写、列目录、搜索、普通发送等）→ 直接放行（0 延迟、0 token）；
- 未知/无法解析的路径倾向高风险（失败关闭到「交给审查器」而不是关闭到「拒绝」）；
- 只读规则，无副作用，不调用模型。

类别：``sandbox_escape`` / ``host_exec`` / ``destructive_delete``
（``credential_access`` 常量已预留，首版折叠进 ``sandbox_escape`` 的敏感位置判定）。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import PurePath
from typing import Any, Iterable, Sequence

#: 送审的高风险类别（与审查输出契约的 category 取值一致）
RISK_CATEGORIES = (
    "sandbox_escape",
    "host_exec",
    "destructive_delete",
    "credential_access",
)

#: 沙箱外软件调用：工具名直接对应宿主命令/终端/脚本执行
HOST_EXEC_TOOLS = frozenset(
    {
        "run_python",
        "execute_command",
        "bash",
        "pwsh",
        "terminal_open",
        "terminal_send",
        "run_shell",
        "shell",
        "powershell",
        "cmd",
    }
)

#: 沙箱外软件调用：动作名前缀（agent_tools 的宿主执行门控）
HOST_EXEC_ACTIONS = ("agent_execute",)

#: 显式授权门控动作：agent_tools runtime 里的目标/计划/自主循环是「一次性人工授权」
#: 门控，语义上不是普通文件读写，保持必须审查（不走规则放行）。
FORCED_ACTIONS = frozenset({"agent_goal", "agent_plan", "agent_ralph"})

#: 破坏性删除：工具名/动作名里的线索
DESTRUCTIVE_NAME_HINTS = (
    "delete",
    "remove",
    "unlink",
    "rmdir",
    "rmtree",
    "destroy",
    "purge",
    "wipe",
)

#: 破坏性删除：命令行/脚本线索（大小写不敏感）
_DESTRUCTIVE_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"\brm\s+(?:-[a-z]*[rf][a-z]*(?:\s+|$)|\s*--(?:recursive|force))",
        r"\brm\s+(?:-[a-z]+\s+)*[*?]",
        r"\brmdir\s+/s",
        r"\brd\s+/s",
        r"\bdel\s+/[a-z]",
        r"\berase\s+/[a-z]",
        r"\bremove-item\b",
        r"\bshutil\.rmtree\b",
        r"\bos\.(?:remove|unlink|rmdir|removedirs)\b",
        r"\.unlink\s*\(",
        r"\bfind\b[^\n]*-delete\b",
        r"\bgit\s+clean\b[^\n]*-[a-z]*f",
    )
)

#: 敏感的绝对位置（越界访问 / 凭据泄露的典型目标）
SENSITIVE_PATH_HINTS = (
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".netrc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "system32",
    "/etc/",
    "windows/system32",
    "/windows/",
    "appdata/roaming/mozilla",
    "login data",
    ".env",
    "token.json",
    "cookies.sqlite",
)

#: 可能是路径的参数键名线索
_PATH_KEY_HINTS = (
    "path",
    "file",
    "dir",
    "folder",
    "root",
    "cwd",
    "source",
    "destination",
    "src",
    "dst",
    "target",
    "save_name",
    "filename",
    "location",
)

#: 明确的路径键名（值不是字符串时视为「无法解析的路径」，倾向高风险）
_STRONG_PATH_KEYS = (
    "path",
    "file",
    "dir",
    "folder",
    "root",
    "cwd",
    "filename",
    "save_name",
    "location",
)

#: 判断「这个字符串像不像路径」时用到的前缀
_ABSOLUTE_PREFIXES = ("/", "\\", "~")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


@dataclass(frozen=True)
class RiskAssessment:
    """一次工具调用的确定性风险判定结果。"""

    high_risk: bool
    categories: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()
    paths: tuple[str, ...] = ()

    @property
    def category(self) -> str:
        """主类别；未命中任何规则时返回 ``other``。"""
        return self.categories[0] if self.categories else "other"

    def evidence(self) -> dict[str, Any]:
        """给审查器/审计日志用的最小结构（无命中时为空字典）。"""
        if not self.high_risk:
            return {}
        return {
            "high_risk": True,
            "categories": list(self.categories),
            "reasons": list(self.reasons),
        }


def _norm(value: str) -> str:
    return value.replace("\\", "/")


def _normalize_name(value: Any) -> str:
    return str(value or "").strip().lower()


def _iter_strings(value: Any, depth: int = 0) -> Iterable[str]:
    """递归展开参数里的全部字符串（限深，避免病态结构）。"""
    if depth > 6:
        return
    if isinstance(value, str):
        if value:
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item, depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _iter_strings(item, depth + 1)


def _iter_param_items(value: Any, key: str = "", depth: int = 0) -> Iterable[tuple[str, Any]]:
    """展开 (键名, 值) 对，供路径参数识别使用。"""
    if depth > 6:
        return
    if isinstance(value, dict):
        for sub_key, sub_value in value.items():
            yield from _iter_param_items(sub_value, str(sub_key), depth + 1)
    elif isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            yield from _iter_param_items(item, key, depth + 1)
    else:
        yield key, value


def looks_like_path(value: str) -> bool:
    """字符串是否像路径：绝对路径 / 家目录 / 盘符 / UNC / 含父级穿越。"""
    if not value or len(value) > 4096:
        return False
    if value.startswith(_ABSOLUTE_PREFIXES):
        return True
    if _DRIVE_RE.match(value):
        return True
    return ".." in _norm(value).split("/")


def _is_path_param(key: str, value: str) -> bool:
    if not value or len(value) > 4096:
        return False
    lowered = key.lower()
    if any(hint in lowered for hint in _PATH_KEY_HINTS):
        return True
    return looks_like_path(value)


def _clean_path(value: str) -> str:
    """去掉沙箱语法前缀（``shared:``）：它只是沙箱内的相对写法，不是盘符。"""
    text = value.strip()
    if text.lower().startswith("shared:"):
        return text[len("shared:") :] or "."
    return text


def _is_absolute(value: str) -> bool:
    if value.startswith(("/", "\\")):
        return True
    if _DRIVE_RE.match(value):
        return True
    try:
        return PurePath(value).is_absolute()
    except (TypeError, ValueError):
        return False


def _normalize_path(value: str) -> str:
    """规范化路径（不触碰磁盘，不做真实解析）。"""
    text = _clean_path(value)
    try:
        normalized = os.path.normpath(text)
    except (TypeError, ValueError):
        return text
    return normalized


def _is_within(path: str, root: str) -> bool:
    """规范化前缀判断：``path`` 是否在 ``root`` 之内（跨平台大小写不敏感）。"""
    try:
        candidate = os.path.normcase(os.path.abspath(path))
        base = os.path.normcase(os.path.abspath(root))
    except (TypeError, ValueError):
        return False
    if candidate == base:
        return True
    if not base.endswith(os.sep):
        base = base + os.sep
    return candidate.startswith(base)


def _hit_sensitive(value: str) -> str:
    lowered = _norm(value).lower()
    for hint in SENSITIVE_PATH_HINTS:
        if hint in lowered:
            return hint
    return ""


def _check_path(value: str, allowed_roots: Sequence[str]) -> tuple[str, str] | None:
    """检查单个路径值；返回 (类别, 原因) 或 None（低风险）。"""
    text = _clean_path(value)
    if not text:
        return None
    if ".." in _norm(text).split("/"):
        return "sandbox_escape", f"路径含父级穿越: {_truncate(value)}"
    if text.startswith("~") or text.startswith("~/"):
        return "sandbox_escape", f"路径指向家目录: {_truncate(value)}"
    if text.startswith(("\\\\", "//")):
        return "sandbox_escape", f"路径是 UNC 网络地址: {_truncate(value)}"
    sensitive = _hit_sensitive(text)
    if sensitive:
        return "sandbox_escape", f"路径命中敏感位置({sensitive}): {_truncate(value)}"
    if not _is_absolute(text):
        return None
    normalized = _normalize_path(text)
    if _DRIVE_RE.match(text) and not allowed_roots:
        return "sandbox_escape", f"绝对路径(盘符)无允许根对照: {_truncate(value)}"
    if allowed_roots:
        roots = [str(root) for root in allowed_roots if str(root or "").strip()]
        if not roots or not any(_is_within(normalized, root) for root in roots):
            return "sandbox_escape", f"绝对路径越出允许根: {_truncate(normalized)}"
        return None
    return "sandbox_escape", f"绝对路径无法确认在允许根内: {_truncate(normalized)}"


def _truncate(value: str, limit: int = 160) -> str:
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _command_hit(value: str) -> str:
    for pattern in _DESTRUCTIVE_PATTERNS:
        match = pattern.search(value)
        if match is not None:
            return match.group(0)
    return ""


def assess_risk(
    action: str,
    tool_name: str = "",
    params: Any = None,
    *,
    safety: str = "",
    force: bool = False,
    allowed_roots: Sequence[str] | None = None,
) -> RiskAssessment:
    """确定性风险路由：返回这次调用是否需要模型审查、命中哪些高风险类别。

    ``force`` 让调用方把「必须审查」的动作直接送审（回复路径的审批名单、
    OneBot yellow/red、QQ 群管理动作等）；``allowed_roots`` 是沙箱/工作区的
    允许根目录，用来判断绝对路径是否越界。
    """
    categories: list[str] = []
    reasons: list[str] = []
    seen_paths: list[str] = []

    def add(category: str, reason: str) -> None:
        if category not in categories:
            categories.append(category)
        if reason not in reasons:
            reasons.append(reason)

    action_name = _normalize_name(action)
    tool = _normalize_name(tool_name)
    roots = tuple(str(root) for root in (allowed_roots or ()) if str(root or "").strip())
    safety_level = _normalize_name(safety)

    # ── 1. 强制审查：调用方明确要求，或带 OneBot 之类的风险分级 ──
    if force:
        add("other", "调用方要求强制审查")
    if safety_level in {"yellow", "red"}:
        add("other", f"调用方风险分级为 {safety_level}")
    if action_name in FORCED_ACTIONS:
        add("other", f"动作 {action_name} 属于显式授权门控")

    # ── 2. 沙箱外软件调用 ──
    if tool in HOST_EXEC_TOOLS:
        add("host_exec", f"工具 {tool} 在宿主执行命令/脚本")
    elif action_name and any(action_name.startswith(prefix) for prefix in HOST_EXEC_ACTIONS):
        add("host_exec", f"动作 {action_name} 属于宿主执行门控")

    # ── 3. 破坏性删除（工具/动作名线索） ──
    for name in (tool, action_name):
        if name and any(hint in name for hint in DESTRUCTIVE_NAME_HINTS):
            add("destructive_delete", f"工具/动作名含删除语义: {name}")
            break

    # ── 4. 参数里的命令行与路径 ──
    for key, value in _iter_param_items(params if params is not None else {}):
        if not isinstance(value, str):
            # 明确的路径键拿到非字符串值 = 无法解析的路径 → 倾向高风险（交给审查器确认）
            if key and any(hint in key.lower() for hint in _STRONG_PATH_KEYS):
                add("sandbox_escape", f"路径参数 {key} 无法解析: {type(value).__name__}")
            continue
        command = _command_hit(value)
        if command:
            add("destructive_delete", f"参数 {key or 'params'} 含删除命令: {_truncate(command, 80)}")
        if not _is_path_param(key, value):
            continue
        cleaned = _clean_path(value)
        if cleaned and cleaned not in seen_paths:
            seen_paths.append(cleaned)
        hit = _check_path(value, roots)
        if hit is not None:
            add(hit[0], hit[1])

    # ── 5. 参数整体（非路径的字符串也可能夹带命令） ──
    if not any(category == "destructive_delete" for category in categories):
        joined = "\n".join(_iter_strings(params if params is not None else {}))
        command = _command_hit(joined)
        if command:
            add("destructive_delete", f"参数含删除命令: {_truncate(command, 80)}")

    return RiskAssessment(
        high_risk=bool(categories),
        categories=tuple(categories),
        reasons=tuple(reasons),
        paths=tuple(seen_paths),
    )


def is_high_risk(
    action: str,
    tool_name: str = "",
    params: Any = None,
    *,
    safety: str = "",
    force: bool = False,
    allowed_roots: Sequence[str] | None = None,
) -> bool:
    """便捷判断：这次调用是否需要送模型审查（等价于 ``assess_risk(...).high_risk``）。"""
    return assess_risk(
        action,
        tool_name,
        params,
        safety=safety,
        force=force,
        allowed_roots=allowed_roots,
    ).high_risk


def extract_paths(params: Any) -> tuple[str, ...]:
    """从参数里提取路径类值（给审查器做确定性证据快照用）。"""
    paths: list[str] = []
    for key, value in _iter_param_items(params if params is not None else {}):
        if not isinstance(value, str) or not value:
            continue
        if not _is_path_param(key, value):
            continue
        cleaned = _clean_path(value)
        if cleaned and cleaned not in paths:
            paths.append(cleaned)
    return tuple(paths)
