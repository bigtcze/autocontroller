"""Developer Certificate of Origin (DCO 1.1) sign-off for AutoController-managed commits.

A `Signed-off-by` trailer is a declaration of contribution rights, not a cryptographic signature. This module only
decides which trailers are added, deterministically and from the operator's configured Git identity: it never invents
a sign-off for anyone else and never rewrites history. Stdlib only; every subprocess has an argv list and a timeout.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

GIT_TIMEOUT = 60
HOOK_MARKER = "# AutoController DCO sign-off hook (managed; refreshed by autonomy-controller.py)"
HOOK_NAME = "prepare-commit-msg"
# Placeholder title: Git treats the first paragraph as the subject, so a body made only of trailers (for example a
# Renovate `Co-authored-by:` block) would otherwise be split from the trailers added after it.
_PLACEHOLDER = "AutoController placeholder subject"
# Git accepts an explicitly empty user.email and reports `Name <>`; that names nobody, so an address is required.
_IDENT = re.compile(r"^(?P<ident>[^<>\n]*[^<>\s] <[^<>\s]+@[^<>\s]+>) \d+ [+-]\d{4}$")
_HOOK = f"""#!/bin/sh
{HOOK_MARKER}
# Adds the committer's Signed-off-by trailer. Fails the commit when no Git identity is configured.
set -eu
ident=$(git -c user.useConfigOnly=true var GIT_COMMITTER_IDENT) || ident=
signer=$(printf '%s\\n' "$ident" | sed -e 's/ [0-9][0-9]* [-+][0-9][0-9]*$//')
case "$signer" in
  ?*' <'?*@?*'>') ;;
  *) echo "AutoController DCO: no Git identity for this checkout; set user.name and user.email" >&2
     exit 1 ;;
esac
git interpret-trailers --in-place --no-divider --if-exists addIfDifferent --trailer "Signed-off-by: $signer" "$1"
"""


class DcoError(RuntimeError):
    """Identity or Git state that prevents deterministic sign-off. The controller turns it into ControllerError."""


def _run(checkout: Path, args: list[str], input: str | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(checkout), *args], input=input, text=True, capture_output=True,
                              timeout=GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DcoError(f"git {args[0]} failed in {checkout}: {exc}") from exc


def _git(checkout: Path, args: list[str], input: str | None = None) -> str:
    proc = _run(checkout, args, input)
    if proc.returncode:
        raise DcoError(f"git {args[0]} failed in {checkout} (rc={proc.returncode}): {proc.stderr.strip()[:400]}")
    return proc.stdout


def operator_identity(checkout: Path) -> str:
    """`Name <email>` of the configured committer identity, without the timestamp.

    `useConfigOnly` makes Git refuse to guess an email from the hostname; the environment is the only other source.
    """
    proc = _run(checkout, ["-c", "user.useConfigOnly=true", "var", "GIT_COMMITTER_IDENT"])
    match = _IDENT.match(proc.stdout.strip()) if proc.returncode == 0 else None
    if match is None:
        raise DcoError(f"Git committer identity is not configured for checkout {checkout}: "
                       "set user.name and user.email in that checkout before AutoController can sign off")
    return match["ident"]


# Spacing after the colon and at the end of the line varies in real commits; Git's trailer parser accepts it too.
# Commit messages are untrusted: no two adjacent parts may match the same characters, or a long line backtracks for hours.
_SIGNOFF = re.compile(r"^Signed-off-by:(?P<who>[^<>\n]*)<(?P<email>[^<>\s@]+@[^<>\s@]+)>[ \t]*$", re.IGNORECASE)


def signoffs(message: str) -> list[str]:
    """Signed-off-by values of one commit message, in order, wherever they appear.

    Every unindented line counts, not only the final trailer block: a sign-off followed by prose is still a
    contributor's sign-off and must survive a squash. A line counts only when it has the form `Name <email>`
    (a non-empty name and one address with an @). Prose that starts with the key, and indented or quoted lines,
    are not sign-offs and are never copied into a merge message. Other trailers (Co-authored-by ...) are ignored.
    """
    out = []
    for line in message.splitlines():
        match = _SIGNOFF.match(line)
        if match and match["who"].strip():
            out.append(f"{match['who'].strip()} <{match['email']}>")
    return out


def _with_trailers(checkout: Path, body: str, trailers: list[str]) -> str:
    """`body` with `Signed-off-by` trailers appended to its trailer block. Idempotent: existing identical ones stay once."""
    text = body.strip()
    prefix = f"{_PLACEHOLDER}\n\n"
    source = prefix + text + "\n" if text else prefix
    args = ["interpret-trailers", "--no-divider", "--if-exists", "addIfDifferent", "--if-missing", "add"]
    for trailer in trailers:
        args += ["--trailer", f"Signed-off-by: {trailer}"]
    out = _git(checkout, args, input=source)
    if not out.startswith(prefix):
        raise DcoError("Git did not keep the placeholder subject; refusing to build the merge message")
    # interpret-trailers keeps the placeholder's trailing blank line; GitHub's body ends with one newline.
    tail = out[len(prefix):].rstrip("\n")
    return tail + "\n" if tail else ""


def merge_body(checkout: Path, *, default_body: str, commit_messages: list[str], operator: str) -> str:
    """Squash message body: GitHub's default body, then every Signed-off-by from the PR commits in order, operator last."""
    found: list[str] = []
    for message in commit_messages:
        found.extend(signoffs(message))
    ordered = [value for value in dict.fromkeys(found) if value != operator] + [operator]
    return _with_trailers(checkout, default_body, ordered)


def operator_body(checkout: Path, *, default_body: str, operator: str) -> str:
    """Merge-commit body: GitHub's default body plus the operator's sign-off. The original commits keep their own."""
    return _with_trailers(checkout, default_body, [operator])


def hook_text() -> str:
    return _HOOK


def install_commit_hook(checkout: Path) -> str:
    """Write or refresh the managed prepare-commit-msg hook. Returns "installed", "refreshed", "current" or a
    "skipped: ..." reason. A foreign hook or core.hooksPath is never overwritten or chained."""
    if _run(checkout, ["config", "--get", "core.hooksPath"]).returncode == 0:
        return "skipped: core.hooksPath is configured; sign-off relies on `git commit -s` and a squash or merge commit"
    hooks = (checkout / _git(checkout, ["rev-parse", "--git-path", "hooks"]).strip()).resolve()
    path = hooks / HOOK_NAME
    try:
        if path.is_symlink() or path.exists():
            if path.is_symlink() or not path.is_file():
                return "skipped: a foreign prepare-commit-msg exists; sign-off relies on `git commit -s` and a squash or merge commit"
            try:
                current = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                current = ""
            if current.splitlines()[1:2] != [HOOK_MARKER]:
                return "skipped: a foreign prepare-commit-msg exists; sign-off relies on `git commit -s` and a squash or merge commit"
            if current == _HOOK and os.stat(path).st_mode & 0o777 == 0o755:
                return "current"
            status = "refreshed"
        else:
            status = "installed"
        hooks.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=hooks, prefix=f".{HOOK_NAME}.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(_HOOK)
            os.chmod(tmp, 0o755)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise DcoError(f"cannot write the commit hook in {hooks}: {exc.strerror or exc}") from exc
    return status
