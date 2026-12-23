"""Build company/org_chart.html: a self-contained org chart with avatars and personas embedded.

    python company/tools/build_org_chart.py
"""
import json
import sys
from pathlib import Path

COMPANY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(COMPANY.parent))

from apps.common import personas  # noqa: E402
from apps.server import APP_NAMES  # noqa: E402


def main():
    people = [{**p, "profile_md": (COMPANY / "personas" / f"{pid}.md").read_text(encoding="utf-8").split("---", 2)[2].strip()}
              for pid, p in personas().items()]
    data = {"people": people, "systems": APP_NAMES,
            "avatars": {p["id"]: (COMPANY / p["avatar"]).read_text(encoding="utf-8").strip() for p in people}}
    # "</" must not appear inside the inline <script>.
    blob = json.dumps(data, default=str, ensure_ascii=False).replace("</", "<\\/")
    html = Path(__file__).with_name("org_chart_template.html").read_text(encoding="utf-8").replace("/*DATA*/null", blob)
    out = COMPANY / "org_chart.html"
    out.write_text(html, encoding="utf-8")
    print(f"wrote {out} ({len(html) // 1024} KB)")


if __name__ == "__main__":
    main()
