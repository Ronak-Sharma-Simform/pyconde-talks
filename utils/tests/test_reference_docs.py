"""Guard tests that keep the reference pages true to the code.

``docs/reference/endpoints.md`` documents every named URL pattern and
``docs/reference/templates.md`` documents every template file. The contract both pages keep: each
documented item is the first cell of a Markdown table row, wrapped in backticks and nothing else,
and appears once. These tests read the pages that way, so a reformatted table still passes and a
missing or stale row fails.
"""

from pathlib import Path

import pytest
from allauth.socialaccount.providers.discord.urls import urlpatterns as discord_urlpatterns
from django.conf import settings
from django.urls import URLPattern

from event_talks import urls as event_talks_urls
from talks import urls as talks_urls
from users import urls as users_urls


REPO_ROOT = Path(settings.BASE_DIR)
TEMPLATE_ROOT = REPO_ROOT / "templates"
ENDPOINTS_DOC = REPO_ROOT / "docs" / "reference" / "endpoints.md"
TEMPLATES_DOC = REPO_ROOT / "docs" / "reference" / "templates.md"
PROJECT_URL_PATTERNS = (
    *event_talks_urls.urlpatterns,
    *talks_urls.urlpatterns,
    *users_urls.urlpatterns,
)
THIRD_PARTY_PATTERNS = set(discord_urlpatterns)


def _shown(doc: Path) -> str:
    """Return a page path as a reader would look it up."""
    return doc.relative_to(REPO_ROOT).as_posix()


def _documented_entries(doc: Path) -> list[str]:
    """Return the item named by the first cell of every table row, in page order."""
    entries: list[str] = []
    for line in doc.read_text(encoding="utf-8").splitlines():
        if not line.startswith("|"):
            continue
        first = line.split("|")[1].strip()
        if not first.startswith("`") or not first.endswith("`"):
            continue
        entry = first[1:-1]
        if entry:
            entries.append(entry)
    return entries


def _named_patterns() -> set[str]:
    """Return every name the project's URL modules give to a pattern of their own.

    Entries that are not ``URLPattern`` instances are the admin and allauth ``include()`` calls. The
    Discord patterns come from the provider package, so they are dropped by identity.
    """
    names: set[str] = set()
    for pattern in PROJECT_URL_PATTERNS:
        if not isinstance(pattern, URLPattern) or pattern in THIRD_PARTY_PATTERNS:
            continue
        if pattern.name:
            names.add(pattern.name)
    return names


def _template_paths() -> set[str]:
    """Return the repository-relative path of every template file."""
    return {p.relative_to(REPO_ROOT).as_posix() for p in TEMPLATE_ROOT.rglob("*.html")}


def test_endpoints_doc_lists_every_named_url_pattern() -> None:
    """Every named URL pattern has a row on the endpoints page."""
    missing = sorted(_named_patterns() - set(_documented_entries(ENDPOINTS_DOC)))
    assert not missing, f"add these URL names to {_shown(ENDPOINTS_DOC)}: {', '.join(missing)}"


def test_endpoints_doc_lists_no_stale_url_pattern() -> None:
    """Every row on the endpoints page still names a URL pattern the project declares."""
    stale = sorted(set(_documented_entries(ENDPOINTS_DOC)) - _named_patterns())
    assert not stale, f"drop these names from {_shown(ENDPOINTS_DOC)}: {', '.join(stale)}"


def test_templates_doc_lists_every_template_file() -> None:
    """Every template file has a row on the templates page."""
    missing = sorted(_template_paths() - set(_documented_entries(TEMPLATES_DOC)))
    assert not missing, f"add these templates to {_shown(TEMPLATES_DOC)}: {', '.join(missing)}"


def test_templates_doc_lists_no_stale_template() -> None:
    """Every row on the templates page still names a template file on disk."""
    stale = sorted(set(_documented_entries(TEMPLATES_DOC)) - _template_paths())
    assert not stale, f"drop these templates from {_shown(TEMPLATES_DOC)}: {', '.join(stale)}"


@pytest.mark.parametrize(
    "doc",
    [pytest.param(ENDPOINTS_DOC, id="endpoints"), pytest.param(TEMPLATES_DOC, id="templates")],
)
def test_reference_docs_list_each_entry_once(doc: Path) -> None:
    """A page never gives the same item two rows."""
    entries = _documented_entries(doc)
    repeated = sorted({entry for entry in entries if entries.count(entry) > 1})
    assert not repeated, f"keep one row per item in {_shown(doc)}: {', '.join(repeated)}"
