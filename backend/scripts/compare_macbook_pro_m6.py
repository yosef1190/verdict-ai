"""Run the real research pipeline and compare with an optional saved report."""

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
    parser.add_argument("--mode", choices=("light", "medium", "deep", "all"), default="light")
    parser.add_argument("--old-report", type=Path, help="Previously exported Light report")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    old = args.old_report.read_text(encoding="utf-8") if args.old_report else None

    from verdict.config import Settings
    from verdict.errors import VerdictError
    from verdict.pipeline import ResearchRequest, run_research

    modes = ("light", "medium", "deep") if args.mode == "all" else (args.mode,)
    failures = []
    for mode in modes:
        try:
            result = run_research(
                ResearchRequest(text=args.url, mode=mode), Settings.from_env(),
                progress=lambda message: print(f"[{mode}] {message}", file=sys.stderr, flush=True),
            )
        except VerdictError as exc:
            failures.append(f"{mode}: {exc}")
            print(f"{mode} failed: {exc}", file=sys.stderr)
            continue
        diagnostics = result.diagnostics
        counts = diagnostics["source_accounting"]
        assessment = result.assessment
        assert counts["usable"] == sum(counts["by_type"].values())
        assert counts["usable"] <= counts["analyzed"] <= counts["retrieved"] <= counts["discovered"]
        assert assessment and assessment["version"] == 2
        assert (assessment["score"] is None) == (assessment["recommendation"] == "Inconclusive")
        output = args.output_dir / mode
        output.mkdir(parents=True, exist_ok=True)
        (output / "report.md").write_text(result.markdown + "\n", encoding="utf-8")
        (output / "diagnostics.json").write_text(json.dumps(diagnostics, indent=2, ensure_ascii=False), encoding="utf-8")
        if old is not None:
            diff = "".join(difflib.unified_diff(old.splitlines(keepends=True),
                           result.markdown.splitlines(keepends=True), fromfile="old", tofile=mode))
            (output / "report.diff").write_text(diff, encoding="utf-8")
        print(json.dumps({"mode": mode, "source_accounting": counts, "assessment": assessment}, indent=2))
    if failures:
        raise SystemExit("Live research failed for " + ", ".join(failures))
    print(f"Saved live results to {args.output_dir}")
    if old is None:
        print("No old report supplied; no old/new comparison was produced.")


if __name__ == "__main__":
    main()
