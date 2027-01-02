"""Run a live Light investigation for a supplied product URL."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-url", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    from verdict.config import Settings
    from verdict.errors import VerdictError
    from verdict.pipeline import ResearchRequest, run_research

    try:
        result = run_research(ResearchRequest(text=args.live_url, mode="light"), Settings.from_env())
    except VerdictError as exc:
        raise SystemExit(f"Live research failed: {exc}") from exc
    args.output_dir.mkdir(parents=True, exist_ok=True)
    output = args.output_dir / "light-report.md"
    output.write_text(result.markdown.rstrip() + "\n", encoding="utf-8")
    print(f"Saved {output}")
    print(f"Assessment: {result.assessment}")


if __name__ == "__main__":
    main()
