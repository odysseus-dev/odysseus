"""Regression tests for py/polynomial-redos sinks in the agent preview parsers.

Each pattern had overlapping quantifiers (adjacent `\\s` runs, or a lazy group
that rescanned the rest of the line from every candidate) that backtrack
polynomially when the tail fails. The rewrites keep the same matches for the
text these tools emit. The old patterns took 5-20s on the flood inputs below;
the new ones finish in milliseconds against a 4s budget.
"""

import time

import pytest

from src.browser_observation import compact_browser_observation

_BUDGET_S = 4.0


def _timed(fn, *args):
    start = time.perf_counter()
    result = fn(*args)
    return result, time.perf_counter() - start


# Browser snapshot: bare `generic` container lines are dropped, others kept.

def test_generic_snapshot_lines_are_dropped():
    snapshot = '- generic [ref=e1]:\n  - generic\n-generic:\n- generic button\n- button "Go" [ref=e2]'
    output = compact_browser_observation({'snapshot': snapshot})
    assert output == '- generic button\n- button "Go" [ref=e2]'


def test_generic_filter_whitespace_flood_is_fast():
    (output, dt) = _timed(compact_browser_observation, {'snapshot': '\t' * 120000 + '!'})
    assert dt < _BUDGET_S, f'generic filter took {dt:.2f}s'
    assert output.endswith('!')


# Browser CLI text: status text is split from the post-interaction state.

@pytest.mark.parametrize('label', ['post-click page state', 'page state after failed click'])
def test_post_interaction_state_is_split(label):
    raw = f'Clicked\n\n[{label}]\n{{"snapshot": "- link \\"A\\" [ref=e3]"}}'
    assert compact_browser_observation(raw) == 'Clicked\n\n- link "A" [ref=e3]'


@pytest.mark.parametrize('opener', ['\n\n[post-', '\n\n[page state after failed '])
def test_post_interaction_split_flood_is_fast(opener):
    (_, dt) = _timed(compact_browser_observation, 'x' + opener * 15000)
    assert dt < _BUDGET_S, f'post-interaction split took {dt:.2f}s'


# Task rows: `N. name (id) <dash> detail`, where the name may contain parentheses.


# Skill inventory: `- name (category): summary` under a status heading.


# Email search: the plain-text "no results" message.

# Google rate-limit interstitial.
