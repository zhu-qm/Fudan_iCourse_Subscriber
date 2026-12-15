#!/usr/bin/env python3
"""Generate / regenerate the course-wide exam review note.

Usage:
    python scripts/generate_course_note.py --course-id 30004
    python scripts/generate_course_note.py --course-id 30004,30005 --force
    python scripts/generate_course_note.py --course-id 30004 --db data/icourse.db

The note integrates each lecture's compact review outline (复习提纲). Missing
outlines for older lectures are generated from their summaries first.  The
configured LLM providers are used (same fallback order as lecture summaries).
An existing note is reused unchanged when its source hash still matches all
lecture reviews; pass ``--force`` to regenerate anyway.
"""

from __future__ import annotations

import argparse
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.ai.course_note import CourseNoteGenerator  # noqa: E402
from src.ai.summarizer import Summarizer  # noqa: E402
from src.data.database import Database  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--course-id", required=True,
        help="Comma-separated course IDs (e.g. 30004 or 30004,30005)",
    )
    parser.add_argument(
        "--db", default="data/icourse.db",
        help="Database path (default: data/icourse.db)",
    )
    parser.add_argument(
        "--force", action="store_true",
        help="Regenerate even if the stored note's source hash is up to date",
    )
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print(f"Database not found: {args.db}", file=sys.stderr)
        sys.exit(1)

    course_ids = [c.strip() for c in args.course_id.split(",") if c.strip()]
    if not course_ids:
        print("No valid course IDs provided.", file=sys.stderr)
        sys.exit(1)

    db = Database(args.db)
    try:
        summarizer = Summarizer()
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(2)

    generator = CourseNoteGenerator(summarizer)
    failures = 0
    for cid in course_ids:
        course = db.get_course(cid) or {}
        title = course.get("title") or cid
        print(f"\n[Course Note] {cid} — {title}", flush=True)
        try:
            outcome = generator.generate(
                db, cid, course_title=title, force=args.force,
            )
        except Exception as e:
            failures += 1
            print(f"  [FAIL] {type(e).__name__}: {e}", file=sys.stderr)
            traceback.print_exc()
            continue
        if outcome.status == "generated" and outcome.note:
            note = outcome.note
            print(
                f"  generated: {len(note.get('content') or '')} chars, "
                f"lectures={note.get('lecture_count')}, "
                f"model={note.get('model')}",
                flush=True,
            )
        elif outcome.status == "unchanged":
            print("  unchanged — use --force to regenerate", flush=True)
        else:
            print("  skipped: no lecture summaries found", flush=True)

    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
