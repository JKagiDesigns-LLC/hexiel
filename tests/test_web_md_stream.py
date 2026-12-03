"""The web UI draws a streaming reply incrementally: blocks that ended at a blank line (outside a code fence)
keep their DOM and only the open tail is re-rendered (md.js markdownSettled). That is only correct if, at every
point of the stream, rendering the settled pieces separately gives exactly the HTML of one full render.
Runs md.js under node, the way app.js uses it, cutting a reply at every few characters."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

HARNESS = r"""
const fs = require("fs"), vm = require("vm");
const ctx = {};
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), ctx);
const { renderMarkdown, markdownSettled } = ctx;
const text = JSON.parse(fs.readFileSync(0, "utf8"));
let bad = [], checks = 0, frozen = 0;
// replay the stream the way app.js does: per draw, freeze what settled since last time, render the tail
let st = { done: 0, html: "" };
for (let cut = 1; cut <= text.length; cut += 3) {
  const now = text.slice(0, cut);
  const end = markdownSettled(now, st.done);
  if (end > st.done) { st.html += renderMarkdown(now.slice(st.done, end)); st.done = end; frozen++; }
  const drawn = st.html + renderMarkdown(now.slice(st.done));
  checks++;
  if (drawn !== renderMarkdown(now) && bad.length < 3) bad.push(cut);
}
console.log(JSON.stringify({ bad, checks, frozen }));
"""


def run(text: str, tmp_path) -> dict:
    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS)
    out = subprocess.run([NODE, str(harness), str(ROOT / "hexiel" / "web" / "md.js")], input=json.dumps(text),
                         capture_output=True, text=True, timeout=120, check=True)
    return json.loads(out.stdout)


def test_incremental_draw_matches_full_render_at_every_point(tmp_path):
    from bench_webui_render import sample_reply
    result = run(sample_reply(6000), tmp_path)
    assert result["bad"] == [] and result["checks"] > 1500
    assert result["frozen"] > 20            # finished blocks really are kept, not re-rendered


def test_blank_lines_inside_a_code_fence_do_not_settle_it(tmp_path):
    text = ("intro\n\n```python\ndef f():\n\n    return 1\n\n\n```\n\nafter\n\n```\nopen fence at the end\n\n"
            "- a\n- b\n\n> q\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n```js\nx\n```\n```\nunclosed\n\nstill code")
    result = run(text, tmp_path)
    assert result["bad"] == []
