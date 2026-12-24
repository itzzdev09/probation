"""Which functions go on probation, which don't, and the reasons given."""

from __future__ import annotations

import re
from typing import Any

import pytest

from probation.errors import ProbationError
from probation.loader import fingerprint
from probation.plan import Config
from probation.source import changed_lines, parse_module

from .conftest import Project


def reasons(plan: Any, name: str) -> str:
    return "; ".join(next(c.reasons for c in plan.changes if c.id.endswith(":" + name)))


def supported(plan: Any) -> list[str]:
    return [c.id.partition(":")[2] for c in plan.on_probation]


def test_comments_docstrings_and_formatting_are_not_changes(project: Project) -> None:
    project.commit(
        app='''
        def f(a, b):
            """Old words."""
            return a + b
        '''
    )
    project.commit(
        app='''
        # a comment
        def f(
            a,
            b,
        ):
            """New words."""
            return (a
                    + b)  # why
        '''
    )
    assert project.plan().changes == []


def test_changed_new_and_removed_functions(project: Project) -> None:
    project.commit(
        app="""
        def same(): return 1
        def changed(): return 1
        def removed(): return 1
        class C:
            def m(self): return 1
        """
    )
    project.commit(
        app="""
        def same(): return 1
        def changed(): return 2
        def added(): return 1
        class C:
            def m(self): return 2
        """
    )
    plan = project.plan()
    assert supported(plan) == ["changed", "C.m"]
    assert plan.new_functions == ["app:added"]
    assert plan.removed_functions == ["app:removed"]


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("def f():\n    yield 1", "def f():\n    yield 2", "generator"),
        ("def f(): return 1", "async def f(): return 1", "sync and async"),
        ("def f(a): return a", "def f(a, b=1): return a", "new parameter b"),
        ("def f(a, b): return a", "def f(b, a): return a", "differently"),
        ("def f(a, b): return a", "def f(a): return a", "no longer takes b"),
        ("def f(a): return a", "def f(a=1): return a", "no longer requires a"),
        (
            "import functools\n@functools.cache\ndef f(a): return a",
            "import functools\n@functools.cache\ndef f(a): return -a",
            "cached",
        ),
        ("K = 1\ndef f(): return K", "K = 2\ndef f(): return +K", "reads app.K, which also"),
        ("N = 0\ndef f():\n    global N\n    N = 1", "N = 0\ndef f():\n    global N\n    N = 2",
         "changes the global N"),
        ("D = {}\ndef f(a): D[a] = 1", "D = {}\ndef f(a): D[a] = 2", "module-level object D"),
        ("D = []\ndef f(a): D.append(1)", "D = []\ndef f(a): D.append(2)", "module-level object D"),
        ("def g(): return 1\ndef f(): return g()", "def f(): return 1", "g, which no longer"),
        ("import smtplib\ndef f(): smtplib.SMTP('a')", "import smtplib\ndef f(): smtplib.SMTP('b')",
         "smtplib, which sends email"),
        ("import stripe\ndef f(): stripe.pay(1)", "import stripe\ndef f(): stripe.pay(2)",
         "stripe, which has no adapter and is not on the safe list"),
        ("def f(p): open(p, 'w')", "def f(p): open(p, 'a')", "opens a file for writing"),
        ("import os\ndef f(p): os.remove(p)", "import os\ndef f(p): return os.remove(p)",
         "os.remove"),
    ],
)  # fmt: skip
def test_unsupported_changes_say_why(project: Project, old: str, new: str, reason: str) -> None:
    project.commit(app=old)
    project.commit(app=new)
    plan = project.plan()
    assert supported(plan) == []
    assert reason in reasons(plan, "f")


@pytest.mark.parametrize(
    ("body", "found"),
    [
        ("d = D; d[a] = X", "changes the module-level object D"),
        ("d = D['x']; e = d.rows; e.append(X)", "changes the module-level object D"),
        ("for row in D.values(): row.append(X)", "changes the module-level object D"),
        ("D.get(a).append(X)", "changes the module-level object D"),
        ("if (d := D.get(a)): d.n = X", "changes the module-level object D"),
        ("d = D; d = dict(d); d[a] = X", "may change the module-level object D"),
        ("d = dict(D); d[a] = X", None),
        ("d = D.copy(); d[a] = X", None),
        ("d = {}; d[a] = D, X", None),
        ("a[1] = D[a] + X", None),
    ],
)
def test_changing_a_shared_object_through_a_local_name(
    project: Project, body: str, found: str | None
) -> None:
    """A shadow run would change it for live calls too."""
    code = f"D = {{}}\ndef f(a):\n    {body}\n"
    project.commit(app=code.replace("X", "1"))
    project.commit(app=code.replace("X", "2"))
    (change,) = project.plan().changes
    assert change.reasons == ([found] if found else [])


