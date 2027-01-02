"""Run the real Light pipeline and compare with an optional saved report."""

from __future__ import annotations

import argparse
import difflib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

M6_URL = (
    "https://www.apple.com/shop/buy-mac/macbook-pro/14-inch-silver-nano-texture-display-"
    "apple-m6-chip-12-core-cpu-12-core-gpu-32gb-memory-1tb-storage"
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=M6_URL, help="Exact product configuration URL")
    parser.add_argument("--old-report", type=Path, help="Previously exported Light report")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    old = args.old_report.read_text(encoding="utf-8") if args.old_report else None

    from verdict.config import Settings
    from verdict.errors import VerdictError
    from verdict.pipeline import ResearchRequest, run_research

    try:
        result = run_research(ResearchRequest(text=args.url, mode="light"), Settings.from_env())
    except VerdictError as exc:
        raise SystemExit(f"Live Light research failed: {exc}") from exc

    diagnostics = result.diagnostics
    counts = diagnostics.get("source_accounting", {})
    score = diagnostics.get("score_summary", {})
    assert counts["usable"] == sum(counts["by_type"].values())
    assert counts["usable"] <= counts["analyzed"] <= counts["retrieved"] <= counts["discovered"]
    assert score["evidence"] == min(score["evidence_raw"], score["evidence_cap"])
    if score["verdict"] is not None:
        assert score["verdict"] == min(score["quality"], score["verdict_cap"])
        assert score["evidence"] >= 50
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "new-light-report.md").write_text(result.markdown + "\n", encoding="utf-8")
    (args.output_dir / "diagnostics.json").write_text(
        json.dumps(diagnostics, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    if old is not None:
        diff = "".join(difflib.unified_diff(old.splitlines(keepends=True),
                       result.markdown.splitlines(keepends=True), fromfile="old", tofile="new"))
        (args.output_dir / "report.diff").write_text(diff, encoding="utf-8")
    print(json.dumps({"source_accounting": counts, "score_summary": score}, indent=2))
    print(f"Saved live results to {args.output_dir}")
    if old is None:
        print("No old report supplied; no old/new comparison was produced.")


if __name__ == "__main__":
    main()
