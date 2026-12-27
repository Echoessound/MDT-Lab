"""Exact assignment of distinct families to trigger and visible-history quotas."""

from collections import defaultdict
from fractions import Fraction


Cell = tuple[str, str]


def _valid_cell(cell):
    return (isinstance(cell, tuple) and len(cell) == 2
            and all(isinstance(label, str) and label.strip() for label in cell))


class FamilyAssignments:
    """Count and index family-to-cell maps, with no permutation of slots in a cell.

    Ranks are zero-based in lexicographic order of the sorted (family, cell) pairs.
    Every assignment has the same number of pairs, so for a given family the
    branches in order are its eligible cells, followed by leaving it unselected.
    Individual cutoffs do not enter these counts.
    """

    def __init__(self, options: dict[str, set[Cell]], quotas: dict[Cell, int]):
        if (not isinstance(quotas, dict)
                or any(not _valid_cell(key) or type(n) is not int or n < 0 for key, n in quotas.items())):
            raise ValueError("分层配额必须为非负整数，分层由两个非空字符串组成。")
        if (not isinstance(options, dict)
                or any(not isinstance(family, str) or not family.strip() or not isinstance(cells, set)
                       or not all(map(_valid_cell, cells)) for family, cells in options.items())):
            raise ValueError("须逐病例族给出可选分层集合。")
        self._families = sorted(options)
        self._cells = sorted(cell for cell, n in quotas.items() if n)
        self._target = tuple(quotas[c] for c in self._cells)
        self._allowed = [tuple(i for i, c in enumerate(self._cells) if c in options[f]) for f in self._families]

        # suffix[i][q] counts ways for families i onward to fill the vector q.
        # Each layer has at most product(quota + 1) states. Incrementing one
        # coordinate per family gives no extra weight to a cell with many slots.
        n = len(self._families)
        self._suffix = [{} for _ in range(n + 1)]
        total = sum(self._target)
        if total > sum(bool(cells) for cells in self._allowed):
            return
        self._suffix[n] = {(0,) * len(self._target): 1}
        for i in reversed(range(n)):
            layer = defaultdict(int)
            for state, ways in self._suffix[i + 1].items():
                if sum(state) + i >= total:  # Earlier families can still fill the deficit.
                    layer[state] += ways
                for j in self._allowed[i]:
                    if state[j] < self._target[j]:
                        larger = state[:j] + (state[j] + 1,) + state[j + 1:]
                        layer[larger] += ways
            self._suffix[i] = layer

    @property
    def count(self) -> int:
        return self._suffix[0].get(self._target, 0)

    def _branches(self, i, need):
        """Yield choices with at least one completion, in rank order."""
        tail = self._suffix[i + 1]
        for j in self._allowed[i]:
            if need[j]:
                less = need[:j] + (need[j] - 1,) + need[j + 1:]
                if ways := tail.get(less):
                    yield self._cells[j], less, ways
        if ways := tail.get(need):
            yield None, need, ways

    def unrank(self, rank: int) -> dict[str, Cell]:
        if type(rank) is not int or not 0 <= rank < self.count:
            raise ValueError("分配序号必须为从零开始且小于可行分配总数的整数。")
        assignment = {}
        need = self._target
        for i, family in enumerate(self._families):
            for cell, remaining, ways in self._branches(i, need):
                if rank < ways:
                    if cell is not None:
                        assignment[family] = cell
                    need = remaining
                    break
                rank -= ways
        return assignment

    def inclusion_counts(self) -> dict[str, int]:
        """For each family, count all assignments in which it is selected."""
        counts = dict.fromkeys(self._families, 0)
        if not self.count:
            return counts
        prefixes = {self._target: 1}
        for i, family in enumerate(self._families):
            following = defaultdict(int)
            for need, prefixes_here in prefixes.items():
                for cell, remaining, completions in self._branches(i, need):
                    following[remaining] += prefixes_here
                    if cell is not None:
                        counts[family] += prefixes_here * completions
            prefixes = following
        return counts


