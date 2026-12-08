import random
import time

import pytest

from kexp import ordering as o


def test_parse_date_precisions():
    assert o.parse_date("1985") == (1985, None, None, "year")
    assert o.parse_date("1985-03") == (1985, 3, None, "month")
    assert o.parse_date("1985-03-07") == (1985, 3, 7, "day")
    assert o.parse_date("1985-03-07T10:00:00Z") == (1985, 3, 7, "day")


@pytest.mark.parametrize("bad", [None, "", "0000", "0000-00-00", "garbage", "999", "2101", "1985-13", 1985])
def test_parse_date_rejects_garbage(bad):
    assert o.parse_date(bad) == (None, None, None, None)


def test_date_info_honours_coarser_precision():
    info = o.date_info("1985-01-01", precision="year", source="spotify_album")
    assert info == {"date": "1985", "precision": "year", "source": "spotify_album"}
    info = o.date_info("1985-04-02", precision="month", source="x")
    assert info["date"] == "1985-04" and info["precision"] == "month"


def test_date_info_ignores_finer_precision_than_string():
    info = o.date_info("1985", precision="day", source="x")
    assert info["date"] == "1985" and info["precision"] == "year"
    info = o.date_info("1985-06-09", source="kexp")
    assert info == {"date": "1985-06-09", "precision": "day", "source": "kexp"}


def test_date_info_unknown():
    assert o.date_info("nope", source="s") == {"date": None, "precision": None, "source": "s"}


def test_unknown_dates_sort_last():
    a = {"artist": "A", "name": "a"}
    known = o.sort_key(a, o.date_info("2024-05-01", source="s"))
    unknown = o.sort_key(a, o.date_info(None, source="s"))
    assert known < unknown
    assert unknown[0] == 9999


def test_sort_key_orders_by_date_then_artist_then_name():
    def k(artist, name, date):
        return o.sort_key({"artist": artist, "name": name}, o.date_info(date, source="s"))
    assert k("B", "x", "1990") < k("A", "x", "1990-02")  # year-only (month 0) first
    assert k("A", "y", "1990-02") < k("B", "a", "1990-02")
    assert k("A", "a", "1990-02") < k("A", "B", "1990-02")


def _merge_expected(current, new):
    """Stable sorted merge where ties land after existing equal keys."""
    out = list(current)
    for key, uri in sorted(new, key=lambda t: t[0]):
        idx = next((i for i, (k, _) in enumerate(out) if k > key), len(out))
        out.insert(idx, (key, uri))
    return out


def _run(current, new):
    cur_keys = [k for k, _ in current]
    cur_uris = [u for _, u in current]
    ops = o.plan_insertions(cur_keys, new)
    return ops, o.apply_insertions(cur_uris, ops)


def test_plan_insertions_empty_playlist():
    new = [((2,), "b"), ((1,), "a"), ((3,), "c")]
    ops, res = _run([], new)
    assert res == ["a", "b", "c"]
    assert all(op["position"] == 0 for op in ops)


def test_plan_insertions_nothing_new():
    assert o.plan_insertions([(1,), (2,)], []) == []


def test_plan_insertions_end_of_list_and_ties_after_equal():
    current = [((1,), "c1"), ((2,), "c2"), ((2,), "c2b"), ((5,), "c5")]
    new = [((2,), "n2"), ((9,), "n9")]
    ops, res = _run(current, new)
    assert res == ["c1", "c2", "c2b", "n2", "c5", "n9"]
    assert [op["position"] for op in ops] == [4, 3]  # descending


def test_plan_insertions_several_positions_matches_merge():
    current = [((i * 10,), f"c{i}") for i in range(10)]
    new = [((15,), "a"), ((5,), "b"), ((95,), "c"), ((15,), "d"), ((-1,), "e"), ((50,), "f")]
    _ops, res = _run(current, new)
    expected = [u for _, u in _merge_expected(current, new)]
    assert res == expected