def test_removed_method_makes_the_old_version_unsupported(project: Project) -> None:
    project.commit(
        app="""
        class C:
            def _rate(self): return 2
            def price(self, n): return n * self._rate()
        """
    )
    project.commit(
        app="""
        class C:
            def price(self, n): return n * 2
        """
    )
    assert "self._rate, which no longer exists" in reasons(project.plan(), "C.price")


def test_effects_are_found_through_helpers_and_modules(project: Project) -> None:
    project.commit(
        shop____init__="",
        shop__mail="import smtplib\ndef send(to): smtplib.SMTP(to)\n",
        shop__cart="from .mail import send\ndef buy(n):\n    send('x')\n    return n\n",
    )
    project.commit(
        shop__cart="from .mail import send\ndef buy(n):\n    send('x')\n    return n + 0\n"
    )
    assert reasons(project.plan(), "buy").startswith("calls shop.mail:send, which uses smtplib")


def test_fingerprints_do_not_depend_on_the_python_version() -> None:
    """A bundle may be built in CI with one version and run with another."""
    source = """
@route("/x", tags=[])
async def f[T](a: int, /, *b, c: str | None = None, **d) -> dict[str, T]:
    'Words.'
    global count
    async with lock as held, other():
        try:
            x = {**a, "k": [i async for i in b if i not in (1, -2.5, 3j, True, None, ..., b"z")]}
        except* (KeyError, OSError) as e:
            raise ValueError(f"{e!r:>{c}} {a=} {{}} {a.b[1:, ::2]:%Y}") from None
        else:
            await g(*b, k=lambda q=1, *, r: (yield q))
    match d:
        case {"a": [1, *rest], **more} if (n := len(rest)) > 1: return n
        case None | Point(x=0) | "s": del rest[0], more.x
    while a < 1 <= 2 and not c or b: a += 1 if c else ~a @ 2; continue
    return
"""
    (function,) = parse_module("m", "m.py", source).functions.values()
    assert fingerprint(function) == "7bdec97ce847d7ea"


MAILER = """
import smtplib
class Mailer:
    def __init__(self): self.smtp = smtplib.SMTP()
    def deliver(self, to): self.smtp.sendmail("me", to, "hi")
def open_mailer(): return Mailer()
def tell(to): return open_mailer().deliver(to)
"""


@pytest.mark.parametrize(
    ("code", "why"),
    [
        ("def f(n): return Xtell(n)",
         "calls app:Mailer.__init__ (through app:tell, app:open_mailer), which uses smtplib"),
        ("def f(n): return Xn.deliver(1)", "may call app:Mailer.deliver, which uses smtplib"),
        ("class Mine(Mailer):\n    def deliver(self, n): return Xsuper().deliver(n)",
         "calls app:Mailer.deliver, which uses smtplib"),
        ("class Mine(smtplib.SMTP):\n    def deliver(self, n): return Xsuper().sendmail(n)",
         "uses smtplib"),
        ("class Mine:\n    def __enter__(self): self.log = open('log', 'w')\n"
         "    def __exit__(self, *_): self.log.close()\n"
         "def f(n):\n    with Mine(): return Xn",
         "calls app:Mine.__enter__, which opens a file for writing"),
    ],
)  # fmt: skip
def test_reasons_show_the_chain_of_calls(project: Project, code: str, why: str) -> None:
    project.commit(app=MAILER + code.replace("X", ""))
    project.commit(app=MAILER + code.replace("X", "None or "))
    (change,) = project.plan().changes
    assert change.reasons[0].startswith(why)


def test_special_methods_are_not_guessed_by_name(project: Project) -> None:
    """Every class has an `__init__`. Those of unrelated classes say nothing about this one."""
    code = (
        MAILER
        + """
class Declined(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code
def rebuild(error, cls): cls.__init__(error, error.args[0])
"""
    )
    project.commit(app=code)
    project.commit(app=code.replace("= code", "= code or None").replace("args[0]", "args[-1]"))
    assert supported(project.plan()) == ["Declined.__init__", "rebuild"]


