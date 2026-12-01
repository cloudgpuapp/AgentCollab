"""The dark theme keeps the main UI colour pairs readable."""

import re
from pathlib import Path

CSS = Path(__file__).resolve().parents[1] / "agentcollab" / "static" / "app.css"


def luminance(hex_color):
    channels = [int(hex_color[i:i + 2], 16) / 255 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return sum(c * weight for c, weight in zip(linear, (0.2126, 0.7152, 0.0722), strict=True))


def test_dark_theme_text_contrast():
    dark = re.search(r"@media\s*\(prefers-color-scheme:\s*dark\)\s*\{\s*:root\s*\{([^}]+)\}", CSS.read_text())
    assert dark, "the system dark preference needs its own palette"
    colors = dict(re.findall(r"--([\w-]+):\s*#([0-9a-f]{6})\b", dark.group(1)))
    pairs = {
        "text": ("bg", "panel", "well", "sun", "sun-soft", "violet-soft", "green-soft", "red-soft", "mint"),
        "muted": ("bg", "panel", "well", "sun-soft", "violet-soft", "green-soft", "red-soft"),
        "link": ("bg", "panel", "violet-soft"),
        "ok": ("panel", "green-soft", "mint"),
        "warn": ("panel", "sun", "sun-soft"),
        "bad": ("panel", "red-soft"),
        "on-accent": ("text", "accent", "signal"),
    }
    for fg, backgrounds in pairs.items():
        for bg in backgrounds:
            low, high = sorted((luminance(colors[fg]), luminance(colors[bg])))
            assert (high + 0.05) / (low + 0.05) >= 4.5, (fg, bg)