def test_plan_insertions_batches_over_100_at_one_position():
    current = [((1,), "first"), ((1000,), "last")]
    new = [((100 + i,), f"n{i:03d}") for i in range(250)]
    ops, res = _run(current, new)
    assert [len(op["uris"]) for op in ops] == [50, 100, 100]  # last chunk applied first
    assert {op["position"] for op in ops} == {1}
    assert res == ["first"] + [f"n{i:03d}" for i in range(250)] + ["last"]


def test_plan_insertions_random_equals_merge():
    rng = random.Random(7)
    for _ in range(50):
        current = sorted(((rng.randint(0, 20),) for _ in range(rng.randint(0, 30))))
        current = [(k, f"c{i}") for i, k in enumerate(current)]
        new = [((rng.randint(0, 20),), f"n{i}") for i in range(rng.randint(0, 40))]
        _ops, res = _run(current, new)
        assert sorted(res) == sorted([u for _, u in current] + [u for _, u in new])
        keys = {u: k for k, u in current + new}
        assert [keys[u] for u in res] == sorted(keys[u] for u in res)
        # existing items keep their order; ties put new after existing equal keys
        pos = {u: i for i, u in enumerate(res)}
        for k1, u1 in current:
            for k2, u2 in new:
                if k1 == k2:
                    assert pos[u1] < pos[u2]


def test_apply_moves_worked_example():
    # move 2 items starting at index 1 ("b","c") before index 4 ("e")
    moves = [{"range_start": 1, "insert_before": 4, "range_length": 2}]
    assert o.apply_moves(list("abcdef"), moves) == list("adbcef")
    # move one item backwards: "e" (index 4) before index 1
    assert o.apply_moves(list("abcdef"), [{"range_start": 4, "insert_before": 1, "range_length": 1}]) == list("aebcdf")


def _check(cur, des):
    moves = o.plan_moves(cur, des)
    assert o.apply_moves(cur, moves) == des
    return moves


def test_plan_moves_random_permutations_property():
    rng = random.Random(1234)
    for i in range(200):
        n = rng.randint(0, 60)
        if i % 3 == 0:
            des = [f"u{rng.randint(0, max(1, n // 3))}" for _ in range(n)]  # duplicates
        else:
            des = [f"u{j}" for j in range(n)]
        cur = list(des)
        rng.shuffle(cur)
        moves = _check(cur, des)
        # bound: moved items <= n - LIS
        slots, used, seq = {}, {}, []
        for d, u in enumerate(des):
            slots.setdefault(u, []).append(d)
        for u in cur:
            used[u] = used.get(u, 0) + 1
            seq.append(slots[u][used[u] - 1])
        lis = len(o._lis_indices(seq))
        assert sum(m["range_length"] for m in moves) <= n - lis


def test_plan_moves_already_sorted():
    des = [f"u{i}" for i in range(20)]
    assert o.plan_moves(list(des), des) == []
    assert o.plan_moves([], []) == []


def test_plan_moves_one_displaced_item():
    des = [f"u{i}" for i in range(10)]
    cur = list(des)
    cur.insert(7, cur.pop(2))
    moves = _check(cur, des)
    assert len(moves) == 1 and moves[0]["range_length"] == 1


def test_plan_moves_contiguous_block_is_one_move():
    des = [f"u{i}" for i in range(20)]
    cur = des[:3] + des[8:] + des[3:8]  # block u3..u7 displaced to the end
    moves = _check(cur, des)
    assert len(moves) == 1
    assert moves[0]["range_length"] == 5


def test_plan_moves_rejects_non_permutations():
    with pytest.raises(ValueError):
        o.plan_moves(["a", "b"], ["a", "c"])
    with pytest.raises(ValueError):
        o.plan_moves(["a"], ["a", "b"])
    with pytest.raises(ValueError):
        o.plan_moves(["a", "a"], ["a", "b"])


def test_plan_moves_5000_items_is_fast():
    rng = random.Random(99)
    des = [f"u{i}" for i in range(5000)]
    cur = list(des)
    for _ in range(50):  # mostly sorted with some displaced items
        i, j = rng.randrange(5000), rng.randrange(5000)
        cur.insert(j, cur.pop(i))
    t = time.perf_counter()
    moves = o.plan_moves(cur, des)
    assert time.perf_counter() - t < 2.0
    assert o.apply_moves(cur, moves) == des
