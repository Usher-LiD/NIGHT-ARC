"""Shared device language. UI keys stay stable across locales."""
import json
import os
from pathlib import Path
import re
import tempfile


LANGUAGES = {"zh-CN": "简体中文", "en": "English"}
LANGUAGE_FILE = Path("/storage/.config/night-arc/language")
CATALOG = json.loads(Path(__file__).with_name("ui-english.json").read_text(encoding="utf-8"))
# Match complete phrases first when a status line contains multiple fields.
PHRASES = re.compile("|".join(map(re.escape, sorted(CATALOG, key=len, reverse=True))))


def language():
    try:
        value = LANGUAGE_FILE.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return "zh-CN"
    return value if value in LANGUAGES else "zh-CN"


def set_language(code):
    if not isinstance(code, str) or code not in LANGUAGES:
        raise ValueError("无效语言")
    path = LANGUAGE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".language-", delete=False) as tmp:
        name = tmp.name
    try:
        Path(name).write_text(code + chr(10), encoding="ascii")
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def translate(value, locale):
    if locale != "en" or not isinstance(value, str) or value.isascii():
        return value
    if value in CATALOG:
        return CATALOG[value]
    return PHRASES.sub(lambda m: CATALOG[m[0]], value)
