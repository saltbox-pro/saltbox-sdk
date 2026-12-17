from collections import deque
from collections.abc import Callable, Iterable, Iterator


def iter_bfs[T](roots: Iterable[T], children: Callable[[T], Iterable[T]]) -> Iterator[T]:
    """Visit an ordered forest level by level, preserving sibling order."""
    queue = deque(roots)
    while queue:
        node = queue.popleft()
        yield node
        queue.extend(children(node))


def iter_dfs[T](roots: Iterable[T], children: Callable[[T], Iterable[T]]) -> Iterator[T]:
    """Visit an ordered forest in preorder without recursion."""
    stack = [iter(roots)]
    while stack:
        try:
            node = next(stack[-1])
        except StopIteration:
            stack.pop()
            continue
        yield node
        stack.append(iter(children(node)))
