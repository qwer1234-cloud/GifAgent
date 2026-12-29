"""Score blind rank comparisons without depending on the session store or publisher."""
from collections.abc import Iterable, Mapping
import math
import sqlite3
from typing import Any, TypedDict

PROTOCOL = "qwen_favorite_rank_v1"


class RankingVerdict(TypedDict):
    discounted_net: float
    top3_wins: dict[str, int]


def ranking_verdict(
    pairs: Iterable[Mapping[str, Any]], votes: Iterable[sqlite3.Row | Mapping[str, str]], depth: int,
) -> RankingVerdict:
    by_id = {v["pair_id"]: v["choice"] for v in votes}
    net = 0.0
    top3 = {"A": 0, "B": 0}
    for pair in pairs:
        choice = by_id[pair["id"]]
        if choice not in ("left", "right"):
            continue
        a_won = (choice == "left") != pair["flip"]
        net += (-1 if a_won else 1) / math.log2(1 + pair["rank"])
        if pair["rank"] <= 3:
            top3["A" if a_won else "B"] += 1
    maximum = sum(1 / math.log2(1 + r) for r in range(1, depth + 1))
    return {"discounted_net": net / maximum if maximum else 0, "top3_wins": top3}
