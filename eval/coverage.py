"""How many changes in real projects could go on probation? python -m eval.coverage

Takes the last commits of five open-source projects and plans each one as if it were a
release. The code is only read, never run. That makes the shares upper bounds: a function
whose arguments have no type annotations can look harmless here and still turn out to use
a database when it runs. It would then stay on the old version, and `status` says why.

Use the newest Python: an older one can't read all of these projects.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any, NamedTuple

from probation.gitio import Repo
from probation.plan import Config, make_plan

from .harness import JOBS, run_all, save


class Project(NamedTuple):
    """Chosen before the first run: three FastAPI services, a Pyramid service, a library."""

    repository: str
    commit: str
    source: str  # where its packages are
    about: str


PROJECTS = (
    Project(
        "fastapi/full-stack-fastapi-template",
        "7578e890e346fad139e34ce8900fd6b72ef7ccb1",
        "backend",
        "FastAPI, SQLModel",
    ),
    Project(
        "mealie-recipes/mealie",
        "e5d804e4c64d06436fc95ff38436a9ba76a2ee31",
        ".",
        "FastAPI, SQLAlchemy",
    ),
    Project(
        "Netflix/dispatch", "dd2837e82a0bf5565b1b4b4b91ea30b7262d4061", "src", "FastAPI, SQLAlchemy"
    ),
    Project(
        "pypi/warehouse", "7dc151045aed016c70239bed93aee5b565e17406", ".", "Pyramid, SQLAlchemy"
    ),
    Project("encode/httpx", "e347fb5e93b91f7cf63a575f595f33db8d90fe20", ".", "a library"),
)
CAUSES = (
    ("uses SQLAlchemy, which has no adapter", r"uses (sqlalchemy|sqlmodel)"),
    ("needs a name that is gone, often an import", r"no longer exists"),
    ("reads a constant or class that changed too", r"which also changed"),
    ("takes other parameters than before", r"parameter|no longer (requires|takes)"),
    ("is a generator", r"is a generator"),
    ("has other decorators than before", r"decorators"),
    ("uses a cache", r"cache"),
    ("is defined twice, like a property with a setter", r"more than once"),
    ("uses another library, or files or processes", r"uses |opens a file"),
    ("something else", r""),
)


def fetch(project: Project, cache: Path) -> tuple[Path, str]:
    root = cache / project.repository.replace("/", "_")

    def git(*args: str) -> str:
        done = subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    if not root.exists():
        root.mkdir(parents=True)
        git("init", "-q")
        git("remote", "add", "origin", f"https://github.com/{project.repository}")
        git("fetch", "-q", "--depth", "2000", "--filter=blob:limit=300k",
            "origin", project.commit)  # fmt: skip
        git("update-ref", "refs/heads/measured", "FETCH_HEAD")
    return root, git("rev-parse", "measured")


def plan_commit(job: tuple[Path, str, str]) -> dict[str, Any]:
    root, commit, source = job
    plan = make_plan(Repo(root), f"{commit}~1", commit, config=Config(source=(source,)))
    return {
        "unread": len(plan.unparsed),
        "accepted": [c.id for c in plan.on_probation],
        "refused": [c.reasons[0] for c in plan.unsupported],
    }


def cause(reason: str) -> str:
    return next(name for name, pattern in CAUSES if re.search(pattern, reason))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commits", type=int, default=100)
    parser.add_argument("--jobs", type=int, default=JOBS)
    parser.add_argument("--cache", type=Path, help="keep the clones in this directory")
    args = parser.parse_args()
    results = []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        for project in PROJECTS:
            root, head = fetch(project, args.cache or Path(folder))
            command = ["git", "rev-list", "--no-merges", f"-n{args.commits}", head, "--", "*.py"]
            commits = subprocess.run(command, cwd=root, capture_output=True, text=True).stdout
            jobs = [(root, commit, project.source) for commit in commits.split()]
            plans = run_all(plan_commit, jobs, args.jobs)
            causes = Counter(cause(reason) for plan in plans for reason in plan["refused"])
            accepted = [name for plan in plans for name in plan["accepted"]]
            row = project._asdict() | {
                "commit": head,
                "commits": len(plans),
                "changed": len(accepted) + causes.total(),
                "accepted": len(accepted),
                "causes": dict(causes.most_common()),
                "unread_files": max((plan["unread"] for plan in plans), default=0),
            }
            print(f"{project.repository:38} {row['accepted']:4} of {row['changed']:4}  {causes}")
            results.append(row)
    print("saved", save("coverage", results))


if __name__ == "__main__":
    main()
