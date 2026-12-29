import numpy as np
import json

from app.quality_lab.favorite_ranking import batch_verdict, order_candidates, percentiles, publish_batch, ranking_verdict
from app.quality_lab.lighthouse_store import LighthouseStore


def test_source_duplicates_do_not_dominate_similarity_and_base_ties_are_equal():
    assert np.array_equal(percentiles([1, 1, 2]), [0.25, 0.25, 1])
    vectors = np.eye(2)
    bank = np.array([[1, 0]] * 8 + [[0, 1], [0, 1]])
    order, scores = order_candidates([1, 1], vectors, bank, ["same"] * 8 + ["two", "three"])
    assert order == [1, 0]
    assert np.allclose(scores, [1/3, 2/3])


def test_swapped_two_ranks_reward_the_winner_at_the_higher_rank():
    pairs = [{"id": "one", "rank": 1, "flip": True}, {"id": "two", "rank": 2, "flip": False}]
    votes = [{"pair_id": key, "choice": "left"} for key in ("one", "two")]
    verdict = ranking_verdict(pairs, votes, 3)
    assert verdict["top3_wins"] == {"A": 1, "B": 1}
    assert 0 < verdict["discounted_net"] < 1
    assert ranking_verdict([], [], 0)["discounted_net"] == 0


def test_frozen_session_replays_real_rank_and_keeps_votes_on_republish(tmp_path):
    video = tmp_path / "test.mp4"
    video.write_bytes(b"test source fingerprint")
    folder = tmp_path / "0"
    folder.mkdir()
    vecs = tmp_path / "vectors"
    vecs.mkdir()
    favorites = [{"id": str(i), "source": str(i)} for i in range(3)]
    for r in favorites:
        np.save(vecs / (r["id"] + ".npy"), [1., 0.])
    for i, vec in enumerate(([1., 0.], [0., 1.], [0.8, 0.6])):
        np.save(vecs / f"v0-{i}.npy", vec)
    (tmp_path / "favorites.json").write_text(json.dumps(favorites))
    (tmp_path / "sample.json").write_text(json.dumps({"paths": [str(video)]}))
    (folder / "source.json").write_text(json.dumps([str(video), [video.stat().st_size, video.stat().st_mtime_ns]]))
    wins = [dict(start_s=i, end_s=i+1, score=0.8) for i in range(3)]
    (folder / "windows.json").write_text(json.dumps({"times": list(range(48)), "windows": wins}))
    publish_batch(tmp_path)
    store = LighthouseStore(tmp_path / "lab")
    sid = store.list_sessions()[0]["id"]
    assert (store.root / sid).is_dir()
    state = store.get_session(sid, "action")
    assert (state["mode"], state["pair"]["rank"], state["sampling"]["unchanged"]) == ("rank", 2, 1)
    assert "net" not in batch_verdict(store, sid)
    store.vote(sid, "rank", state["pair"]["id"], "tie")
    publish_batch(tmp_path)
    state = store.get_session(sid, "rank")
    assert len(store.list_sessions()) == 1 and state["pair"]["rank"] == 3
    completed = store.vote(sid, "rank", state["pair"]["id"], "neither")
    assert completed["summary"]["discounted_net"] == 0
    assert batch_verdict(store, sid)["trial"] is False
