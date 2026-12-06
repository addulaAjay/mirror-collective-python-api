#!/usr/bin/env python3
"""Live eval of the rr-1.1 pattern extractor against the reviewed example set.

Opt-in and never run in CI: it calls OpenAI (gpt-4o-mini) once per case per
repeat with the team-authored eval texts only.

    RR_EXTRACTOR_LIVE_EVAL=1 OPENAI_API_KEY=... \\
        PYTHONPATH=. python scripts/eval_pattern_extractor.py [--record] \\
        [--case ID ...] [--repeat N]

--record   write each case's latest raw response into the eval set file, so
           tests/test_pattern_extraction_eval_set.py replays it offline. Do
           this after any prompt/schema change (and bump EXTRACTOR_VERSION).
--repeat   run each case N times to check stability (temperature is 0, but
           outputs can still vary); a case passes only if every run passes.

Exit codes: 0 all cases pass, 1 some case failed, 2 not enabled/misconfigured.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.app.services.openai_service import OpenAIService
from src.app.services.patterns.extraction_eval import (
    EvalCase,
    Recorded,
    case_source,
    check_case,
    load_eval_set,
    save_eval_set,
)
from src.app.services.patterns.extractor import (
    EXTRACTOR_VERSION,
    ExtractorSettings,
    PatternExtractor,
)

ENABLE_VAR = "RR_EXTRACTOR_LIVE_EVAL"
DEFAULT_EVAL_SET = (
    Path(__file__).resolve().parent.parent
    / "tests"
    / "fixtures"
    / "pattern_extraction_eval.rr-1.1.json"
)


class _RecordingService:
    """Wraps OpenAIService and keeps the last raw response."""

    def __init__(self, inner: OpenAIService):
        self._inner = inner
        self.last_response: Optional[str] = None

    async def send_with_overrides_async(self, **kwargs: Any) -> str:
        self.last_response = None
        response = await self._inner.send_with_overrides_async(**kwargs)
        self.last_response = response
        return response


async def _run_case(
    case: EvalCase, svc: _RecordingService, settings: ExtractorSettings, repeat: int
) -> tuple[List[str], Optional[str]]:
    failures: List[str] = []
    extractor = PatternExtractor(svc, settings=settings)
    for run in range(1, repeat + 1):
        result = await extractor.extract(case_source(case))
        failures.extend(f"run {run}: {f}" for f in check_case(case, result))
    return failures, svc.last_response


def _with_recording(case: EvalCase, response: str, model: str) -> EvalCase:
    recorded = Recorded(
        model=model,
        extractor_version=EXTRACTOR_VERSION,
        recorded_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        response=response,
    )
    return case.model_copy(update={"recorded": recorded})


async def _main(args: argparse.Namespace) -> int:
    eval_set = load_eval_set(args.eval_set)
    selected = [c for c in eval_set.cases if not args.case or c.id in args.case]
    settings = ExtractorSettings()
    svc = _RecordingService(OpenAIService())

    by_category: Dict[str, List[bool]] = defaultdict(list)
    recorded: Dict[str, EvalCase] = {}
    for case in selected:
        failures, response = await _run_case(case, svc, settings, args.repeat)
        by_category[case.category].append(not failures)
        status = "PASS" if not failures else "FAIL"
        print(f"{status} {case.category:<16} {case.id}")
        for failure in failures:
            print(f"     - {failure}")
        if args.record and response is not None:
            recorded[case.id] = _with_recording(case, response, settings.model)

    total = sum(len(v) for v in by_category.values())
    passed = sum(sum(v) for v in by_category.values())
    print(f"\n{passed}/{total} cases passed (extractor {EXTRACTOR_VERSION})")
    for category, results in sorted(by_category.items()):
        print(f"  {category:<16} {sum(results)}/{len(results)}")

    if args.record:
        cases = tuple(recorded.get(c.id, c) for c in eval_set.cases)
        save_eval_set(args.eval_set, eval_set.model_copy(update={"cases": cases}))
        print(f"recorded {len(recorded)} responses into {args.eval_set}")
    return 0 if passed == total else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--record", action="store_true")
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--eval-set", type=Path, default=DEFAULT_EVAL_SET)
    args = parser.parse_args()

    if os.getenv(ENABLE_VAR) != "1":
        print(f"live eval is opt-in: set {ENABLE_VAR}=1 (calls OpenAI)")
        return 2
    if not os.getenv("OPENAI_API_KEY"):
        print("OPENAI_API_KEY is required for the live eval")
        return 2
    if args.repeat < 1:
        print("--repeat must be >= 1")
        return 2
    return asyncio.run(_main(args))


if __name__ == "__main__":
    sys.exit(main())
