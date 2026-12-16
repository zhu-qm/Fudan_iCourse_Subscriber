"""Classify processing failures as transient (worth retrying) or permanent.

The retry budget (``error_count`` vs ``Database.get_unprocessed_lectures``'s
``max_errors``) exists to stop a permanently-broken lecture from clogging
every workflow run — e.g. a really video-only recording, or a lecture whose
video has been removed from the school server.  It must NOT be consumed by
temporary infrastructure hiccups: WebVPN returning HTTP 504, a connection
reset, an ffmpeg download that never got past opening the URL, or a dropped
stream (``IncompleteAudioError``).  Those lectures should simply be tried
again on the next run.

This module is deliberately pure (no imports from the rest of the project):
both ``Database`` (when deciding which rows are still retryable) and the
pipeline (when recording a fresh error) use it, including for rows written
by older versions before the classification existed.
"""

from __future__ import annotations

from typing import Optional


# Substrings (lower-cased) that identify a *media* problem rather than a
# transport / infra problem.  A lecture whose recording genuinely has no
# audio cannot be fixed by retrying.
_PERMANENT_TRANSCRIBE_MARKERS = (
    "does not contain any stream",
    "no audio stream",
    "video-only",
)

# Substrings that identify a transient LLM / network failure during the
# summarization stage.
_TRANSIENT_SUMMARIZE_MARKERS = (
    "timeout",
    "timed out",
    "connection",
    "connectionerror",
    "connection reset",
    "reset by peer",
    "broken pipe",
    "eof",
    "429",
    "500",
    "502",
    "503",
    "504",
    "500 ",
    "502 ",
    "503 ",
    "504 ",
    "rate limit",
    "overloaded",
    "temporarily",
    "service unavailable",
    "gateway",
)


def is_transient_error(stage: Optional[str],
                       message: Optional[str]) -> bool:
    """True when the recorded error is a transient failure worth retrying.

    ``transcribe`` errors default to transient: the permanent cases (video
    with no audio stream) are either marked processed or explicitly matched
    by ``_PERMANENT_TRANSCRIBE_MARKERS``.  Everything else in that stage is
    a download / ffmpeg / network / ASR-runtime problem — none of which is
    caused by the lecture itself.
    """
    stage = (stage or "").strip().lower()
    msg = (message or "").lower()

    if stage == "transcribe":
        return not any(m in msg for m in _PERMANENT_TRANSCRIBE_MARKERS)

    if stage == "summarize":
        return any(m in msg for m in _TRANSIENT_SUMMARIZE_MARKERS)

    # ``no_video`` is a media-state signal (recording not published yet);
    # keep it on the normal capped retry budget.
    return False
