import numpy as np
import pytest

from app.services.favorite_rank_math import order_candidates, percentiles, rank_components


def test_consensus_outranks_repeated_perfect_matches_from_one_source():
    vectors = np.array([[1, 0, 0], [0, 1, 0]], dtype=np.float32)
    references = np.array(
        [
            [-1, 0, 0],
            [1, 0, 0],
            [1, 0, 0],
            [1, 0, 0],
            [0, 0.8, 0.6],
            [0, 0.8, -0.6],
            [0, -1, 0],
        ],
        dtype=np.float32,
    )
    source_ids = ["a", "a", "a", "a", "b", "c", "d"]
    inputs = ([10, 10], vectors, references, source_ids)
    original_vectors = vectors.copy()
    original_references = references.copy()

    order, preference, base_pct, preference_pct, blended = rank_components(*inputs)

    assert order == [1, 0]
    assert preference == np.array([[0, 0, 1], [0, 0.8, 0.8]], dtype=np.float32).mean(axis=1).tolist()
    assert base_pct == [0.5, 0.5]
    assert preference_pct == [0.0, 1.0]
    assert blended == pytest.approx([0.35, 0.65])
    assert order_candidates(*inputs) == (order, preference)
    np.testing.assert_array_equal(vectors, original_vectors)
    np.testing.assert_array_equal(references, original_references)


def test_tied_percentiles_blend_in_input_order_and_rank_stably():
    base = [3, 3, 1, 2]
    vectors = np.array(
        [[0.6, 0.8], [0.6, -0.8], [0.8, 0.6], [0.8, -0.6]], dtype=np.float32
    )
    references = np.array([[1, 0], [1, 0], [1, 0]], dtype=np.float32)

    result = rank_components(base, vectors, references, ["a", "b", "c"])
    order, preference, base_pct, preference_pct, blended = result

    assert all(type(component) is list for component in result)
    assert all(type(index) is int for index in order)
    assert all(type(score) is float for component in result[1:] for score in component)
    assert order == [0, 1, 3, 2]
    assert preference == pytest.approx([0.6, 0.6, 0.8, 0.8])
    assert base_pct == [5 / 6, 5 / 6, 0, 1 / 3]
    assert preference_pct == [1 / 6, 1 / 6, 5 / 6, 5 / 6]
    assert blended == pytest.approx([19 / 30, 19 / 30, 1 / 4, 29 / 60])


def test_percentiles_for_singleton_and_empty_input():
    np.testing.assert_array_equal(percentiles([42]), [0.0])
    assert percentiles([]).tolist() == []


def test_aligned_empty_candidates_return_empty_lists():
    vectors = np.empty((0, 3), dtype=np.float32)
    references = np.eye(3, dtype=np.float32)
    inputs = ([], vectors, references, ["a", "b", "c"])

    assert rank_components(*inputs) == ([], [], [], [], [])
    assert order_candidates(*inputs) == ([], [])


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"base_scores": [1, 2]}, "one score per candidate"),
        ({"base_scores": [[1]]}, "base_scores must be a 1-D"),
        ({"base_scores": [np.nan]}, "base_scores must contain only finite"),
        ({"vectors": [1, 0, 0]}, "vectors must be a 2-D"),
        ({"vectors": [[1, 0]]}, "same positive embedding dimension"),
        ({"vectors": [[1, np.inf, 0]]}, "vectors must contain only finite"),
        ({"references": [[1, 0, np.nan]]}, "references must contain only finite"),
        ({"source_ids": ["a", "b"]}, "one source ID per reference"),
        ({"source_ids": ["a", "b", "c", "d"]}, "one source ID per reference"),
        ({"source_ids": ["a", "a", "b"]}, "three independent favorite sources"),
    ],
)
def test_rejects_malformed_ranking_inputs(overrides, error):
    inputs = {
        "base_scores": [1],
        "vectors": np.array([[1, 0, 0]], dtype=np.float32),
        "references": np.eye(3, dtype=np.float32),
        "source_ids": ["a", "b", "c"],
    }
    inputs.update(overrides)

    with pytest.raises(ValueError, match=error):
        rank_components(**inputs)
