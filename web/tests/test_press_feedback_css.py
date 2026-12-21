"""Press feedback in ``web/style.css`` must not set ``transform``.

A lone vowel-chart cell is itself a ``.seg-btn`` positioned with
``transform: translate(-50%, -50%)``. An ``:active`` rule that sets
``transform: scale(...)`` replaces that translate while the button is
held, so the cell jumps about 29 px off its anchor on every click. The
press scale uses the standalone ``scale`` property, which composes with
``transform`` instead of replacing it.
"""

import re
from pathlib import Path

STYLE_CSS = Path(__file__).resolve().parents[1] / "style.css"

# selector { body } with no nested braces (style.css has no nesting).
_RULE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _active_rules() -> list[tuple[str, str]]:
    css = _COMMENT.sub("", STYLE_CSS.read_text(encoding="utf-8"))
    return [
        (sel.strip(), body)
        for sel, body in _RULE.findall(css)
        if ":active" in sel
    ]


def test_active_rules_exist() -> None:
    assert _active_rules(), "expected the button press rules in style.css"


def test_active_rules_never_set_transform() -> None:
    offenders = [
        sel
        for sel, body in _active_rules()
        if re.search(r"(^|[;\s])transform\s*:", body)
    ]
    assert not offenders, (
        "press feedback must use the `scale` property, not `transform`, "
        f"or transform-positioned buttons jump while held: {offenders}"
    )
