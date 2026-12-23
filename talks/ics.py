"""
Hand-written iCalendar (RFC 5545) output for the saved-talks download.

The file is a handful of properties per talk, so the text is written here rather than taking on an
iCalendar dependency, and only the properties a calendar client needs to list an event are emitted.
Deliberately free of Django and of the models: the view maps a talk to plain values, which keeps the
escaping and folding testable without a database.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterable


CRLF = "\r\n"
MAX_LINE_OCTETS = 75
# ASCII and untranslated on purpose: RFC 5545 wants a stable product identifier, not a label
PRODID = "-//PyCon DE and PyData Berlin//Talks//EN"


@dataclass(frozen=True)
class CalendarEvent:
    """One calendar event, as plain values so the builder never touches models."""

    uid: str
    title: str
    start: datetime
    end: datetime
    location: str
    description: str
    url: str


def escape_text(value: str) -> str:
    r"""
    Escape a TEXT value as RFC 5545 section 3.3.11 asks.

    The backslash goes first, so the escapes added for the other characters are not escaped a second
    time. A newline becomes the two characters ``\n``, which is what keeps a crafted title from
    injecting a property or a whole event into the file.
    """
    escaped = value.replace("\\", "\\\\")
    escaped = escaped.replace(";", "\\;").replace(",", "\\,")
    return escaped.replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")


def fold_line(line: str) -> str:
    """
    Fold one content line at 75 octets, continuation lines starting with a single space.

    Widths are counted after UTF-8 encoding, so a multi-byte character is never split across two
    lines, and the leading space of a continuation line counts toward its limit.
    """
    pieces: list[str] = []
    current = ""
    used = 0
    limit = MAX_LINE_OCTETS
    for char in line:
        size = len(char.encode("utf-8"))
        if used + size > limit:
            pieces.append(current)
            current = ""
            used = 0
            limit = MAX_LINE_OCTETS - 1
        current += char
        used += size
    pieces.append(current)
    return pieces[0] + "".join(f"{CRLF} {piece}" for piece in pieces[1:])


def format_utc(moment: datetime) -> str:
    """
    Format a datetime as an RFC 5545 UTC timestamp.

    Converted to UTC explicitly: the site's time zone is Europe/Berlin, so anything that formatted
    the local value would emit the wrong hour.
    """
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def build_calendar(events: Iterable[CalendarEvent], *, stamp: datetime | None = None) -> str:
    """
    Return the text of a ``VCALENDAR`` holding one ``VEVENT`` per event.

    ``stamp`` fills the ``DTSTAMP`` RFC 5545 requires; it is injectable so a test can pin it. Every
    line is folded and terminated with CRLF, including the last one.
    """
    dtstamp = format_utc(stamp or datetime.now(UTC))
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}"]
    for event in events:
        lines.extend(_event_lines(event, dtstamp))
    lines.append("END:VCALENDAR")
    return "".join(f"{fold_line(line)}{CRLF}" for line in lines)


def _event_lines(event: CalendarEvent, dtstamp: str) -> list[str]:
    """Return the content lines of one ``VEVENT``, before folding."""
    return [
        "BEGIN:VEVENT",
        f"UID:{event.uid}",
        f"DTSTAMP:{dtstamp}",
        f"SUMMARY:{escape_text(event.title)}",
        f"DTSTART:{format_utc(event.start)}",
        f"DTEND:{format_utc(event.end)}",
        f"LOCATION:{escape_text(event.location)}",
        f"DESCRIPTION:{escape_text(event.description)}",
        f"URL:{event.url}",
        "END:VEVENT",
    ]
