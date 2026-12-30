"""Offline tests for the dependency-free Markdown renderer (executed with Node)."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

MD_JS = Path(__file__).resolve().parents[1] / "src" / "myhand" / "web" / "markdown.js"
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not available")


def render(text: str) -> str:
    script = (
        "const m = require(process.argv[1]);"
        "process.stdout.write(JSON.stringify(m.renderMarkdown(process.argv[2])));"
    )
    result = subprocess.run(
        [NODE, "-e", script, str(MD_JS), text],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=10,
    )
    return json.loads(result.stdout)


def test_markdown_blocks_and_inline():
    html = render(
        "# 标题\n\n**粗体** 与 *斜体* 和 `code` ~~删除~~\n\n- 一\n- 二\n\n1. 甲\n\n> 引用\n\n---\n\n"
        "```python\nprint('<x>')\n```\n\n[链接](https://example.com)"
    )
    assert "<h1>标题</h1>" in html
    assert "<strong>粗体</strong>" in html and "<em>斜体</em>" in html
    assert "<code>code</code>" in html and "<del>删除</del>" in html
    assert "<ul><li>一</li><li>二</li></ul>" in html
    assert "<ol><li>甲</li></ol>" in html
    assert "<blockquote>引用</blockquote>" in html and "<hr>" in html
    assert '<pre><code class="lang-python">print(&#39;&lt;x&gt;&#39;)</code></pre>' in html
    assert '<a href="https://example.com"' in html


def test_markdown_escapes_html_and_unsafe_links():
    html = render("<script>alert(1)</script> & [bad](javascript:alert(1)) <img src=x onerror=alert(1)>")
    assert "<script>" not in html and "<img" not in html and "<a " not in html
    assert "&lt;script&gt;" in html and "&amp;" in html
    assert render("") == ""
    assert render("第一行\n第二行") == "<p>第一行<br>第二行</p>"
