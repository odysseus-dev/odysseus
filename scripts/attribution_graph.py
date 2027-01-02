#!/usr/bin/env python3
"""Check docs/attribution/graph.json and work out credit shares from it.

    python scripts/attribution_graph.py                  check the file, then split evenly
    python scripts/attribution_graph.py opinions.json    split by someone's weights or comparisons instead
    python scripts/attribution_graph.py --people         also add every commit author and co-author

The graph holds facts. How much each part matters is an opinion or a measurement, so it stays out of it.
See docs/attribution/README.md.
"""

import argparse
import json
import math
import subprocess
import sys
from datetime import date
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GRAPH = REPO / "docs" / "attribution" / "graph.json"
PERSON = "git:"  # ids added by --people


def problems(graph, repo=REPO):
    """What is wrong with the file, as a list of sentences. Empty means it is fine."""
    wanted = ("nodes", ("id", "name", "kind")), ("links", ("source", "target", "relation", "used", "evidence"))
    found = [f"no {key} in {item}" for part, keys in wanted for item in graph[part] for key in keys if key not in item]
    if found:
        return found
    ids = [n["id"] for n in graph["nodes"]]
    found += [f"listed twice: {i}" for i in sorted({i for i in ids if ids.count(i) > 1})]
    seen, above = set(), {i: set() for i in ids}
    for link in graph["links"]:
        pair = link["source"], link["target"]
        unknown = [i for i in pair if i not in above]
        found += [f"link to something not in nodes: {i}" for i in unknown]
        if pair in seen:
            found.append(f"linked twice: {pair[0]} -> {pair[1]}")
        seen.add(pair)
        if link["used"] not in (True, None):
            found.append(f"used must be true or null: {pair[0]} -> {pair[1]}")
        try:
            date.fromisoformat(link.get("listed", "2000-01-01"))
        except (TypeError, ValueError):
            found.append(f"listed must be a date like 2026-05-31: {pair[0]} -> {pair[1]}")
        evidence = link["evidence"] or ""
        if not evidence.startswith("https://") and not (evidence and (repo / evidence).is_file()):
            found.append(f"no evidence for {pair[0]} -> {pair[1]}: {evidence!r}")
        if not unknown:
            above[pair[1]].add(pair[0])
    root = graph["graph"]["root"]
    if root not in above:
        found.append(f"root is not in nodes: {root}")
    found += [f"nothing links to {i}" for i in ids if not above[i] and i != root]
    try:
        TopologicalSorter(above).prepare()
    except CycleError as error:
        found.append("goes in a circle: " + " -> ".join(error.args[1]))
    return found


def with_people(graph, names):
    """A copy with one node per person under the root. They get a share only if weights name them."""
    root = graph["graph"]["root"]
    return {
        **graph,
        "nodes": graph["nodes"] + [{"id": PERSON + n, "name": n, "kind": "person"} for n in names],
        "links": graph["links"]
        + [{"source": root, "target": PERSON + n, "relation": "written by", "used": True} for n in names],
    }


def confirmed(graph):
    """{project: [what it is confirmed to use]}"""
    parts = {}
    for link in graph["links"]:
        if link["used"]:
            parts.setdefault(link["source"], []).append(link["target"])
    return parts


def split_evenly(parts):
    """People are left out: an even split between them would say that every author did the same."""
    return [part for part in parts if not part.startswith(PERSON)]


def score(graph, weights=None, keep=0.5):
    """Shares that add up to 1. Credit starts at the root and flows down the links.

    A weight is the part of a project's credit that belongs to something it is built on; the rest stays with the
    project. A project without weights keeps `keep` and passes the rest down in equal parts. Links whose use is not
    confirmed (`used` is null) get nothing."""
    weights = weights or {}
    parts, above = confirmed(graph), {n["id"]: set() for n in graph["nodes"]}
    for link in graph["links"]:
        above[link["target"]].add(link["source"])
    for source, given in weights.items():
        if source not in above:
            raise ValueError(f"not in the graph: {source}")
        for target, weight in given.items():
            if target not in parts.get(source, ()):
                raise ValueError(f"no confirmed link {source} -> {target}")
            if not (isinstance(weight, (int, float)) and weight >= 0):
                raise ValueError(f"a weight must be a number from 0 to 1: {source} -> {target}")
        if sum(given.values()) > 1 + 1e-9:
            raise ValueError(f"weights add up to more than 1: {source}")
    share = dict.fromkeys(above, 0.0)
    share[graph["graph"]["root"]] = 1.0
    for node in TopologicalSorter(above).static_order():
        even = split_evenly(parts.get(node, ()))
        given = weights.get(node, {t: (1 - keep) / len(even) for t in even})
        for target, weight in given.items():
            share[target] += share[node] * weight
        share[node] *= 1 - sum(given.values())
    return share


