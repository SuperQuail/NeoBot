import pytest

from neobot_app.builtin_plugins.minigame.parts.chengyu_reading import check_link


@pytest.mark.parametrize("word", ["空城计", "一技之长", "行百里者半九十"])
def test_opening_word_accepts_chinese_idioms_of_different_lengths(word):
    assert check_link("", word, "", "") == ""


@pytest.mark.parametrize("word", ["", "长", "abc", "一技之长!", "一 技之长"])
def test_word_must_contain_only_chinese_characters(word):
    assert check_link("", word, "", "")


@pytest.mark.parametrize(
    ("previous", "word"),
    [
        ("一技之长", "长驱直入"),
        ("一技之长", "长篇大论"),
        ("意味深长", "常胜将军"),
    ],
)
def test_contextual_dictionary_readings_allow_homophones(previous, word):
    assert check_link(previous, word, "", "") == ""


@pytest.mark.parametrize(
    ("previous", "word", "claim"),
    [
        ("语重心长", "长幼有序", "chang2"),
        ("通宵达旦", "胆大心细", "dan4"),
        ("一技之长", "马到成功", "garbage"),
    ],
)
def test_identical_claims_cannot_override_character_and_tone(previous, word, claim):
    assert check_link(previous, word, claim, claim)


@pytest.mark.parametrize("claim", ["", "chang", "chang3", "dan4", "zhang3"])
def test_unlisted_polyphonic_phrase_needs_a_matching_attested_reading(claim):
    assert check_link("一技之长", "长痛不如短痛", "chang2", claim)


def test_unlisted_polyphonic_phrase_accepts_contextual_reading():
    assert check_link("一技之长", "长痛不如短痛", "", "chang2") == ""
    assert check_link("孤掌难鸣", "名不副实", "", "") == ""
