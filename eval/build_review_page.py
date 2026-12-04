"""Fill the team review page with the audit items (eval/judging/audit.jsonl), blind: no Claude labels.

usage: uv run python eval/build_review_page.py [--out eval/review/kg-mention-review.html]
The page stores each reviewer's labels in its artifact database at audit/<reviewer id>; export them to
eval/judging/audit-labels.jsonl as {"item", "reviewer", "label"} lines for score.py.
"""

import argparse
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIELDS = ("item", "element_type", "element_name", "text", "matched_spans", "span_contexts", "concept")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--items", type=Path, default=HERE / "judging" / "audit.jsonl")
    parser.add_argument("--template", type=Path, default=HERE / "review_page.template.html")
    parser.add_argument("--out", type=Path, default=HERE / "review" / "kg-mention-review.html")
    args = parser.parse_args()
    items = [{k: row[k] for k in FIELDS if k in row}
             for row in map(json.loads, args.items.read_text().splitlines()) if row]
    # JSON inside <script>: keep it JSON, but no "<" can close the tag early.
    payload = json.dumps(items, ensure_ascii=False).replace("<", "\\u003c")
    page = args.template.read_text()
    if page.count("__ITEMS__") != 1:
        raise SystemExit("template must contain exactly one __ITEMS__ placeholder")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(page.replace("__ITEMS__", payload))
    print(f"wrote {len(items)} items to {args.out}")


if __name__ == "__main__":
    main()
