import json

import pytest

from tests.helpers.cli_loader import load_script

ag = load_script("attribution_graph.py")


def small(*links):
    """app is the root. Each link is (source, target) or (source, target, used)."""
    links = [(*link, True)[:3] for link in links]
    ids = dict.fromkeys(["app", *(i for source, target, _ in links for i in (source, target))])
    return {
        "graph": {"root": "app"},
        "nodes": [{"id": i, "name": i, "kind": "project"} for i in ids],
        "links": [
            {"source": s, "target": t, "relation": "installs", "used": used, "evidence": "https://example.com"}
            for s, t, used in links
        ],
    }


def test_the_real_file_is_fine():
    graph = json.loads(ag.GRAPH.read_text(encoding="utf-8"))
    assert ag.problems(graph) == []
    assert sum(ag.score(graph).values()) == pytest.approx(1)


def test_credit_flows_down_to_what_the_parts_are_built_on():
    share = ag.score(small(("app", "model"), ("app", "font"), ("model", "base")))
    assert share == pytest.approx({"app": 0.5, "model": 0.125, "font": 0.25, "base": 0.125})


def test_something_used_in_two_places_is_credited_for_both():
    share = ag.score(small(("app", "a"), ("app", "b"), ("a", "shared"), ("b", "shared")))
    assert share["shared"] == pytest.approx(0.25)


def test_weights_replace_the_even_split_and_the_rest_stays_with_the_project():
    share = ag.score(small(("app", "a"), ("app", "b")), {"app": {"a": 0.3}})
    assert share == pytest.approx({"app": 0.7, "a": 0.3, "b": 0})


def test_unconfirmed_use_gets_nothing_and_cannot_be_weighted():
    graph = small(("app", "a"), ("app", "data", None))
    assert ag.score(graph) == pytest.approx({"app": 0.5, "a": 0.5, "data": 0})
    with pytest.raises(ValueError, match="no confirmed link"):
        ag.score(graph, {"app": {"data": 0.1}})


def test_people_take_nothing_from_others_until_weights_name_them():
    graph = ag.with_people(small(("app", "a")), ["sam", "kim"])
    assert ag.score(graph) == pytest.approx({"app": 0.5, "a": 0.5, "git:sam": 0, "git:kim": 0})
    assert ag.score(graph, {"app": {"git:sam": 0.4, "a": 0.5}})["git:sam"] == pytest.approx(0.4)


@pytest.mark.parametrize("weights", [{"app": {"a": 1.2}}, {"app": {"a": -0.1}}, {"app": {"a": float("nan")}}])
def test_impossible_weights_are_refused(weights):
    with pytest.raises(ValueError):
        ag.score(small(("app", "a")), weights)


def says(a, b, times):
    return {"for": "app", "a": a, "b": b, "times": times}


def test_a_comparison_moves_credit_only_between_the_two_things_compared():
    graph = small(("app", "a"), ("app", "b"), ("app", "c"), ("app", "d"))
    weights = ag.compared(graph, [says("a", "b", 3)])
    assert weights["app"] == pytest.approx({"a": 0.1875, "b": 0.0625, "c": 0.125, "d": 0.125})
    assert sum(ag.score(graph, weights).values()) == pytest.approx(1)


def test_comparisons_carry_over_and_disagreement_meets_in_the_middle():
    graph = small(("app", "a"), ("app", "b"), ("app", "c"))
    chain = ag.compared(graph, [says("a", "b", 2), says("b", "c", 2)])["app"]
    assert chain["a"] / chain["c"] == pytest.approx(4)
    split = ag.compared(graph, [says("a", "b", 2), says("a", "b", 8)])["app"]
    assert split["a"] / split["b"] == pytest.approx(4)


@pytest.mark.parametrize("bad", [says("a", "a", 2), says("a", "b", 0), says("a", "b", float("nan")), says("a", "data", 2)])
def test_impossible_comparisons_are_refused(bad):
    with pytest.raises(ValueError):
        ag.compared(small(("app", "a"), ("app", "b"), ("app", "data", None)), [bad])


@pytest.mark.parametrize("part, key", [("nodes", "name"), ("links", "used"), ("links", "relation")])
def test_a_missing_field_is_named(part, key):
    graph = small(("app", "a"))
    del graph[part][0][key]
    assert f"no {key} in" in ag.problems(graph)[0]


@pytest.mark.parametrize(
    "text, says_why",
    [
        ('{"nobody": {}}', "not in the graph: nobody"),
        ('{"nobody": 1}', "must hold weights"),
        ('[{"for": ["x"], "a": "q", "b": "r", "times": 2}]', "nothing to compare for"),
        ('[{"a": "q"}]', "not a comparison"),
        ("not json", "Expecting value"),
    ],
)
def test_bad_opinions_end_in_one_sentence_not_a_traceback(text, says_why, tmp_path, monkeypatch):
    opinions = tmp_path / "opinions.json"
    opinions.write_text(text, encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["attribution_graph.py", str(opinions)])
    with pytest.raises(SystemExit, match=says_why):
        ag.main()


def test_mistakes_in_the_file_are_named():
    graph = small(("app", "a"), ("a", "b"), ("b", "a"), ("app", "a"))
    graph["links"][0]["evidence"] = "no/such/file.md"
    graph["links"].append({**graph["links"][1], "target": "ghost"})
    graph["nodes"].append({"id": "alone", "name": "alone", "kind": "project"})
    graph["links"][1]["listed"] = "last May"
    text = "\n".join(ag.problems(graph))
    for expected in ("linked twice", "no evidence", "ghost", "nothing links to alone", "goes in a circle", "listed must"):
        assert expected in text
