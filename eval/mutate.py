"""Standard mutation operators over the billing service, one small change per mutant."""

from __future__ import annotations

import ast
import copy
import random
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

# Which requests reach each function.
REACHED_BY = {
    "money.to_cents": ("invoice", "due", "convert"),
    "money.tax_for": ("invoice",),
    "money.minor_units": ("pay",),
    "money.split_evenly": ("split",),
    "customers.get_customer": ("invoice", "month"),
    "customers.discount_percent": ("invoice",),
    "customers.summary": ("summary",),
    "invoices.billing_period": ("month", "invoice"),
    "invoices.month_total": ("month",),
    "invoices.price_lines": ("invoice",),
    "invoices.create_invoice": ("invoice",),
    "invoices.get_invoice": ("due", "pay"),
    "invoices.list_invoices": ("list",),
    "invoices.late_fee": ("due", "pay"),
    "invoices.amount_due": ("due", "pay"),
    "invoices.reconcile": ("reconcile",),
    "payments.PaymentDeclined.__init__": ("pay",),
    "payments.charge_card": ("pay",),
    "payments.pay_invoice": ("pay",),
    "rates.convert": ("convert",),
}


@dataclass(frozen=True)
class Mutant:
    name: str
    function: str  # "module.qualname"
    operator: str
    change: str
    file: str
    source: str  # the whole changed module


_COMPARE = {
    ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt,
    ast.Eq: ast.NotEq, ast.NotEq: ast.Eq, ast.Is: ast.IsNot, ast.IsNot: ast.Is,
}  # fmt: skip
_ARITHMETIC = {
    ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult,
    ast.FloorDiv: ast.Div, ast.Mod: ast.FloorDiv,
}  # fmt: skip
_SQL = (
    ("<> 'void'", "= 'void'"), ("= 'open'", "<> 'open'"), (" DESC", " ASC"),
    ("LEFT JOIN", "JOIN"), (" OR ", " AND "), ("sum(", "max("), ("= 'paid'", "= 'open'"),
)  # fmt: skip


def _variants(node: ast.AST) -> Iterator[tuple[str, ast.AST]]:
    """Every mutation of this one node, as (operator, replacement)."""
    if isinstance(node, ast.Compare) and type(node.ops[0]) in _COMPARE:
        new = copy.deepcopy(node)
        new.ops[0] = _COMPARE[type(node.ops[0])]()
        yield "comparison", new
    if isinstance(node, ast.BinOp) and type(node.op) in _ARITHMETIC:
        new_op = copy.deepcopy(node)
        new_op.op = _ARITHMETIC[type(node.op)]()
        yield "arithmetic", new_op
    if isinstance(node, ast.AugAssign) and type(node.op) in _ARITHMETIC:
        changed = copy.deepcopy(node)
        changed.op = _ARITHMETIC[type(node.op)]()
        yield "arithmetic", changed
    if isinstance(node, ast.BoolOp):
        flipped = copy.deepcopy(node)
        flipped.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
        yield "logic", flipped
    if isinstance(node, ast.If | ast.IfExp):
        negated = copy.deepcopy(node)
        negated.test = ast.UnaryOp(ast.Not(), node.test)
        yield "negated condition", negated
    if isinstance(node, ast.Constant):
        if type(node.value) is bool:
            yield "constant", ast.Constant(not node.value)
        elif type(node.value) is int:
            yield "constant", ast.Constant(node.value + 1)
            if node.value > 1:
                yield "constant", ast.Constant(node.value - 1)
        elif isinstance(node.value, str):
            for old, new_text in _SQL:
                if old in node.value and node.value.upper().count("SELECT") + node.value.count("="):
                    yield "sql", ast.Constant(node.value.replace(old, new_text, 1))
    if isinstance(node, ast.Return) and node.value is not None:
        yield "return None", ast.Return(ast.Constant(None))
    if isinstance(node, ast.Raise):
        yield "removed statement", ast.Pass()
    if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
        yield "removed statement", ast.Pass()
    if isinstance(node, ast.AugAssign):
        yield "removed statement", ast.Pass()
    if isinstance(node, ast.Call) and node.keywords:
        for i, keyword in enumerate(node.keywords):
            if keyword.arg is not None:
                shorter = copy.deepcopy(node)
                del shorter.keywords[i]
                yield f"dropped {keyword.arg}=", shorter


def _functions(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node.name, node
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, ast.FunctionDef):
                    yield f"{node.name}.{item.name}", item


class _Replace(ast.NodeTransformer):
    def __init__(self, target: ast.AST, new: ast.AST) -> None:
        self.target, self.new = target, new

    def visit(self, node: ast.AST) -> Any:
        return self.new if node is self.target else super().visit(node)


def _parts(function: ast.AST) -> Iterator[ast.AST]:
    """The nodes that decide what the function does: not annotations or docstrings."""
    assert isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
    body = function.body[1:] if ast.get_docstring(function) else function.body
    for part in (*function.args.defaults, *function.args.kw_defaults, *body):
        if part is not None:
            yield from ast.walk(part)


def mutants(files: dict[str, str]) -> list[Mutant]:
    """Every mutant of every function in `REACHED_BY`."""
    found: list[Mutant] = []
    for file, source in files.items():
        module = file.rpartition("/")[2].removesuffix(".py")
        for name, function in _functions(ast.parse(source)):
            full = f"{module}.{name}"
            if full not in REACHED_BY:
                continue
            for position, node in enumerate(_parts(function)):
                for number, (operator, new) in enumerate(_variants(node)):
                    tree = ast.parse(source)
                    twin = dict(_functions(tree))[name]
                    target = list(_parts(twin))[position]
                    changed = ast.fix_missing_locations(_Replace(target, new).visit(tree))
                    before, after = _short(node), _short(new)
                    found.append(
                        Mutant(f"{full}#{position}.{number}", full, operator,
                               f"{before} -> {after}", file, ast.unparse(changed) + "\n")
                    )  # fmt: skip
    return found


def _short(node: ast.AST) -> str:
    text = " ".join(ast.unparse(node).split())
    return text if len(text) <= 60 else text[:57] + "..."


def choose(every: list[Mutant], count: int, seed: int) -> list[Mutant]:
    """A sample in which every function is represented."""
    rng = random.Random(seed)
    groups: dict[str, list[Mutant]] = {}
    for one in every:
        groups.setdefault(one.function, []).append(one)
    for group in groups.values():
        rng.shuffle(group)
    chosen: list[Mutant] = []
    while len(chosen) < min(count, len(every)):
        for group in groups.values():
            if group and len(chosen) < count:
                chosen.append(group.pop())
    return sorted(chosen, key=lambda m: every.index(m))
