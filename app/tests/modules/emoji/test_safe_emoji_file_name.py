"""表情包文件名清洗与空名称回退测试。"""

from __future__ import annotations

import unittest

from neobot_app.emoji.service_parts.models import _safe_emoji_file_name


class SafeEmojiFileNameTests(unittest.TestCase):
    def test_empty_name_uses_uuid_prefix(self) -> None:
        name = _safe_emoji_file_name(None, "png")
        self.assertRegex(name, r"^emoji_[0-9a-f]{12}\.png$")

    def test_empty_stem_fallback_imports_uuid4(self) -> None:
        # 去掉两端空格后文件名是 "."，非空，但 Path(".").stem 为空。
        name = _safe_emoji_file_name(" . ", "jpg")
        self.assertRegex(name, r"^emoji_[0-9a-f]{12}\.jpg$")

    def test_normal_name_sanitized(self) -> None:
        self.assertEqual(
            _safe_emoji_file_name("Hello World!.PNG", "png"),
            "Hello_World_.png",
        )


if __name__ == "__main__":
    unittest.main()