def compared(graph, comparisons, keep=0.5):
    """Weights from comparisons such as {"for": app, "a": x, "b": y, "times": 3}: to app, x mattered 3 times as much as y.

    Every part starts with an even share. Comparing some of them only moves credit between the ones compared. When
    comparisons disagree, this takes the ratios that fit them best (least squares on the logarithms)."""
    parts = {source: split_evenly(found) for source, found in confirmed(graph).items()}
    sides = {}
    for c in comparisons:
        whole = isinstance(c, dict) and {"for", "a", "b", "times"} <= c.keys()
        if not whole or not isinstance(c["times"], (int, float)):
            raise ValueError(f"not a comparison: {c}")
        if c["for"] not in list(parts):
            raise ValueError(f"nothing to compare for: {c['for']}")
        for part, other, sign in ((c["a"], c["b"], 1), (c["b"], c["a"], -1)):
            if part not in parts[c["for"]]:
                raise ValueError(f"no confirmed link {c['for']} -> {part}")
            if part == other or not 0 < c["times"] < math.inf:
                raise ValueError(f"not a comparison: {c}")
            sides.setdefault(c["for"], {}).setdefault(part, []).append((other, sign * math.log(c["times"])))
    weights = {}
    for source, near in sides.items():
        even = (1 - keep) / len(parts[source])
        weights[source] = dict.fromkeys(parts[source], even)
        size = dict.fromkeys(near, 0.0)
        for _ in range(100_000):
            moved = 0.0
            for part, others in near.items():
                new = sum(size[other] + gap for other, gap in others) / len(others)
                moved, size[part] = max(moved, abs(new - size[part])), new
            if moved < 1e-12:
                break
        todo = set(near)
        while todo:
            group, edge = set(), {todo.pop()}
            while edge:
                part = edge.pop()
                group.add(part)
                edge |= {other for other, _ in near[part]} - group
            todo -= group
            top = max(size[part] for part in group)
            whole = sum(math.exp(size[part] - top) for part in group)
            for part in group:
                weights[source][part] = even * len(group) * math.exp(size[part] - top) / whole
    return weights


def git_names(repo=REPO):
    log = subprocess.run(
        ["git", "shortlog", "-sn", "--no-merges", "--group=author", "--group=trailer:co-authored-by", "HEAD"],
        cwd=repo, capture_output=True, text=True, encoding="utf-8", check=True,
    )
    return [line.split("\t", 1)[1] for line in log.stdout.splitlines()]


def main():
    sys.stdout.reconfigure(errors="replace")
    try:
        run()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"attribution_graph: {error}")


def run():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("opinions", nargs="?", type=Path, help="JSON: weights, or a list of comparisons")
    parser.add_argument("--people", action="store_true", help="add every commit author and co-author")
    parser.add_argument("--top", type=int, default=15, help="how many shares to print")
    args = parser.parse_args()

    graph = json.loads(GRAPH.read_text(encoding="utf-8"))
    bad = problems(graph)
    if bad:
        sys.exit("\n".join(bad))
    names = git_names() if args.people else []
    graph = with_people(graph, names)
    weights = json.loads(args.opinions.read_text(encoding="utf-8")) if args.opinions else {}
    if isinstance(weights, list):
        weights = compared(graph, weights)
    if not isinstance(weights, dict) or not all(isinstance(given, dict) for given in weights.values()):
        raise ValueError(f"{args.opinions} must hold weights or a list of comparisons")
    share = score(graph, weights)

    waiting = [link for link in graph["links"] if link["used"] is None]
    print(f"{len(graph['nodes'])} nodes, {len(graph['links'])} links, {len(waiting)} waiting for someone to confirm use")
    if names:
        print(f"{len(names)} names in the git history; they share what Odysseus keeps once weights name them")
    label = {n["id"]: n["name"] for n in graph["nodes"]}
    if weights:
        print(f"Using {args.opinions} for: " + ", ".join(label[i] for i in weights))
        print("Any other project keeps half and splits the rest evenly, which says nothing about worth.")
    else:
        print("Each project keeps half and splits the rest evenly, which says nothing about worth.")
    for node in sorted(share, key=lambda i: (-share[i], label[i]))[: args.top]:
        print(f"  {share[node]:7.2%}  {label[node]}")


if __name__ == "__main__":
    main()
