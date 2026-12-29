"""Behavioral requirements shared by the host, offline replay and local workbench."""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest

from app.services.agent_memory.ranking import Candidate, Episode, recall


def example(source, index, score=0.5):
    clip = np.zeros(768, dtype=np.float32)
    clip[index] = 1
    motion = np.full(22, index, dtype=np.float32)
    return Candidate(f"{source}-{index}", source, score, clip, motion)


def history():
    return [Episode(example(f"source-{i}", k), label)
            for i in range(4) for k, label in enumerate(("dislike", "neutral", "favorite"))]


def test_suggestions_explain_and_preserve_the_original():
    query = [example("new", 0, .53), example("new", 1, .52), example("new", 2, .51)]
    ranked = recall(query, history()).suggestions()
    assert [s.candidate_id for s in ranked] == ["new-2", "new-1", "new-0"]
    assert [s.original_rank for s in ranked] == [3, 2, 1]
    assert [s.score for s in ranked] == [.51, .52, .53]
    assert all(abs(s.delta) <= .06 for s in ranked)
    for s in ranked:
        assert s.delta == pytest.approx(.06 * np.tanh(sum(s.signals.values()) / .35))
    assert ranked[0].evidence and ranked[0].delta > 0 > ranked[-1].delta
    assert ranked[0].evidence[0].rating in {"dislike", "favorite"}
    assert len({e.source for e in ranked[0].evidence}) == len(ranked[0].evidence)
    assert [q.score for q in query] == [.53, .52, .51]


def test_missing_damaged_or_insufficient_examples_preserve_even_ties():
    items = [example("new", 1), example("new", 0)]
    damaged = [replace(c, clip=np.full(768, np.nan), dynamics=np.zeros(21)) for c in items]
    for query, events in ((items, []), (items, history()[:6]), (damaged, history()),
                          (items, [replace(e, rating="neutral") for e in history()])):
        result = recall(query, events).suggestions()
        assert [r.candidate_id for r in result] == [q.candidate_id for q in query]
        assert all(r.delta == 0 and not r.evidence and not r.channels for r in result)


def test_no_label_leakage_across_source_id_same_group_or_shared_candidate():
    items = [example("new", 1), example("new", 0)]
    poison = [Episode(example("new", 0), "favorite"),
              Episode(replace(example("other", 1), group="new"), "dislike"),
              Episode(replace(example("other", 0), candidate_id="new-1"), "like")]
    assert recall(items, history() + poison).suggestions() == recall(items, history()).suggestions()


def test_ignore_unknown_rating_and_exclude_unscored_evidence():
    items = [example("new", 1), example("new", 0)]
    for rating in ("skip", "quality_reject", "unknown"):
        assert not recall(items, [replace(x, rating=rating) for x in history()]).suggestions()[0].channels
    bad = [replace(c, score=None) for c in items]
    assert all(r.delta == 0 and r.score is None for r in recall(bad, history()).suggestions())


def test_reject_mixed_film_query_and_duplicate_history():
    with pytest.raises(ValueError):
        recall([example("a", 0), example("b", 0)], history())
    with pytest.raises(ValueError):
        recall([example("a", 0)], history() * 2)


def test_preserve_top3_keeps_order_and_allows_other_moves():
    query = [replace(example("a", i), candidate_id=str(j)) for j, i in enumerate((0, 1, 2, 0, 2))]
    ranking = recall(query, history())
    locked = ranking.suggestions(preserve_top3=True)
    assert [r.candidate_id for r in locked] == ["0", "1", "2", "4", "3"]
    assert ranking.suggestions()[0].candidate_id == "2"
