"""把成语接龙的本轮状态叠在可独立替换的宣纸、卷轴、进度和印章图层上。"""

from __future__ import annotations

import base64
from functools import cache
from html import escape
from pathlib import Path
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..games.chengyu import ChengyuCard


_ASSETS = Path(__file__).resolve().parent.parent / "assets"


@cache
def _stylesheet() -> str:
    """一次内联静态文件，同一进程的不同卡片共用样式。"""
    folder = _ASSETS / "chengyu"
    css = (folder / "card.css").read_text(encoding="utf-8")

    def embed(match: re.Match[str]) -> str:
        name = match[1]
        path = (_ASSETS / "fonts" if name == "FusionPixel8px-zh_hans.woff2" else folder) / name
        mime = "font/woff2" if name.endswith(".woff2") else "image/webp"
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"url(data:{mime};base64,{data})"

    return re.sub(r"url\(([\w.-]+)\)", embed, css)


def _progress(steps: int, target: int) -> str:
    # 节点小到看不清时改用连续刻度；数字一直显示原始进度。
    done = min(steps, target)
    nodes = []
    if target <= 18:
        for index in range(target):
            state = "pending"
            if index < done:
                state = "done"
            elif index == done and done > 0:
                state = "active"
            nodes.append(f'<i class="node {state}"></i>')
        # 填色止于下一条等待接续的节点中心。
        percent = min(100, 100 * done / max(1, target - 1))
    else:
        percent = 100 * done / target
    return (
        f'<div class="track" role="progressbar" aria-label="本轮接龙进度" '
        f'aria-valuemin="0" aria-valuemax="{target}" aria-valuenow="{done}" '
        f'style="--progress:{percent:.3f}%">' + "".join(nodes) + "</div>"
    )


def render_chengyu_html(card: ChengyuCard) -> str:
    """直接交给通用 main.card 元素截图端口，不依赖网络或系统字体文件路径。"""
    steps, target = max(0, int(card.steps)), max(1, int(card.target))
    max_steps = int(card.max_steps)
    last_word = (card.words[-1] if card.words else card.previous_word).strip()
    scroll_word = card.word_pending or last_word or card.status
    tail = escape(last_word[-1:])
    seal = (
        f'<span class="chengyu-seal">{tail}</span>'
        if tail
        else '<span class="chengyu-seal opening-seal" aria-hidden="true"></span>'
    )
    history = ""
    if card.words:
        items = "".join(f"<li>{escape(word)}</li>" for word in card.words[-6:])
        history = f'<div class="history"><b>本轮词录</b><ol>{items}</ol></div>'
    footer = f"<footer>{escape(card.footer)}</footer>" if card.footer else ""
    progress = f"第 {steps}/{target} 条"
    context = ""
    if card.word_pending:
        context = "待判定"
    elif not card.words and card.previous_word:
        context = "承接上轮"
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{escape(card.title)}</title>
<style>{_stylesheet()}</style></head><body><main class="card">
<header><h1>{escape(card.title)}</h1>
<p>第 {int(card.round_number)} 轮　·　{progress}　·　{escape(card.status)}</p></header>
<section class="chengyu-scroll"><i class="chengyu-brush"></i>
<div class="inscription"><strong class="chengyu-word">{escape(scroll_word)}</strong>
<small>{context}</small></div>{seal}</section>
<section class="chengyu-progress"><div class="progress-labels">
<span>接龙进度 · 目标 {target} 条</span><strong>{progress}</strong><span>本轮最多 {max_steps} 步</span>
</div>{_progress(steps, target)}</section>
<section class="stats"><div>目标条数<b>{target} 条</b></div><div>已接<b>{steps} 条</b></div>
<div>剩余步数<b>{max(0, max_steps - steps)} 步</b></div></section>
<section class="rules"><h2>本轮规则</h2><dl>
<div><dt>每条时限</dt><dd>{int(card.step_timeout_seconds)} 秒</dd></div>
<div><dt>接龙得分</dt><dd>每条 +{int(card.step_score)} 分</dd></div>
<div><dt>达成奖励</dt><dd>额外 +{target} 分</dd></div>
</dl>{history}</section>{footer}</main></body></html>"""
