"""Turn a "what if" comparison into a page: the same day under two policies, side by side.

    python3 viz/build_whatif.py runs/whatif-<a>-vs-<b>          # writes whatif.html next to comparison.json

comparison.json comes from `python -m sim.whatif`: {"a": {"policy"}, "b": {"policy"}, "rows": [{"label", "a", "b", "clear"}]}.
"clear" is false when repeated runs of the two sides overlap: the page then says the difference may be chance.
"""
import argparse
import json
from html import escape
from pathlib import Path

STYLE = """
:root{--bg:#fff;--fg:#16191f;--muted:#59616d;--line:#e1e4e9;--a:#257de0;--b:#f47230;--track:#f3f5f7}
@media (prefers-color-scheme:dark){:root{--bg:#121419;--fg:#e8eaef;--muted:#9aa1ae;--line:#2a2e37;--a:#338ced;--b:#e76624;--track:#1a1d24;color-scheme:dark}}
*{box-sizing:border-box}
body{margin:0 auto;max-width:960px;padding:32px 20px 48px;background:var(--bg);color:var(--fg);font:15px/1.5 Inter,system-ui,sans-serif}
h1{font-size:26px;line-height:1.2;margin:0 0 6px;text-wrap:balance}p{margin:0 0 20px;color:var(--muted);max-width:70ch}
.key{display:flex;flex-wrap:wrap;gap:8px 24px;margin-bottom:12px;font-weight:600}.key i{display:inline-block;width:12px;height:12px;border-radius:3px;margin-right:7px;vertical-align:-1px}
table{width:100%;border-collapse:collapse}th,td{padding:12px 8px;border-top:1px solid var(--line);text-align:left;vertical-align:middle}
th[scope=row]{font-weight:500;width:32%}.change{width:92px;text-align:right;font-variant-numeric:tabular-nums;color:var(--muted)}.change.moved{color:var(--fg);font-weight:600}
.pair{display:grid;grid-template-columns:1fr 84px;gap:3px 10px;align-items:center;font-size:13px;font-variant-numeric:tabular-nums}
.track{height:12px;border-radius:0 4px 4px 0;background:var(--track)}.bar{height:12px;border-radius:0 4px 4px 0;min-width:0}
.a{background:var(--a)}.b{background:var(--b)}
@media (max-width:560px){th[scope=row]{width:auto;display:block;border:0;padding-bottom:0}td{border:0}tr{display:block;border-top:1px solid var(--line)}td{display:block}.change{width:auto;text-align:left;padding-top:0}}
"""


def show(value):
    if isinstance(value, float) and not value.is_integer():
        return f"{value:,.2f}"
    return f"{value:,.0f}" if isinstance(value, (int, float)) else "–" if value is None else str(value)


def change(a, b):
    if not all(isinstance(v, (int, float)) for v in (a, b)):
        return "" if a == b else "changed"
    return "same" if a == b else ("+" if b > a else "−") + show(abs(b - a))


def row_html(row):
    """One measure with its two bars. Each measure has its own scale: calls and pounds do not share an axis."""
    a, b = row["a"], row["b"]
    top = max([abs(v) for v in (a, b) if isinstance(v, (int, float))] or [0]) or 1
    bars = "".join(f'<div class="track"><div class="bar {k}" style="width:{abs(v) / top * 100 if isinstance(v, (int, float)) else 0:.1f}%"></div></div>'
                   f"<span>{escape(show(v))}</span>" for k, v in (("a", a), ("b", b)))
    diff = change(a, b)
    chance = row.get("clear") is False and diff != "same"   # with repeated runs: the two sides overlap
    return (f'<tr><th scope="row">{escape(row["label"])}</th><td><div class="pair">{bars}</div></td>'
            f'<td class="change{"" if diff == "same" or chance else " moved"}">{escape(diff)}{"<br>may be chance" if chance else ""}</td></tr>')


def page(data):
    a, b = escape(str(data["a"]["policy"])), escape(str(data["b"]["policy"]))
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>What if: {a} or {b}</title><style>{STYLE}</style><h1>The same day under two policies</h1>"
            f"<p>Same people, same customers, same script. Only the policy changed. Each row has its own scale. "
            f"With a live LLM no two runs are identical, so a small difference can be chance.</p>"
            f'<div class="key"><span><i class="a"></i>{a}</span><span><i class="b"></i>{b}</span></div>'
            f"<table>{''.join(map(row_html, data['rows']))}</table></html>\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("run", type=Path, help="folder with comparison.json")
    folder = ap.parse_args().run
    out = folder / "whatif.html"
    out.write_text(page(json.loads((folder / "comparison.json").read_text(encoding="utf-8"))), encoding="utf-8")
    print(f"page: {out}")


if __name__ == "__main__":
    main()