@pytest.mark.parametrize(
    "definition",
    [
        "Session = Annotated[SMTP, Depends(connect)]",
        "type Session = Annotated[SMTP | None, 'mail']",
        "Session: TypeAlias = 'Optional[SMTP]'",
        "class Session(SMTP): pass",
        "Inner = SMTP\nSession = Optional[Inner]",
    ],
)
def test_types_behind_an_alias(project: Project, definition: str) -> None:
    """FastAPI applications name their dependencies like this."""
    code = f"""
from smtplib import SMTP
from typing import Annotated, Optional, TypeAlias
{definition}
def plain(session: Session, to): return session.sendmail("me", to, "hi")
def direct(session: Annotated[SMTP, "x"], to): return session.sendmail("me", to, "hi")
def other(session: Unknown, to): return session.sendmail("me", to, "hi")
"""
    project.commit(app=code)
    project.commit(app=code.replace('"hi"', '"hello"'))
    plan = project.plan()
    if "class" not in definition:
        assert "uses smtplib" in reasons(plan, "plain")
    assert "uses smtplib" in reasons(plan, "direct")
    assert "other" in supported(plan)


def test_a_file_that_cannot_be_read_is_named(project: Project) -> None:
    code = "from .broken import helper\ndef f(): return helper()\n"
    project.commit(shop____init__="", shop__broken="def helper(:", shop__cart=code)
    project.commit(shop__cart=code.replace("helper()", "helper() or 1"))
    plan = project.plan()
    assert plan.unparsed == ["shop/broken.py"]
    assert reasons(plan, "f") == (
        "uses shop.broken.helper, which is not in the files that could be read"
    )


def test_every_definition_of_a_name_is_compared(project: Project) -> None:
    code = """
        from functools import singledispatch
        class Cart:
            @property
            def total(self): return self._total
            @total.setter
            def total(self, value): self._total = value
        @singledispatch
        def show(x): return "?"
        @show.register
        def _(x: int): return "int"
        @show.register
        def _(x: str): return "str"
        """
    project.commit(app=code)
    project.commit(app=code.replace("return self._total", "return 0").replace('"int"', '"n"'))
    plan = project.plan()
    assert [c.id for c in plan.changes] == ["app:Cart.total", "app:_"]
    assert reasons(plan, "Cart.total") == "is defined more than once under this name"


def test_functions_inside_blocks_of_a_module(project: Project) -> None:
    code = """
        import contextlib, sys
        for _ in range(1):
            def in_for(): return 1
        while True:
            def in_while(): return 1
            break
        match sys.platform:
            case "none": pass
            case _:
                def in_match(): return 1
        try:
            pass
        except* ValueError: pass
        else:
            def in_try(): return 1
        with contextlib.suppress(ImportError):
            import shutil
            def in_with(): return shutil.rmtree
        """
    project.commit(app=code)
    project.commit(app=code.replace("return 1", "return 2").replace("return sh", "return 0 or sh"))
    plan = project.plan()
    assert supported(plan) == ["in_for", "in_while", "in_match", "in_try"]
    assert reasons(plan, "in_with").startswith("uses shutil")
    assert plan.values == []


def test_statements_outside_functions_are_named(project: Project) -> None:
    code = """
        '''Old words.'''
        from typing import TYPE_CHECKING
        import logging
        def f(): return 1
        logging.basicConfig(level=10)
        """
    project.commit(app=code, other=code)
    imports = "import logging\n        if TYPE_CHECKING:\n            import decimal"
    project.commit(
        app=code.replace("level=10", "level=20"),
        other=code.replace("Old", "New").replace("import logging", imports),
    )
    assert project.plan().values == ["app:<module>"]


