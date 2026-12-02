"""检查成语接龙首尾字在词中的普通话读音。"""

import unicodedata


def _reading(word: str, index: int, hint: str) -> str:
    # 第一次接词时才加载两份词典，避免每次启动机器人都加载拼音数据。
    from pypinyin.contrib.tone_convert import to_tone3
    from pypinyin.phrases_dict import phrases_dict
    from pypinyin.pinyin_dict import pinyin_dict

    if word in phrases_dict:
        pronunciations = phrases_dict[word][index]
    else:
        single = pinyin_dict.get(ord(word[index]))
        if not single:
            return ""
        pronunciations = single.split(",")

    candidates = {to_tone3(item, neutral_tone_with_five=True) for item in pronunciations}
    if len(candidates) == 1:
        return candidates.pop()

    # 词典仍有多个候选时，由 AI 根据词义选读音；只接受字典收录的带调拼音。
    hint = hint.strip().lower().replace("ü", "v").replace("u:", "v")
    return hint if hint in candidates else ""


def check_link(previous_word: str, word: str, previous_tail: str, current_head: str) -> str:
    """接得上时返回空串，否则返回原因。词条是否为成语仍由 AI 判定。"""
    if len(word) < 2 or not all(
        char == "〇"
        or unicodedata.name(char, "").startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-"))
        for char in word
    ):
        return "成语须由至少两个汉字组成。"
    if not previous_word:
        return ""

    tail = _reading(previous_word, -1, previous_tail)
    head = _reading(word, 0, current_head)
    if not tail or not head:
        return "无法确认首尾字在词中的读音，请给出带声调数字的拼音。"
    if tail != head:
        return f"「{previous_word[-1]}」读 {tail}，「{word[0]}」读 {head}，首尾字的读音或声调不同。"
    return ""
