from knowledge_engine_ai.copilot.cited_provenance_subset import select_cited_provenance


def test_select_cited_provenance_example_1() -> None:
    assert select_cited_provenance({}, ["e1"]) == {}


def test_select_cited_provenance_example_2() -> None:
    assert select_cited_provenance(
        {"e1": {"source_id": "s1"}, "e2": {"source_id": "s2"}}, ["e2"]
    ) == {"e2": {"source_id": "s2"}}


def test_select_cited_provenance_example_3() -> None:
    assert select_cited_provenance({"e1": {"source_id": "s1"}}, ["e9"]) == {}


def test_select_cited_provenance_example_4() -> None:
    assert select_cited_provenance({}, ["e1"]) == {}


def test_select_cited_provenance_example_5() -> None:
    assert select_cited_provenance(
        {"e1": {"source_id": "s1"}, "e2": {"source_id": "s2"}}, ["e2"]
    ) == {"e2": {"source_id": "s2"}}


def test_select_cited_provenance_example_6() -> None:
    assert select_cited_provenance({"e1": {"source_id": "s1"}}, ["e9"]) == {}


def test_select_cited_provenance_example_7() -> None:
    assert select_cited_provenance({"e1": {"source_id": "s1"}, "e2": {"source_id": "s2"}}, []) == {}


def test_select_cited_provenance_example_8() -> None:
    assert select_cited_provenance(
        {"e1": {"source_id": "s1"}, "e2": {"source_id": "s2"}}, ["e1", "e2"]
    ) == {"e1": {"source_id": "s1"}, "e2": {"source_id": "s2"}}


def test_select_preserves_provenance_order() -> None:
    provenance = {"e1": {"source_id": "s1"}, "e2": {"source_id": "s2"}}
    result = select_cited_provenance(provenance, ["e2", "missing", "e1", "e2"])
    assert list(result) == ["e1", "e2"]
    assert result["e1"] is provenance["e1"]
