"""Regression: _safe_emoji_file_name must import uuid4 before all uses."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


def _models_path() -> Path:
    path = Path(__file__).resolve()
    models = path.parents[3] / "src" / "neobot_app" / "emoji" / "service_parts" / "models.py"
    if models.exists():
        return models
    return Path("app/src/neobot_app/emoji/service_parts/models.py").resolve()


def _load_models():
    models = _models_path()
    name = "emoji_models_under_test"
    # Always reload so red/green swaps of the file are visible.
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, models)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class SafeEmojiFileNameTests(unittest.TestCase):
    def test_empty_name_uses_uuid_prefix(self) -> None:
        mod = _load_models()
        name = mod._safe_emoji_file_name(None, "png")
        self.assertTrue(name.startswith("emoji_"))
        self.assertTrue(name.endswith(".png"))

    def test_empty_stem_fallback_imports_uuid4(self) -> None:
        """Truthy basename with empty stem must not NameError on uuid4."""
        mod = _load_models()

        class FakePath:
            def __init__(self, value):
                self._value = str(value)

            @property
            def name(self) -> str:
                # First Path(...) in the function uses .name
                return "weird"

            @property
            def stem(self) -> str:
                # Second Path(raw_name) uses .stem; empty triggers uuid4 fallback
                return ""

        with patch.object(mod, "Path", FakePath):
            name = mod._safe_emoji_file_name("weird", "jpg")
        self.assertTrue(name.startswith("emoji_"))
        self.assertTrue(name.endswith(".jpg"))

    def test_normal_name_sanitized(self) -> None:
        mod = _load_models()
        self.assertEqual(
            mod._safe_emoji_file_name("Hello World!.PNG", "png"),
            "Hello_World_.png",
        )


if __name__ == "__main__":
    unittest.main()
