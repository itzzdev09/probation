"""What code may touch while it runs in shadow. Anything not listed is refused.

This is the static half of default-deny. `effects/guard.py` enforces the rest at run
time, for calls that can't be resolved from the source.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable

# Adapters record and replay these.
CONTROLLED = frozenset(
    {"httpx", "psycopg", "psycopg_pool", "time", "datetime", "random", "secrets", "uuid"}
)

# No effect outside the process, or only ones the runtime guard refuses.
_SAFE_STDLIB = frozenset(
    """
    abc array ast base64 bisect builtins calendar cmath codecs collections concurrent contextlib
    contextvars copy csv dataclasses decimal difflib email enum errno fnmatch fractions
    functools graphlib gzip hashlib heapq hmac html importlib inspect io ipaddress itertools
    json keyword linecache locale logging lzma math mimetypes numbers operator pathlib pickle
    platform posixpath pprint queue quopri re reprlib shlex statistics string stringprep struct sys
    textwrap threading timeit tokenize tomllib traceback types typing unicodedata warnings
    weakref xml zlib zoneinfo bz2 binascii ntpath token opcode dis symtable stat asyncio
    __future__
    """.split()
)
_SAFE_PACKAGES = frozenset(
    """
    pydantic pydantic_core pydantic_settings fastapi starlette typing_extensions annotated_types
    attr attrs numpy dateutil pytz tzdata orjson msgspec jinja2 markupsafe babel
    sortedcontainers more_itertools toolz structlog idna packaging slugify yaml jwt bs4 markdown
    humanize isodate
    """.split()
)
_SAFE_PARTS = {
    "os": frozenset(
        """
    path environ getenv getpid fspath sep linesep name cpu_count urandom getcwd PathLike listdir
    scandir stat walk fsencode fsdecode curdir pardir extsep altsep get_terminal_size
    SEEK_SET SEEK_CUR SEEK_END
    """.split()
    ),
    "http": frozenset({"HTTPStatus", "HTTPMethod", "cookies", "cookiejar"}),
    "urllib": frozenset({"parse", "error"}),
}
_EFFECT_PARTS = {
    "asyncio": frozenset(
        {
            "open_connection",
            "start_server",
            "create_subprocess_exec",
            "create_subprocess_shell",
            "open_unix_connection",
            "start_unix_server",
            "run",
        }
    ),
    "concurrent": frozenset({"futures.ProcessPoolExecutor", "futures.process"}),
    "locale": frozenset({"setlocale"}),
    "numpy": frozenset({"random"}),  # its global generator would advance for live calls too
    "sys": frozenset(
        """
        stdout.write stderr.write stdout.buffer stderr.buffer stdin path modules settrace setprofile
        setrecursionlimit setswitchinterval addaudithook excepthook displayhook monitoring
        """.split()
    ),
}
_HOW = {
    "smtplib": "sends email", "subprocess": "starts processes", "socket": "opens sockets",
    "sqlite3": "writes to a database", "shutil": "changes files", "tempfile": "creates files",
    "multiprocessing": "starts processes", "ftplib": "transfers files", "signal": "sends signals",
}  # fmt: skip

MUTATORS = frozenset(
    """
    append appendleft add update setdefault pop popitem popleft clear extend extendleft insert
    remove discard sort reverse move_to_end subtract
    """.split()
)

# Snapshots and comparison call these themselves, or they run at unpredictable times.
UNSAFE_METHODS = frozenset(
    """
    __new__ __del__ __eq__ __hash__ __deepcopy__ __copy__ __reduce__ __reduce_ex__ __getstate__
    __setstate__ __getattr__ __getattribute__ __setattr__ __delattr__ __init_subclass__
    __class_getitem__ __set_name__ __getnewargs__ __getnewargs_ex__
    """.split()
)


class Rules:
    def __init__(self, allow: Iterable[str] = ()) -> None:
        self.allow = frozenset(allow)

    def refuses(self, dotted: str) -> str | None:
        """Why shadow code may not use `dotted` (such as `smtplib.SMTP`), or None."""
        top, _, rest = dotted.partition(".")
        part = rest.partition(".")[0]
        parts = {top, dotted, f"{top}.{part}"}
        if parts & self.allow or top in CONTROLLED:
            return None
        if top in _SAFE_PARTS:
            return None if not rest or part in _SAFE_PARTS[top] else f"uses {top}.{part}"
        if top in _EFFECT_PARTS:
            bad = any(rest == p or rest.startswith(p + ".") for p in _EFFECT_PARTS[top])
            return f"uses {dotted}" if bad else None
        if top in _SAFE_STDLIB or top in _SAFE_PACKAGES:
            return None
        if top in sys.stdlib_module_names:
            how = _HOW.get(top)
            return f"uses {top}, which {how}" if how else f"uses {top}, which has no adapter"
        return f"uses {top}, which has no adapter and is not on the safe list"
