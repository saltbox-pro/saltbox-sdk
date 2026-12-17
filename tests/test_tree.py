from saltbox_sdk.utilities.tree import iter_bfs, iter_dfs


def test_ordered_forest():
    children = {1: [3, 4], 2: [5], 3: [6, 7]}
    assert list(iter_bfs(iter([1, 2]), lambda node: iter(children.get(node, [])))) == [1, 2, 3, 4, 5, 6, 7]
    assert list(iter_dfs(iter([1, 2]), lambda node: iter(children.get(node, [])))) == [1, 3, 6, 7, 4, 2, 5]


def test_deep_and_empty_trees():
    for walk in (iter_bfs, iter_dfs):
        assert not list(walk([], lambda _: []))
        assert list(walk([0], lambda n: [n + 1] if n < 2000 else [])) == list(range(2001))
