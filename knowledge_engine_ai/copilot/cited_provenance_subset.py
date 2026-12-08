"""Select a subset of citation provenance based on cited excerpt IDs.

Return a new dictionary containing only the entries from citation_provenance
whose keys appear in cited_excerpt_ids, preserving the order of citation_provenance.
Keys in cited_excerpt_ids not present in citation_provenance are ignored.
Empty citation_provenance or cited_excerpt_ids returns an empty dictionary.
Values are not copied, and neither argument is mutated.
"""

from __future__ import annotations

from typing import Any


def select_cited_provenance(
    citation_provenance: dict[str, dict[str, Any]], cited_excerpt_ids: list[str]
) -> dict[str, dict[str, Any]]:
    cited_ids = set(cited_excerpt_ids)
    return {key: value for key, value in citation_provenance.items() if key in cited_ids}
