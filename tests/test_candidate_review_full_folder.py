"""Full-video loading must cross both the old UI and API page boundaries."""

import importlib

import httpx
import pytest


@pytest.mark.parametrize("module_name", [
    "app.ui.tabs.review", "app.ui.legacy_candidate_review",
])
@pytest.mark.parametrize("count", [0, 125])
def test_review_loads_whole_folder_in_one_request(monkeypatch, module_name, count):
    review = importlib.import_module(module_name)
    items = [
        {"candidate_id": f"cand-{i}", "artifact_path": f"/video/{i}.gif"}
        for i in range(count)
    ]
    requests = []

    def get(url, *, params, timeout):
        requests.append(params)
        limit, offset = params["limit"], params["offset"]
        rows = items if limit == 0 else items[offset:offset + limit]
        return httpx.Response(200, json={
            "candidates": rows, "total": count, "offset": offset,
            "status_counts": {"candidate": count},
        })

    monkeypatch.setattr(review.httpx, "get", get)
    monkeypatch.setattr(review, "_candidate_display_path", lambda item: item["artifact_path"])

    gallery, info, page, loaded = review.load_candidate_page(3, folder="/video")

    assert len(requests) == 1
    assert requests[0] == {"limit": 0, "offset": 0, "status": "candidate", "folder": "/video"}
    assert loaded == items
    assert len(gallery) == count
    assert page["value"] == 0
    assert "Page" not in info
    assert f"Showing: {count}" in info
