"""Kernel-level backstop for shadow threads (Linux only).

Audit hooks and Python-level patches can't see a C library writing to a socket
that is already open. On Linux a thread can give up the ability to make those
system calls at all: seccomp filters apply to the calling thread and to any
thread it starts, and they can't be removed. Shadow worker threads install one
before running any shadow code, so a missed effect fails with EPERM instead of
reaching the outside world.

The filter allows writes to file descriptors 1 and 2 only, and opening files only
for reading.
"""

from __future__ import annotations

import ctypes
import errno
import platform
import struct
import sys

_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2
_RET_ALLOW = 0x7FFF0000
_RET_ERRNO = 0x00050000 | errno.EPERM
_LD_ABS, _JEQ, _JGE, _JSET, _RET = 0x20, 0x15, 0x35, 0x45, 0x06
_O_WRITING = 0o1 | 0o2 | 0o100 | 0o1000  # O_WRONLY O_RDWR O_CREAT O_TRUNC

# Audit architecture id, then the syscalls that can carry data out of the process
# or change the machine. Those in _WRITE_* are allowed on stdout and stderr.
_X86_64 = 0xC000003E
_AARCH64 = 0xC00000B7
_DENY = {
    # connect sendto sendmsg bind listen sendmmsg sendfile splice tee vmsplice pwritev pwritev2
    # copy_file_range fork vfork execve execveat kill
    # truncate ftruncate rename renameat renameat2 mkdir mkdirat rmdir link linkat unlink unlinkat
    # symlink symlinkat chmod fchmod fchmodat chown creat openat2 io_uring_setup io_uring_enter
    _X86_64: (
        42, 44, 46, 49, 50, 307, 40, 275, 276, 278, 296, 328, 326, 57, 58, 59, 322, 62,
        76, 77, 82, 264, 316, 83, 258, 84, 86, 265, 87, 263, 88, 266, 90, 91, 268, 92, 85,
        437, 425, 426,
    ),
    _AARCH64: (
        203, 206, 211, 200, 201, 269, 71, 76, 77, 75, 70, 287, 285, 221, 281, 129,
        45, 46, 38, 276, 34, 37, 35, 36, 52, 53, 437, 425, 426,
    ),
}  # fmt: skip
_WRITES = {_X86_64: (1, 20, 18), _AARCH64: (64, 66, 68)}  # write, writev, pwrite64
_OPENS = {_X86_64: ((2, 24), (257, 32)), _AARCH64: ((56, 32),)}  # open/openat, offset of flags


def _arch() -> int | None:
    machine = platform.machine().lower()
    return {"x86_64": _X86_64, "amd64": _X86_64, "aarch64": _AARCH64}.get(machine)


def available() -> bool:
    return sys.platform == "linux" and sys.maxsize > 2**32 and _arch() is not None


class _Program(ctypes.Structure):
    _fields_ = (("len", ctypes.c_ushort), ("filter", ctypes.c_void_p))


def _build(arch: int) -> bytes:
    def op(code: int, k: int, jt: int = 0, jf: int = 0) -> bytes:
        return struct.pack("HBBI", code, jt, jf, k)

    deny, writes = _DENY[arch], _WRITES[arch]
    program = [
        op(_LD_ABS, 4),  # seccomp_data.arch
        op(_JEQ, arch, 1, 0),
        op(_RET, _RET_ERRNO),  # a foreign ABI could bypass the numbers below
        op(_LD_ABS, 0),  # seccomp_data.nr
    ]
    if arch == _X86_64:
        program += [op(_JGE, 0x40000000, 0, 1), op(_RET, _RET_ERRNO)]  # x32 ABI
    for number in deny:
        program += [op(_JEQ, number, 0, 1), op(_RET, _RET_ERRNO)]
    for number in writes:
        program += [
            op(_JEQ, number, 0, 5),
            op(_LD_ABS, 16),  # low word of the first argument: the fd
            op(_JEQ, 1, 2, 0),
            op(_JEQ, 2, 1, 0),
            op(_RET, _RET_ERRNO),
            op(_RET, _RET_ALLOW),
        ]
    for number, flags_at in _OPENS[arch]:
        program += [
            op(_JEQ, number, 0, 4),
            op(_LD_ABS, flags_at),
            op(_JSET, _O_WRITING, 0, 1),
            op(_RET, _RET_ERRNO),
            op(_RET, _RET_ALLOW),
        ]
    program.append(op(_RET, _RET_ALLOW))
    return b"".join(program)


def lock_current_thread() -> bool:
    """Give up outgoing system calls for this thread, for good. False if unsupported."""
    arch = _arch()
    if not available() or arch is None:
        return False
    code = _build(arch)
    buffer = ctypes.create_string_buffer(code, len(code))
    program = _Program(len(code) // 8, ctypes.cast(buffer, ctypes.c_void_p))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        return False
    return bool(libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(program)) == 0)
