"""Render a Markdown file (with ```mermaid diagrams) to a standalone HTML page and open it in the browser.
usage: python tools/preview_doc.py [DESIGN.md]   -> writes DESIGN.html next to it"""
import json
import pathlib
import sys
import webbrowser

args = [a for a in sys.argv[1:] if not a.startswith("--")]
src = pathlib.Path(args[0] if args else pathlib.Path(__file__).parent.parent / "DESIGN.md").resolve()
out = src.with_suffix(".html")
html = """<!doctype html><html><head><meta charset="utf-8"><title>%s</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/github-markdown-css@5/github-markdown.min.css">
<style>body{margin:0;background:var(--bgColor-default,#fff)} .markdown-body{max-width:1100px;margin:0 auto;padding:32px 16px}
pre.mermaid{background:transparent;text-align:center}</style>
<script src="https://cdn.jsdelivr.net/npm/marked@12/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js"></script>
</head><body><article class="markdown-body" id="c"></article>
<script>
const md = %s;
const r = new marked.Renderer();
const code = r.code.bind(r);
r.code = (c, lang) => {
  const text = typeof c === "object" ? c.text : c, l = typeof c === "object" ? c.lang : lang;
  if (l === "mermaid") return '<pre class="mermaid">' + text.replace(/</g, "&lt;") + "</pre>";
  return code(c, lang);
};
document.getElementById("c").innerHTML = marked.parse(md, {renderer: r});
const dark = matchMedia("(prefers-color-scheme: dark)").matches;
mermaid.initialize({startOnLoad: false, theme: dark ? "dark" : "default", flowchart: {wrappingWidth: 220}});
// Measure text only after web fonts load; otherwise boxes are sized for the fallback font and labels get clipped.
document.fonts.ready.then(() => mermaid.run({querySelector: ".mermaid"}));
</script></body></html>""" % (src.stem, json.dumps(src.read_text()))
out.write_text(html)
print(out)
if "--no-open" not in sys.argv:
    webbrowser.open(out.as_uri())