@pytest.mark.parametrize(
    ("old", "new", "count"),
    [
        ("if x: a()\nelse: b()", "if x:\n a()\n b()", 2),
        ("for i in x: a()\nelse: b()", "for i in x:\n a()\n b()", 2),
        ("try: a()\nexcept E: b()\nelse: c()", "try: a()\nexcept E: b()\nfinally: c()", 2),
        ("if x: return 1\nelse: return 2", "if x: return 2\nelse: return 1", 4),
        ("match x:\n case 1: a()\n case 2: b()", "match x:\n case 1:\n  a()\n  b()", 2),
        ("if x: a()\nif y: b()", "if x:\n a()\n b()", 2),
        ("if x: a()\nif y:\n if z:\n  b()", "if x:\n a()\n if z:\n  b()", 5),
        ("if x:\n a()\n b()", "if not x:\n a()\n b()", 2),
        ("if x: a()\nelse: b()", "if x:\n  a()  # one\nelse:\n  b()", 0),
    ],
)
def test_moving_a_statement_to_another_block_is_a_change(old: str, new: str, count: int) -> None:
    def parsed(body: str) -> Any:
        text = "def f(x):\n" + "".join(f"    {line}\n" for line in body.splitlines())
        return parse_module("m", "m.py", text).functions["f"].node

    removed, added = changed_lines(parsed(old), parsed(new))
    assert len(removed) + len(added) == count


@pytest.mark.parametrize(
    ("start", "encoding"), [("\ufeff", "utf-8"), ("# coding: latin-1\n", "latin-1")]
)
def test_files_are_decoded_as_python_decodes_them(
    project: Project, start: str, encoding: str
) -> None:
    for word in ("été", "hiver"):
        text = f"{start}def f(): return {word!r}\r\n"
        (project.root / "app.py").write_bytes(text.encode(encoding))
        project.commit()
    (change,) = project.plan().on_probation
    assert "'été'" in change.old_module.source
    assert "\r" not in change.old_module.source


def test_files_that_no_import_can_name(project: Project) -> None:
    code = "def f(): return 1\n"
    project.commit(**{"billing-api__app": code, "billing-api__same": code, "shop__a": code})
    project.commit(**{"billing-api__app": code + "\n", "shop__a": code.replace("1", "2")})
    plan = project.plan()
    assert supported(plan) == ["f"]
    assert plan.unnamed == ["billing-api/app.py"]


@pytest.mark.parametrize(
    ("source", "found"),
    [
        ((), ["app", "tools.build"]),  # `src` and the top of the repository
        ((".",), ["src.app", "tools.build"]),
        (("./src/",), ["app"]),
        (("src", "."), ["app", "tools.build"]),
    ],
)
def test_source_folders(project: Project, source: tuple[str, ...], found: list[str]) -> None:
    project.commit(src__app="def f(): return 1", tools__build="def f(): return 1")
    project.commit(src__app="def f(): return 2", tools__build="def f(): return 2")
    changes = project.plan(config=Config(source=source)).changes
    assert [c.id.partition(":")[0] for c in changes] == found


@pytest.mark.parametrize(
    ("settings", "problem"),
    [
        ('source = "src"', "source must be a list of strings"),
        ('sources = ["src"]', "unknown [tool.probation] settings: sources"),
        ("source = [", "can't read"),
    ],
)
def test_mistakes_in_the_settings_are_reported(
    project: Project, settings: str, problem: str
) -> None:
    (project.root / "pyproject.toml").write_text(f"[tool.probation]\n{settings}\n")
    project.commit(src__app="def f(): return 1")
    project.commit(src__app="def f(): return 2")
    with pytest.raises(ProbationError, match=re.escape(problem)):
        project.plan()


def test_commits_that_cannot_be_compared(project: Project) -> None:
    project.commit(app="def f(): return 1")
    with pytest.raises(ProbationError, match="there is no commit origin/main"):
        project.plan("origin/main")
    project.git("checkout", "-q", "--orphan", "other")
    project.commit(app="def f(): return 2")
    with pytest.raises(ProbationError, match="fetch the whole history"):
        project.plan("main")


def test_only_database_migrations_are_left_out(project: Project) -> None:
    files = ("shop__migrations__recipes", "shop__migrations__0001_initial",
             "migrations__versions__abc", "shop__alembic__versions__abc")  # fmt: skip
    project.commit(**dict.fromkeys(files, "def f(): return 1"))
    project.commit(**dict.fromkeys(files, "def f(): return 2"))
    assert [c.path for c in project.plan().changes] == ["shop/migrations/recipes.py"]


def test_background_tasks_are_not_calls(project: Project) -> None:
    code = """
        import smtplib
        from fastapi import BackgroundTasks

        def email(to):
            smtplib.SMTP("mail").sendmail("me", to, "hi")

        def later(tasks: BackgroundTasks, to):
            tasks.add_task(email, to)
            return 1

        def now(tasks: list, to):
            tasks.add_task(email, to)
            return 1
        """
    project.commit(app=code)
    project.commit(app=code.replace("return 1", "return 2"))
    plan = project.plan()
    assert list(plan.groups.values()) == [["app:later"]]
    assert [c.id for c in plan.unsupported] == ["app:now"]


