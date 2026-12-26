from types import SimpleNamespace
from unittest.mock import Mock

from knowledge_engine_ai.copilot.discovery_policy import _seed_dois


def test_invalid_seed_does_not_consume_ranked_slot() -> None:
    workflow = Mock()
    workflow.evidence_report.papers = [
        SimpleNamespace(doi=value)
        for value in (
            "10.1000/bad seed",
            "10.1000/a\u2003b",
            "\x1e10.1000/bad",
            "10.1000/bad\x85",
            "10.1000/a\x7fb",
            " 10.1000/First ",
            "10.1000/first",
            "10.1000/second",
            "10.1000/third",
        )
    ]
    policy = Mock(citation_snowball_seed_limit=2)
    assert _seed_dois(workflow, policy) == ("10.1000/First", "10.1000/second")
