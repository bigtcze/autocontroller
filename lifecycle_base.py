"""Shared lifecycle admission and primitives (#158): the LifecycleError refusal, the agent-session
guard, confirmation, the checkout refusal, the lifecycle.lock and onboarding.lock helpers (`locked`, `operation`), the
pending-transition refusal and the atomic, private file primitives.

Controller-spawned agent sessions carry AUTONOMY_* markers, and OPENCODE_SESSION_ID is set in every OpenCode session.
`refuse_agent` refuses lifecycle changes while any is present, so an agent cannot upgrade or remove its controller.
Writes are staged next to the destination and atomically replaced.

`operation` is the only place that takes lifecycle.lock (blocking) and onboarding.lock together. It is taken by
update and rollback (lifecycle.py), uninstall and remove (lifecycle_removal), recover (lifecycle_transition) and the
onboarding apply (onboarding.py). Other takers: `_create_fresh_database` (lifecycle_database) and the controller's
activation (controller_activation.py), both non-blocking; onboarding.py also takes onboarding.lock directly.
`_lifecycle_lock_held` only probes."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import stat
from contextlib import contextmanager
from pathlib import Path

import storage


AGENT_ENV_PREFIX = 'AUTONOMY_'


AGENT_ENV_NAMES = ('AUTOCONTROLLER_LEARNING_INSTRUCTIONS',)


LIFECYCLE_LOCK = 'lifecycle.lock'


ONBOARDING_LOCK = 'onboarding.lock'


class LifecycleError(Exception):
    """One clear refusal line; the CLI exits nonzero.

    `public`, when given, is the authored text the web layer may show. A raise site whose message interpolates a foreign
    error (`{exc}`) sets it, so the foreign text stays in the message for the CLI and the chained cause only."""

    def __init__(self, message='', *, public=None):
        super().__init__(message)
        self.public = public


# OPENCODE_SESSION_ID is set in every OpenCode session, including ones an agent runs in, so its
# presence refuses even without an AUTONOMY_* marker. Operators run these commands from a plain
# terminal (no OpenCode session), never from inside one.
AGENT_SESSION_VAR = 'OPENCODE_SESSION_ID'


def agent_markers(environ) -> list[str]:
    names = [k for k in environ if k.startswith(AGENT_ENV_PREFIX) or k in AGENT_ENV_NAMES]
    if AGENT_SESSION_VAR in environ:
        names.append(AGENT_SESSION_VAR)
    return sorted(names)


def refuse_while_transition_pending(target: Path, what: str):
    """#127 R4: refuse a settings or database write while a version transition is pending (the one shared check).

    storage.transition_pending is the reason source: a rollback/incoming or an updates/transition.json means the
    install is mid-transition, and a write now would race the state copy or its restore. A leftover incoming.done is
    not pending. Raises LifecycleError naming the pending reason and the recover command. Reads only."""
    reason = storage.transition_pending(target)
    if reason and not reason.startswith('lifecycle.lock'):
        # The lock case is refused by each caller's own lock check (with its own wording); this check is the transition.
        raise LifecycleError(f'{what} cannot be changed now: {reason}; ' + RECOVER_HINT)


def refuse_agent(environ, action: str):
    markers = agent_markers(environ)
    if markers:
        raise LifecycleError(f'{action} refused inside an agent session ({", ".join(markers)} set); '
                             'run it from a normal terminal, not inside an OpenCode session')


def confirm(action: str, *, yes: bool, ask=input):
    """Interactive confirmation; --yes skips it. Anything but y/yes cancels with no change."""
    if yes:
        return
    try:
        answer = ask(f'{action}? [y/N] ')
    except EOFError:  # no terminal input: never assume consent
        answer = ''
    if answer.strip().lower() not in ('y', 'yes'):
        raise LifecycleError(f'{action} cancelled; nothing changed')


@contextmanager
def locked(path: Path, *, blocking: bool):
    """flock on a sidecar file. Non-blocking callers fail at once if another operation holds it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open('a') as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError as exc:
            raise LifecycleError(f'{path.name} is held by another operation; retry later',
                                 public=f'{path.name} is held by another operation; retry later') from exc
        yield


def _copy(source: Path, dest: Path, mode: int):
    tmp = dest.with_name(f'.{dest.name}.tmp')
    shutil.copyfile(source, tmp)
    os.chmod(tmp, mode)
    os.replace(tmp, dest)


def _remove(path: Path):
    if path.is_dir() and not path.is_symlink():
        storage.remove_tree(path)
    else:
        path.unlink(missing_ok=True)


def refuse_checkout(target: Path, action: str):
    """Refuse update, rollback or uninstall when the target is a git working tree (install.sh run in place).

    A checkout keeps its own web/ sources and node_modules beside the program files. Those operations replace or
    remove the whole declared program dirs, so on a checkout they would delete or overwrite the source tree.
    Refused before the confirmation and before any stop; a release install goes to its own install root.
    """
    if _present(target / '.git'):
        raise LifecycleError(f'{action} refused: {target} is a git checkout (.git is present), and {action} replaces '
                             'the program dirs including web/. Install a release into a separate install root with '
                             'install.sh, then run it there; nothing was changed')


def _write_json(path: Path, value):
    """Replace path with value as owner-only JSON. The temp file is created 0600 and empty (see _write_exclusive), so
    its data is never readable under the umask. A leftover or planted link at the temp name is removed, not written
    through, and a failed write or replace leaves no temp file behind."""
    tmp = path.with_name(f'.{path.name}.tmp')
    tmp.unlink(missing_ok=True)
    _write_exclusive(tmp, value)
    try:
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, RecursionError):  # a deeply nested document is unreadable
        return None


def _lifecycle_lock_held(lock: Path) -> bool:
    """Read-only probe: True only while an operation holds lifecycle.lock. Never creates the file.

    Mirrors controller_activation.lifecycle_lock_held: a missing file is not held.
    """
    try:
        fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


RECOVER_HINT = ('recover it with `onboarding.py update --recover --install-root <install>` from the extracted, verified '
                'release that the interrupted update was installing (for a rollback, the release being left); '
                'see OPERATIONS.md, "Recovering an interrupted update"')


# ---- operation lock ----------------------------------------------------------------
# `operation` holds lifecycle.lock (blocking) and onboarding.lock (non-blocking) for one change to the install.

@contextmanager
def operation(target: Path):
    """lifecycle.lock waits for another update/rollback; onboarding.lock fails fast if onboarding runs."""
    with locked(target / LIFECYCLE_LOCK, blocking=True), locked(target / ONBOARDING_LOCK, blocking=False):
        yield


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


# ---- file reads and exclusive writes ------------------------------------------------
# _write_exclusive creates with O_EXCL and O_NOFOLLOW. _write_json stages its temp file with it, and _copy stages one
# with shutil.copyfile; both then replace the destination.
# The readers do not write.


def _digest(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _no_symlink_file(path: Path) -> bool:
    """True when path is a regular, non-symlink file (or absent). Anything else refuses the mailbox."""
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(mode)


def _write_exclusive(path: Path, value: dict | list):
    """Create path atomically-exclusively with mode 0600; refuses an existing file or a symlink (O_NOFOLLOW)."""
    data = (json.dumps(value, sort_keys=True) + '\n').encode('utf-8')
    # FileExistsError propagates untouched: the file belongs to someone else and must not be removed here.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        # Only a file this call created (the descriptor was open) is removed after a failed write.
        path.unlink(missing_ok=True)
        raise


def _read_json_bytes(raw: bytes):
    try:
        return json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
