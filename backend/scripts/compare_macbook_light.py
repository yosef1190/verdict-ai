"""Re-run the offline MacBook fixture or run a live Light Research investigation."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-url", help="Use configured research providers for this product URL")
    parser.add_argument("--output-dir", type=Path, default=ROOT / "docs" / "research-comparison")
    args = parser.parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    if args.live_url:
        from verdict.config import Settings
        from verdict.errors import VerdictError
        from verdict.pipeline import ResearchRequest, run_research
        try:
            result = run_research(ResearchRequest(text=args.live_url, mode="light"), Settings.from_env())
        except VerdictError as exc:
            raise SystemExit(f"Live research failed: {exc}") from exc
        output = args.output_dir / "macbook-air-m3-light-live.md"
    else:
        from pytest import MonkeyPatch
        from tests.test_engine_repair import _run_product
        with MonkeyPatch.context() as patch:
            result, _, _ = _run_product(patch, mode="light")
        output = args.output_dir / "macbook-air-m3-light-fixture-after.md"
    output.write_text(result.markdown.rstrip() + "\n", encoding="utf-8")
    print(f"Saved {output} ({len(result.markdown.split())} words)")
    print(f"Score summary: {result.diagnostics.get('score_summary', {})}")


if __name__ == "__main__":
    main()
