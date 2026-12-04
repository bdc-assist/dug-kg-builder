import pytest

from dug_bot_kg import evaluation as ev


def test_fts_terms_drops_query_syntax():
    assert ev.fts_terms("Crohn's disease") == "Crohn s disease"
    assert ev.fts_terms('COVID-19 (long) | "x" @y') == "COVID 19 long x y"
    assert ev.fts_terms("snake_case") == "snake case"


def test_exact_first_moves_name_or_synonym_matches_up():
    hits = [("A", "Heart attack (myocardial infarction)", []),
            ("B", "myocardial infarction", ["Heart attack", "MI"]),
            ("C", "heart  ATTACK", None)]
    assert ev.exact_first("heart attack", hits) == ["B", "C", "A"]


def test_search_metrics():
    assert ev.rank_of(["x", "y", "z"], {"z", "q"}) == 3
    assert ev.rank_of(["x"], {"q"}) is None
    assert ev.search_metrics([1, 3, None, 12]) == {"queries": 4, "hit@1": 0.25, "hit@10": 0.5,
                                                    "mrr": round((1 + 1 / 3 + 1 / 12) / 4, 4)}


def test_precision_and_ndcg():
    gains = [2, 0, 1, 2]
    assert ev.precision_at_k(gains, 4) == 0.75
    assert ev.precision_at_k(gains, 4, threshold=2) == 0.5
    assert ev.precision_at_k([2], 10) == 0.1  # short lists count missing results as misses
    assert ev.ndcg_at_k([2, 2, 1], [1, 2, 2, 0], 3) == pytest.approx(1.0)
    assert 0 < ev.ndcg_at_k([0, 1, 2], [2, 1, 0], 3) < 1
    assert ev.ndcg_at_k([0], [0, 0], 1) == 0.0


def test_wilson_ci():
    low, high = ev.wilson_ci(120, 150)
    assert low < 0.8 < high and high - low < 0.14
    assert ev.wilson_ci(0, 0) == (0.0, 1.0)
    assert ev.wilson_ci(10, 10)[1] == 1.0


def test_cohen_kappa():
    assert ev.cohen_kappa("aabb", "aabb") == 1.0
    assert ev.cohen_kappa("abab", "aabb") == 0.0
    assert ev.cohen_kappa("aaaa", "aaaa") is None
    with pytest.raises(ValueError):
        ev.cohen_kappa("ab", "a")


def test_sign_test():
    assert ev.sign_test(0, 0) == 1.0
    assert ev.sign_test(10, 0) == round(2 / 2 ** 10, 4)
    assert ev.sign_test(5, 5) == 1.0


def test_allocate_is_proportional_and_exact():
    out = ev.allocate(150, {"Parent": 838, "RECOVER": 733, "BioLINCC": 604, "LungMAP": 1})
    assert sum(out.values()) == 150 and out["Parent"] > out["RECOVER"] > out["BioLINCC"] > out["LungMAP"]
    assert ev.allocate(3, {"a": 1, "b": 1, "c": 1, "d": 1}) == {"a": 1, "b": 1, "c": 1, "d": 0}
    assert ev.allocate(5, {"a": 0}) == {"a": 0}


def test_reservoirs_are_deterministic_and_bounded():
    def run(seed):
        reservoirs = ev.Reservoirs({"x": 5, "y": 2}, seed)
        for i in range(1000):
            reservoirs.offer("x" if i % 3 else "y", i)
            reservoirs.offer("z", i)
        return reservoirs.samples

    first = run(7)
    assert first == run(7) and first != run(8)
    assert len(first["x"]) == 5 and len(first["y"]) == 2 and "z" not in first
    assert all(i % 3 for i in first["x"]) and all(i % 3 == 0 for i in first["y"])


def test_item_id_is_stable_and_opaque():
    assert ev.item_id(1, "edge") == ev.item_id(1, "edge") != ev.item_id(2, "edge")
    assert len(ev.item_id(1, "edge")) == 10
