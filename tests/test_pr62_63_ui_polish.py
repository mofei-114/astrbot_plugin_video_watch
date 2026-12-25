"""Stage 2C regression guards for PR #62/#63 UI polish:
1. `labelHistoryState` preserves `已分享` when `comment_verification_sole_share` is False/0
   (QQ delivered in the same round) during `pending`/`under_review`, while preserving
   `评论核验中` when `sole_share` is True/1/omitted.
2. Narrow-screen (`<=480px`, tested down to `340px`) `.theme-trigger-label` ellipsis guard
   prevents long theme names from overflowing the single-row `.topbar-controls`.
3. Post-#61..#63 merged Dashboard redlines & contract invariants.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = PLUGIN_ROOT / "views" / "dashboard"


def _extract_media_block(css: str, header: str) -> str:
    idx = css.rfind(header)
    assert idx >= 0, f"Missing media query header: {header}"
    brace_start = css.find("{", idx)
    assert brace_start >= 0
    depth = 0
    for pos in range(brace_start, len(css)):
        ch = css[pos]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return css[brace_start + 1 : pos]
    raise AssertionError(f"Unclosed media query block: {header}")


def test_label_history_state_respects_sole_share_flag() -> None:
    js = (DASHBOARD_DIR / "app.js").read_text(encoding="utf-8")

    # All 3 history rendering sites (detail modal, cover wall, list view) pass sole_share
    assert (
        js.count(
            "labelHistoryState(item.state, item.comment_verification_status, item.comment_verification_sole_share)"
        )
        == 3
    )

    node = shutil.which("node")
    if not node:
        pytest.skip("node binary not installed in this environment")

    m = re.search(r"function labelHistoryState\([\s\S]*?\n  \}", js)
    assert m is not None, "Could not locate labelHistoryState in app.js"

    harness = (
        m.group(0)
        + "\nconst cases = ["
        + "['shared', 'pending', false],"
        + "['shared', 'under_review', 0],"
        + "['shared', 'pending', true],"
        + "['shared', 'under_review', 1],"
        + "['shared', 'pending', undefined],"
        + "['shared', 'under_review', null],"
        + "['shared', 'shadow_hidden', false],"
        + "['watched', 'shadow_hidden', true],"
        + "['watched', 'deleted_or_filtered', 1]"
        + "];"
        + "console.log(JSON.stringify(cases.map(([s, v, sole]) => labelHistoryState(s, v, sole))));"
    )
    proc = subprocess.run(
        [node, "-e", harness],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    res = json.loads(proc.stdout)
    # Non-sole share (QQ delivered) stays "已分享" even during pending/under_review
    assert res[0] == {"text": "已分享", "cls": "pill-success"}
    assert res[1] == {"text": "已分享", "cls": "pill-success"}
    # Sole share / legacy omitted stays "评论核验中"
    assert res[2] == {"text": "评论核验中", "cls": "pill-info"}
    assert res[3] == {"text": "评论核验中", "cls": "pill-info"}
    assert res[4] == {"text": "评论核验中", "cls": "pill-info"}
    assert res[5] == {"text": "评论核验中", "cls": "pill-info"}
    # Terminal states unchanged
    assert res[6] == {"text": "已分享", "cls": "pill-success"}
    assert res[7] == {"text": "评论被吞 · 未送达", "cls": "pill-danger"}
    assert res[8] == {"text": "评论被吞 · 未送达", "cls": "pill-danger"}


def test_narrow_screen_theme_trigger_label_ellipsis_protection() -> None:
    css = (DASHBOARD_DIR / "styles.css").read_text(encoding="utf-8")
    narrow_480 = _extract_media_block(css, "@media (max-width: 480px)")

    trigger_m = re.search(r"\.topbar-controls \.theme-trigger\s*\{([^}]+)\}", narrow_480)
    assert trigger_m is not None
    assert "min-width: 0;" in trigger_m.group(1)
    assert "overflow: hidden;" in trigger_m.group(1)

    label_m = re.search(r"\.topbar-controls \.theme-trigger-label\s*\{([^}]+)\}", narrow_480)
    assert label_m is not None
    body = label_m.group(1)
    assert "display: block;" in body
    assert "min-width: 0;" in body
    assert "max-width: 100%;" in body
    assert "overflow: hidden;" in body
    assert "text-overflow: ellipsis;" in body
    assert "white-space: nowrap;" in body

    caret_m = re.search(r"\.topbar-controls \.theme-trigger-caret\s*\{([^}]+)\}", narrow_480)
    assert caret_m is not None
    assert "flex-shrink: 0;" in caret_m.group(1)


def test_post_pr62_63_dashboard_redlines_and_js_syntax() -> None:
    html_path = DASHBOARD_DIR / "index.html"
    css_path = DASHBOARD_DIR / "styles.css"
    js_path = DASHBOARD_DIR / "app.js"

    for path in (html_path, css_path, js_path):
        assert not path.read_bytes().startswith(b"\xef\xbb\xbf"), f"BOM forbidden in {path.name}"

    html = html_path.read_text(encoding="utf-8")
    css = css_path.read_text(encoding="utf-8")
    js = js_path.read_text(encoding="utf-8")
    schema = json.loads((PLUGIN_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))

    def _count_leaves(obj: dict) -> int:
        total = 0
        for val in obj.values():
            if isinstance(val, dict) and val.get("type") == "object" and isinstance(val.get("items"), dict):
                total += _count_leaves(val["items"])
            elif isinstance(val, dict) and "type" in val:
                total += 1
        return total

    assert _count_leaves(schema) == 172

    data_cfg_all = re.findall(r'data-cfg="([^"]+)"', html)
    form_match = re.search(r'<form[^>]*id="settings-form"[^>]*>([\s\S]*?)</form>', html)
    assert form_match is not None
    form_cfg = re.findall(r'data-cfg="([^"]+)"', form_match.group(1))
    subpages = re.findall(r'data-settings-pane="([^"]+)"', html)

    assert len(form_cfg) == 144
    assert len(data_cfg_all) == 145
    assert len(subpages) == 7

    visible_text = re.sub(r"<[^>]+>", " ", re.sub(r"<!--[\s\S]*?-->", "", html))
    for banned in ("SESSDATA", "bili_jct", "DedeUserID", "provider_id", "aweme_id", "UMO"):
        assert re.search(rf"\b{re.escape(banned)}\b", visible_text) is None

    assert "data-provider-id=" not in html
    assert "data-provider-id=" not in js
    assert "data-provider-id=" not in css
    assert re.findall(r"\bon[a-z]+\s*=", html, re.I) == []
    assert 'target="_blank"' not in html
    assert 'target="_blank"' not in js
    assert [float(x) for x in re.findall(r"font-size\s*:\s*([0-9.]+)px", css) if float(x) < 11.5] == []

    node = shutil.which("node")
    if node:
        proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr
