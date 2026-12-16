"""provider ``usage`` 字段归一：输入 / 输出 / 缓存命中。

面板上的「缓存命中率」只认 ``extensions["usage"]`` 里的 ``cache_hit_tokens`` /
``cache_miss_tokens``（``statistics/tracker.py`` 落库、``observability._record_context``
算比率、``statistics/billing_parts/core._split_cache_tokens`` 计价，三处同一口径）。
所以每个 provider 都必须把「自己那套字段」翻译成这两个键，否则命中率恒为 0：

* DeepSeek 官方：``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``（已含在
  ``prompt_tokens`` 里）；
* OpenAI 官方：``prompt_tokens_details.cached_tokens``（同样含在 ``prompt_tokens`` 里）；
* 各家 OpenAI 兼容网关：``prompt_tokens_details.cached_tokens`` /
  ``input_tokens_details.cached_tokens`` / 顶层 ``cached_tokens`` / DeepSeek 式
  ``prompt_cache_hit_tokens``，写法不一，这里逐个兜；
* Anthropic：``cache_read_input_tokens``（命中）与 ``cache_creation_input_tokens``
  （写缓存，没命中），且它的 ``input_tokens`` **不含**这两项 —— 必须补回总量。

口径约定（与 DeepSeek 一致，也是计费侧 ``_split_cache_tokens`` 的前提）：

    ``input_tokens == cache_hit_tokens + cache_miss_tokens``

``cache_miss_tokens`` 必须显式算出来：只看命中的话，``_record_context`` 的
``hit / (hit + miss)`` 会把「命中 100%、未命中 0」这种假象画上仪表盘；反过来，
没有命中（或供应商根本没报缓存字段）时 miss 也不能留 0，否则 ``hit + miss == 0``
会被当成「无数据」而不是「0% 命中」。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def _int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return 0
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def _deepseek_cache(usage: Mapping[str, Any]) -> tuple[int, int]:
    return _int(usage.get("prompt_cache_hit_tokens")), _int(usage.get("prompt_cache_miss_tokens"))


def _openai_details_cache(usage: Mapping[str, Any]) -> int:
    """OpenAI 系（含兼容网关）的命中 token 数，写法各不相同，逐个兜。"""
    for container in ("prompt_tokens_details", "input_tokens_details", "prompt_cache_details"):
        details = usage.get(container)
        if not isinstance(details, Mapping):
            continue
        for key in ("cached_tokens", "cache_read_tokens", "cache_hit_tokens", "cache_read_input_tokens"):
            hit = _int(details.get(key))
            if hit:
                return hit
    for key in ("cached_tokens", "cache_read_tokens", "cache_hit_tokens", "cache_read_input_tokens"):
        hit = _int(usage.get(key))
        if hit:
            return hit
    return 0


def openai_usage_fields(usage: Mapping[str, Any]) -> dict[str, Any]:
    """OpenAI 兼容响应的 ``usage`` → NeoBot 统一 usage 字段。

    ``prompt_tokens`` 已含命中部分，所以未命中 = 输入总量 - 命中。DeepSeek 官方（自带
    成对的 hit/miss）同样走这里，行为与改造前一致。

    ``miss`` 只在供应商**显式**报了非 0 时才采用（DeepSeek 原生
    ``prompt_cache_miss_tokens``）；除此之外一律按 ``input_tokens - hit`` 补算 ——
    包括 hit 为 0（供应商没报缓存字段）的情况，否则 ``hit + miss == 0`` 会被下游
    当成「无数据」而不是「0% 命中」。
    """
    input_tokens = _int(usage.get("prompt_tokens")) or _int(usage.get("input_tokens"))
    output_tokens = _int(usage.get("completion_tokens")) or _int(usage.get("output_tokens"))
    hit, miss = _deepseek_cache(usage)
    if not hit:
        hit = _openai_details_cache(usage)
    if not miss and input_tokens > 0:
        miss = max(input_tokens - hit, 0)
    fields: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_hit_tokens": hit,
        "cache_miss_tokens": miss,
    }
    details = usage.get("completion_tokens_details")
    if isinstance(details, Mapping):
        # reasoning_tokens 等输出构成由消费方从这里读（见 _extract_usage_summary）
        fields["completion_tokens_details"] = dict(details)
    return fields


def anthropic_usage_fields(usage: Mapping[str, Any]) -> dict[str, Any]:
    """Anthropic 响应的 ``usage`` → NeoBot 统一 usage 字段。

    Anthropic 的 ``input_tokens`` **不含**缓存读写：总输入 = ``input_tokens`` +
    ``cache_read_input_tokens`` + ``cache_creation_input_tokens``。不补回来的话，
    计费会漏掉全部缓存 token（少算），命中率也会算成 100%。

    未命中 = 常规输入 + 写缓存（写缓存同样不享受命中价）。这两项本身就是「没命中的那部分」，
    所以除 ``input_tokens == 0`` 外不会出现命中与未命中双双为 0。
    """
    plain_input = _int(usage.get("input_tokens")) or _int(usage.get("prompt_tokens"))
    cache_read = _int(usage.get("cache_read_input_tokens"))
    cache_creation = _int(usage.get("cache_creation_input_tokens"))
    return {
        "input_tokens": plain_input + cache_read + cache_creation,
        "output_tokens": _int(usage.get("output_tokens")) or _int(usage.get("completion_tokens")),
        # 命中 = 读缓存；未命中 = 常规输入 + 写缓存（写缓存同样不享受命中价）
        "cache_hit_tokens": cache_read,
        "cache_miss_tokens": plain_input + cache_creation,
    }