def test_changed_constant_is_found_through_an_unchanged_helper(project: Project) -> None:
    project.commit(
        app="""
        RATE = 2
        def helper(n): return n * RATE
        def price(n): return helper(n)
        """
    )
    project.commit(
        app="""
        RATE = 3
        def helper(n): return n * RATE
        def price(n): return helper(n) + 0
        """
    )
    plan = project.plan()
    assert "reads app.RATE through app:helper" in reasons(plan, "price")
    assert plan.values == ["app:RATE"]


def test_functions_that_can_reach_each_other_form_one_group(project: Project) -> None:
    old = """
        def a(): return middle()
        def middle(): return b()
        def b(): return 1
        def alone(): return 1
        class Shop:
            def total(self): return self.tax() + 1
            def tax(self): return 1
        """
    project.commit(app=old)
    project.commit(
        app=old.replace("def a(): return middle()", "def a(): return 0 + middle()")
        .replace("def b(): return 1", "def b(): return 2")
        .replace("def alone(): return 1", "def alone(): return 2")
        .replace("self.tax() + 1", "1 + self.tax()")
        .replace("def tax(self): return 1", "def tax(self): return 2")
    )
    groups = sorted(project.plan().groups.values())
    assert groups == [["app:Shop.tax", "app:Shop.total"], ["app:a", "app:b"], ["app:alone"]]


def test_callers_of_an_unsupported_function_are_unsupported(project: Project) -> None:
    project.commit(app="def a(): return b()\ndef b(x=1): return x\n")
    project.commit(app="def a(): return 0 + b()\ndef b(x=1, y=2): return x\n")
    plan = project.plan()
    assert "calls app:b, which can't go on probation" in reasons(plan, "a")


def test_cache_above_a_changed_function(project: Project) -> None:
    text = """
        import functools
        @functools.lru_cache
        def cached(n): return inner(n)
        def inner(n): return n
        """
    project.commit(app=text)
    project.commit(app=text.replace("def inner(n): return n", "def inner(n): return n + 1"))
    assert "called by app:cached, which caches" in reasons(project.plan(), "inner")


def test_group_identity_follows_the_code(project: Project) -> None:
    project.commit(app="def f(): return 1")
    project.commit(app="def f(): return 2")
    first = set(project.plan().groups)
    project.commit(app="def f(): return 2  # a comment")
    assert set(project.plan("HEAD~2").groups) == first
    project.commit(app="def f(): return 3")
    assert set(project.plan("HEAD~3").groups) != first


def test_only_ai_uses_commit_markers(project: Project) -> None:
    text = "def a():\n    return 1\n\ndef b():\n    return 1\n\ndef c():\n    return 1\n"
    base = project.commit(app=text)
    text = text.replace("def a():\n    return 1", "def a():\n    return 2")
    project.commit("tweak\n\nCo-Authored-By: Claude <noreply@anthropic.com>", app=text)
    text = text.replace("def b():\n    return 1", "def b():\n    return 2")
    project.commit("by a person", app=text)
    text = text.replace("def c():\n    return 1", "def c():\n    return 2")
    project.commit("bump", author="renovate[bot] <bot@example.com>", app=text)
    plan = project.plan(base, only_ai=True)
    assert supported(plan) == ["a", "c"]
    assert plan.skipped == ["app:b"]


def test_unpromoted_version_is_carried_to_the_next_release(project: Project) -> None:
    from probation.bundle import Bundle

    project.commit(app="def f(): return 1\ndef g(): return 1\n")
    project.commit(app="def f(): return 2\ndef g(): return 1\n")
    bundle = Bundle.from_plan(project.plan())
    project.commit(app="def f(): return 2\ndef g(): return 5\n")
    assert supported(project.plan()) == ["g"]  # f would go live unproven
    plan = project.plan(older=bundle.unfinished([]))
    assert supported(plan) == ["f", "g"]
    assert plan.carried == ["app:f"]
    assert set(bundle.groups) <= set(plan.groups)  # same code, so its evidence continues
    assert supported(project.plan(older=bundle.unfinished(bundle.groups))) == ["g"]
