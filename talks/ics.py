"""
Build iCalendar text for the saved-talks download.

The project carries no iCalendar dependency and the feature needs only a handful of RFC 5545 rules,
so the escaping, the 75-octet folding and the VEVENT assembly live here. Nothing in this module
touches the database or the request, which keeps the text rules testable without a Django client.
"""

from datetime import UTC
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from .models import Talk


# Identify the producer to the calendar client. RFC 5545 requires the property; the value itself is
# free-form, so it names the site rather than a version.
PRODID = "-//PioneersHub//pyconde-talks//EN"

# RFC 5545 section 3.1: a content line (without its CRLF) is at most 75 octets, and anything longer
# is folded onto continuation lines that begin with a single space.
MAX_LINE_OCTETS = 75

# A calendar entry has room for a sentence or two, and the talk page holds the rest. The cut is in
# characters, not octets, because the fold takes care of the byte length afterwards.
DESCRIPTION_MAX_LENGTH = 200


def escape_text(value: str) -> str:
    """
    Escape a value so it is safe as an iCalendar TEXT property value.

    The backslash goes first because it is the escape character itself: escaping it last would
    double every backslash the other replacements just introduced. Line breaks are rewritten first,
    so a lone CR becomes the same escaped newline sequence as a CRLF pair instead of surviving as a
    raw control character inside the property.
    """
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n")
    return (
        cleaned.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    )


def fold_line(line: str) -> str:
    """
    Fold one content line at 75 octets and return the physical lines joined by CRLF.

    The width is measured in UTF-8 octets, one character at a time, so a multi-byte character is
    never cut in half: half a character is undecodable for the client. A continuation line starts
    with a single space, which counts toward its own 75 octets, so only the first physical line may
    hold a full 75.
    """
    if len(line.encode("utf-8")) <= MAX_LINE_OCTETS:
        return line

    parts: list[str] = []
    current: list[str] = []
    used = 0
    budget = MAX_LINE_OCTETS
    for char in line:
        size = len(char.encode("utf-8"))
        if used + size > budget:
            parts.append("".join(current))
            current = []
            used = 0
            # One octet of the continuation line belongs to its leading space.
            budget = MAX_LINE_OCTETS - 1
        current.append(char)
        used += size
    parts.append("".join(current))
    return "\r\n ".join(parts)


def _format_utc(moment: datetime) -> str:
    """Return a datetime in the UTC form RFC 5545 uses for date-time values."""
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def describe(talk: Talk, talk_url: str) -> str:
    """
    Build the escaped DESCRIPTION value: a short text, then the link to the talk page.

    The text is the talk's description, or its abstract when there is no description, cut to a
    readable length. The cut happens before the link is appended so the link is never truncated, and
    the talk's own line breaks are kept: they arrive escaped, and the client renders them as breaks
    in the entry.
    """
    source = talk.description or talk.abstract or ""
    text = source.strip()[:DESCRIPTION_MAX_LENGTH].strip()
    body = f"{text}\n{talk_url}" if text else talk_url
    return escape_text(body)


def build_vevent(
    talk: Talk,
    *,
    talk_url: str,
    uid_domain: str,
    dtstamp: datetime,
) -> list[str]:
    """
    Return the property lines of one VEVENT, not yet folded.

    ``UID`` and ``DTSTAMP`` stay in because a client needs both to import the event, and the stable
    UID on the talk id is what lets a later download update the existing entry instead of adding a
    duplicate. A talk without a room simply carries no ``LOCATION``.
    """
    end_time = talk.end_time or talk.start_time + talk.duration
    lines = [
        f"UID:talk-{talk.pk}@{uid_domain}",
        f"DTSTAMP:{_format_utc(dtstamp)}",
        f"DTSTART:{_format_utc(talk.start_time)}",
        f"DTEND:{_format_utc(end_time)}",
        f"SUMMARY:{escape_text(talk.title)}",
    ]
    if talk.room:
        lines.append(f"LOCATION:{escape_text(talk.room.name)}")
    lines.append(f"DESCRIPTION:{describe(talk, talk_url)}")
    return lines


def build_calendar(events: Sequence[Sequence[str]]) -> str:
    """
    Assemble the VCALENDAR text from the prepared VEVENT property lists.

    Every timestamp is UTC, so the document needs no VTIMEZONE. Each line is folded and terminated
    with CRLF, including the last, as RFC 5545 requires.
    """
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}"]
    for event in events:
        lines.append("BEGIN:VEVENT")
        lines.extend(event)
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "".join(f"{fold_line(line)}\r\n" for line in lines)