class InfeasibleFamilyBalance(ValueError):
    """The fixed quotas are incompatible with equal family inclusion."""


def _transport(allowed, supply, demands):
    """Integer bipartite flow. Each family supplies the same number of units.

    Cells are visited in demand order, families in the caller's order. A
    reverse edge can displace a previous assignment from a saturated cell.
    """
    source, sink = object(), object()
    capacity = defaultdict(dict)

    def edge(u, v, amount):
        capacity[u][v] = amount
        capacity[v][u] = 0

    for family, choices in allowed.items():
        edge(source, family, supply)
        for cell in demands:
            if cell in choices:
                edge(family, cell, supply)
    for cell, demand in demands.items():
        edge(cell, sink, demand)
    remaining = sum(demands.values())
    while remaining:
        previous = {source: None}
        queue = [source]
        for u in queue:
            if sink in previous:
                break
            for v, weight in capacity[u].items():
                if weight and v not in previous:
                    previous[v] = u
                    queue.append(v)
        if sink not in previous:
            raise InfeasibleFamilyBalance("配额不允许所有候选族等概率入选。")
        path, v = [], sink
        while v is not source:
            u = previous[v]
            path.append((u, v))
            v = u
        amount = min(capacity[u][v] for u, v in path)
        for u, v in path:
            capacity[u][v] -= amount
            capacity[v][u] += amount
        remaining -= amount
    return {f: {c: capacity[c][f] for c in demands if capacity[c].get(f)} for f in allowed}


class EqualFamilyAssignments:
    """Realize equal first-order family inclusion while keeping every cell quota.

    Write sample size / population as a/b in lowest terms. A feasible flow
    uses each family a times, and each cell b times its quota. Add an unselected
    column so each row sums to b. At each step the positive support contains
    a full assignment by Hall's condition (divide remaining counts by the
    remaining rounds). Subtracting it preserves the invariant for the next
    round. A uniform round therefore includes each family exactly a/b of the time.
    """

    def __init__(self, options, quotas):
        if (not options or not isinstance(options, dict) or not isinstance(quotas, dict)
                or any(not _valid_cell(c) or type(q) is not int or q < 0 for c, q in quotas.items())
                or any(not isinstance(f, str) or not f.strip() or not isinstance(choices, set)
                       or not all(map(_valid_cell, choices)) for f, choices in options.items())):
            raise ValueError("等概率抽样的病例族或配额格式无效。")
        k, n = sum(quotas.values()), len(options)
        if not 0 < k <= n:
            raise ValueError("等概率抽样规模无效。")
        rate = Fraction(k, n)
        self._uses, self.count = rate.numerator, rate.denominator
        self._options = {f: frozenset(options[f]) for f in sorted(options)}
        self._quotas = {c: q for c, q in sorted(quotas.items()) if q}
        # Feasibility only. The planning path never generates an assigned roster.
        self._flow(self._options)

    def _flow(self, order):
        return _transport({f: self._options[f] for f in order}, self._uses,
                          {c: q * self.count for c, q in self._quotas.items()})

    def inclusion_counts(self):
        return dict.fromkeys(self._options, self._uses)

    def unrank(self, rank, *, order=None):
        if type(rank) is not int or not 0 <= rank < self.count:
            raise ValueError("等概率分配轮次越界。")
        order = list(self._options if order is None else order)
        if len(order) != len(self._options) or set(order) != self._options.keys():
            raise ValueError("病例族顺序有遗漏或重复。")
        weights = self._flow(order)
        demands = self._quotas.copy()
        demands[None] = len(order) - sum(demands.values())
        for row in weights.values():
            row[None] = self.count - self._uses
        for _ in range(rank + 1):
            support = {f: {c for c, weight in row.items() if weight} for f, row in weights.items()}
            match = _transport(support, 1, demands)
            selected = {}
            for family, row in match.items():
                cell, = row
                weights[family][cell] -= 1
                if cell is not None:
                    selected[family] = cell
        return selected
