"""Only synthetic, source-disjoint optimization replays. No file-backed personal input."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import json
import sqlite3

import pytest

from app.services.agent_memory.ranking import Episode, recall
from scripts.preference_replay import data, metrics, replay
from scripts.preference_replay.__main__ import run


@pytest.fixture(scope="module")
def experiment():
    return replay.evaluate(data.demo())


def test_strict_history_removes_all_aliases_unfinished_groups_and_equal_times(experiment):
    rows, refits = experiment
    assert len(rows) == 8 and len(refits) == 19
    assert rows[1]["group"] == rows[2]["group"] == 2
    # The last touch of alias 3 coincides with group 5's first vote. Alias 2 ended much earlier.
    assert rows[1]["completed"] == rows[5]["opened"]
    assert 2 not in rows[5]["eligible_groups"] and 2 in rows[6]["eligible_groups"]
    for r in rows:
        allowed = [q for q in rows if q["group"] != r["group"] and q["completed"] < r["opened"]]
        assert sorted({q["group"] for q in allowed}) == r["eligible_groups"]
        assert sum(q["size"] for q in allowed) == r["history_rows"]
        assert all(sorted(order) == list(range(r["size"])) for order in r["orders"].values())
        assert all(r["orders"][arm][:3] == r["orders"]["score"][:3] for arm in replay.CHANNELS)
        donors = [s for s in refits if s["film"] == r["film"]]
        assert [s["donor"] for s in donors] == r["eligible_groups"]
        for s in donors:
            assert s["history_rows"] == sum(q["size"] for q in allowed if q["group"] != s["donor"])


def test_unavailable_labels_do_not_change_predictions_or_recomputed_history(experiment):
    original, refits = experiment
    # Only labels outside target group 5's training window change, including target and alias 2.
    affected = {2, 5, 6, 7}
    altered = [replace(c, label="favorite") if int(c.item.origin) in affected else c for c in data.demo()]
    rows, changed = replay.evaluate(altered)
    assert rows[5]["labels"] != original[5]["labels"]
    assert rows[5]["orders"] == original[5]["orders"]
    assert [s for s in changed if s["film"] == 6] == [s for s in refits if s["film"] == 6]


def test_channel_mask_matches_real_text_only_recall_and_no_history_keeps_original(experiment):
    rows, _ = experiment
    assert rows[0]["active"] == 0
    assert rows[0]["orders"]["score"] == rows[0]["orders"]["memory"]
    assert rows[-1]["active_by_arm"]["motion"] == rows[-1]["active_by_arm"]["edit"] == 0
    assert rows[-1]["orders"]["memory"] == rows[-1]["orders"]["text"]
    for target, row in zip(replay.targets(data.demo()), rows, strict=True):
        query = [replace(target.rows[i].item, dynamics=None) for i in row["orders"]["score"]]
        history = [Episode(replace(c.item, dynamics=None), c.label) for c in target.history]
        direct = recall(query, history).suggestions(preserve_top3=True)
        assert [s.candidate_id for s in direct] == [
            target.rows[i].item.candidate_id for i in row["orders"]["text"]]
    assert rows[-2]["missing"]["score"] == 1
    assert all(rows[-2]["orders"][arm][-1] == 12 for arm in replay.CHANNELS)


@pytest.mark.parametrize("problem", ["duplicate", "alias", "empty_id", "clock", "interval", "group", "label"])
def test_bad_input_does_not_silently_change_the_evaluation_population(problem):
    rows = data.demo()
    c = rows[0]
    if problem == "duplicate":
        rows.append(c)
    elif problem == "alias":
        rows[0] = replace(c, item=replace(c.item, group="another"))
    elif problem == "empty_id":
        rows[0] = replace(c, item=replace(c.item, candidate_id=""))
    elif problem == "clock":
        rows[0] = replace(c, last_us=c.first_us-1)
    elif problem == "interval":
        rows[0] = replace(c, end_us=c.start_us)
    elif problem == "group":
        rows[0] = replace(c, item=replace(c.item, group=None))
    else:
        rows[0] = replace(c, label="skip")
    with pytest.raises(ValueError):
        replay.targets(rows)


def test_counts_distinguish_an_identity_swap_a_lost_hit_and_alias_coverage():
    common = dict(size=4, durations_us=[1,2,3,4],
                  orders={"chronological":[0,1,2,3], "score":[0,1,2,3], "other":[1,0,2,3]})
    rows = [
        dict(common, film=1, group=1, labels=["favorite", "favorite", "like", "neutral"]),
        dict(common, film=2, group=1, labels=["like", "favorite", "like", "neutral"]),
        dict(common, film=3, group=2, labels=["favorite", "like", "dislike", "neutral"]),
        dict(common, film=4, group=3, labels=["neutral"]*4),
    ]
    tally = metrics.compare(rows, "other", "top1")
    f, l = tally["favorite"], tally["like"]
    assert (f["net"],f["in"],f["out"],f["exits_same_count"]) == (0,2,2,1)
    assert (f["films"],f["groups"],f["film_gained"],f["film_lost"]) == (2,1,1,1)
    assert (f["groups_up"],f["groups_down"],l["in"],l["out"]) == (1,1,1,1)
    assert tally["positive"]["clips"] == 3
    assert metrics.compare(rows,"other","top10")["seats"] == 16
    first = metrics.first_hits(rows,"other",{"favorite","like"})
    assert first["films"] == 3 and first["absent_films"] == 1 and first["mean_rank"] == 1
    no_hit = metrics.first_hits(rows[-1:],"other",{"favorite"})
    assert no_hit["mean_rank"] is None and no_hit["mean_seconds"] is None


def test_time_budget_stops_at_first_overflow_and_duration_templates_match_each_slot(experiment):
    row = dict(orders={"score":[0,1,2,3]}, durations_us=[30_000_000,30_000_000,3,1])
    assert metrics.prefix(row,"score","seconds60") == [0,1]
    row["durations_us"][1] -= 1
    assert metrics.prefix(row,"score","seconds60") == [0,1]  # Never skip the over-budget clip.
    for r in experiment[0]:
        for arm in replay.CHANNELS:
            for template, selector in ((arm,"score"),("score",arm)):
                alternate = metrics.matched(r, template, selector)
                assert sorted(alternate) == list(range(r["size"]))
                assert [r["durations_us"][i] for i in alternate] == [
                    r["durations_us"][i] for i in r["orders"][template]]


def test_joint_withdrawal_matches_independent_full_replay_and_never_loses_unchanged_targets(experiment):
    rows, refits = experiment
    result = metrics.withdrawals(rows, refits)
    for record in result["groups"]:
        donor = record["group"]
        reduced, _ = replay.evaluate([c for c in data.demo() if int(c.item.origin) != donor])
        assert len(reduced) == record["remaining_films"] == len([r for r in rows if r["group"] != donor])
        for arm in replay.CHANNELS:
            for k in metrics.BUDGETS:
                for label in metrics.TARGETS:
                    expected = metrics.compare(reduced, arm, k)[label]
                    observed = record["joint"][arm][k][label]
                    assert observed == {field:expected[field] for field in observed}
                    # The removed source's own targets never consume that donor.
                    full = metrics.compare(rows, arm, k)[label]["net"]
                    assert observed["net"] == (record["target_only"][arm][k][label]["net"]
                                               + record["history_only"][arm][k][label]["net"] - full)
    assert result["groups"][-1]["affected_targets"] == []
    with pytest.raises(ValueError):
        metrics.withdrawals(rows, refits[1:])


def test_snapshot_inputs_are_verified_before_db_use_and_sqlite_is_memory_only(tmp_path, monkeypatch):
    (tmp_path/"snapshot.json").write_bytes(b"not an approved snapshot")
    with pytest.raises(ValueError, match="digest"):
        data.load(tmp_path)
    example = tmp_path/"replay.sqlite3"
    example.write_bytes(b"synthetic")
    monkeypatch.setitem(data.PINS,example.name,sha256(b"synthetic").hexdigest())
    (tmp_path/"replay.sqlite3-wal").touch()
    with pytest.raises(ValueError, match="inactive"):
        data._read(tmp_path,example.name)
    original = sqlite3.connect(":memory:")
    original.execute("CREATE TABLE t(x)")
    copy = data._memory_db(original.serialize())
    try:
        assert not copy.execute("PRAGMA database_list").fetchone()[2]
        with pytest.raises(sqlite3.OperationalError):
            copy.execute("INSERT INTO t VALUES(1)")
    finally:
        copy.close()
        original.close()


def test_output_is_anonymous_exclusive_reproducible_and_detects_tampering(tmp_path):
    dest = tmp_path/"proof"
    run(None, dest, check=False, quiet=True)
    evidence = {p.name:p.read_bytes() for p in dest.iterdir()}
    assert set(evidence) == {"orders.json", "summary.json", "refits.json", "movements.json",
                             "withdrawals.json", "manifest.json", "report.md"}
    assert not any(b"fixture-" in d or str(tmp_path).encode() in d for d in evidence.values())
    manifest = json.loads(evidence["manifest.json"])
    assert manifest["dataset"] == "demo" and not manifest["inputs"]
    assert all(sha256(evidence[k]).hexdigest()==v for k,v in manifest["outputs_sha256"].items())
    run(None, dest, check=True, quiet=True)
    with pytest.raises(ValueError):
        run(None, dest, check=False, quiet=True)
    assert {p.name:p.read_bytes() for p in dest.iterdir()} == evidence
    (dest/"orders.json").write_bytes(b"[]")
    with pytest.raises(ValueError, match="disagrees"):
        run(None, dest, check=True, quiet=True)
    assert (dest/"orders.json").read_bytes()==b"[]"
