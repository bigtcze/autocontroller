"""Persisted execution markers for the safe wrapper: the pending marker as one unreleased execution row in
controller.db, with its boot id and previous-guard liveness. Writes go through storage transactions. Release is
unconditional here: callers check previous_guard_alive first."""

import time
from contextlib import contextmanager
from pathlib import Path

import storage
import guard_api
import guard_sessions


def current_boot_id():
    try:
        return Path(
            "/proc/sys/kernel/random/boot_id"
        ).read_text().strip()
    except OSError:
        return None


@contextmanager
def marker_store():
    """controller.db for one marker operation: opened and closed per call, never shared across calls."""
    if not guard_api.DB_PATH:
        raise RuntimeError("Controller database path is not configured; pending cycle state is unavailable")
    store = storage.Store(guard_api.DB_PATH)
    try:
        yield store
    finally:
        store.close()


def marker_exists():
    with marker_store() as store:
        return store.load_marker(guard_api.PROJECT_NAME) is not None


def load_marker():
    with marker_store() as store:
        marker = store.load_marker(guard_api.PROJECT_NAME)
    if marker is None:
        raise RuntimeError(
            "Cannot read pending cycle marker"
        )
    return marker


def release_marker():
    """Unlink: release the project's pending execution (one transaction)."""
    with marker_store() as store:
        with store.write() as tx:
            tx.release_marker(guard_api.PROJECT_NAME)


def save_marker(marker, exclusive=False):
    """Exclusive create (one unreleased execution per project) or whole-marker replace, each one transaction.

    Lost exclusivity raises FileExistsError, the same error the O_EXCL create raised before.
    """
    with marker_store() as store:
        if exclusive:
            if not marker.get("title"):
                raise RuntimeError("a new pending marker needs a unique title")
            try:
                with store.write() as tx:
                    tx.create_marker(guard_api.PROJECT_NAME, marker)
            except storage.MarkerExists as exc:
                raise FileExistsError(str(exc)) from exc
            return
        with store.write() as tx:
            exists, title = tx.marker_title(guard_api.PROJECT_NAME)
            if not exists:
                raise RuntimeError("Cannot read pending cycle marker")
            try:
                tx.replace_marker(guard_api.PROJECT_NAME, marker, expected_title=title)
            except storage.StorageError as exc:
                raise RuntimeError("Cannot read pending cycle marker") from exc


def previous_guard_alive(marker):
    pid = marker.get("pid")

    if not isinstance(pid, int) or pid <= 0:
        return False

    marker_boot = marker.get("boot_id")
    this_boot = current_boot_id()

    if (
        marker_boot
        and this_boot
        and marker_boot != this_boot
    ):
        return False

    cmdline = Path(
        f"/proc/{pid}/cmdline"
    )

    if not cmdline.exists():
        return False

    try:
        text = (
            cmdline.read_bytes()
            .replace(b"\0", b" ")
            .decode(errors="replace")
        )
    except OSError:
        return False

    return "opencode-project-safe" in text


def model_arg_from_session(session):
    model = session.get("model")

    if not isinstance(model, dict):
        return None

    provider = model.get("providerID")
    model_id = (
        model.get("id")
        or model.get("modelID")
    )
    variant = model.get("variant")

    if not provider or not model_id:
        return None

    value = f"{provider}/{model_id}"
    if variant:
        value += f"#{variant}"
    return value


def enrich_marker(marker, session_id):
    session = guard_sessions.get_session(session_id)

    marker["session_id"] = session_id

    if session.get("title"):
        marker["title"] = session["title"]

    if (
        session.get("agent")
        and not marker.get("agent")
    ):
        marker["agent"] = session["agent"]

    if not marker.get("model"):
        model = model_arg_from_session(
            session
        )

        if model:
            marker["model"] = model

    return marker


def resolve_pending_root(marker):
    recorded = marker.get(
        "session_id"
    )

    if recorded:
        if guard_sessions.get_session_optional(
            recorded
        ) is None:
            raise RuntimeError(
                "Recorded pending root session "
                "no longer exists: "
                + str(recorded)
            )

        return recorded

    title = marker.get("title")

    if title:
        session_id = (
            guard_sessions.find_root_session_by_title(
                title
            )
        )

        if session_id:
            enrich_marker(
                marker,
                session_id,
            )
            save_marker(marker)

            guard_api.log(
                "Resolved pending root session "
                "by title: "
                + session_id
            )

            return session_id

    active = guard_sessions.active_sessions()

    # Compatibility path for the old marker format that did not yet
    # contain a session ID or unique title.
    if active and not title:
        roots = guard_sessions.active_root_sessions(
            active
        )

        if len(roots) != 1:
            raise RuntimeError(
                "Legacy pending marker is ambiguous; "
                "active roots: "
                + ", ".join(roots)
            )

        session_id = roots[0]

        enrich_marker(
            marker,
            session_id,
        )

        marker["checkpointed_legacy"] = (
            time.time()
        )

        save_marker(marker)

        guard_api.log(
            "Adopted legacy pending root session: "
            + session_id
        )

        return session_id

    return None


def verify_preallocated_session(session, session_id, title):
    metadata = session.get("metadata") if isinstance(session, dict) else None
    owner = metadata.get("autocontroller") if isinstance(metadata, dict) else None
    directory = guard_sessions.session_directory(session) if isinstance(session, dict) else None
    if (not isinstance(session, dict) or session.get("id") != session_id
            or session.get("parentID") or session.get("title") != title
            or not isinstance(directory, str) or not directory
            or str(Path(directory).resolve()) != str(guard_api.ROOT)
            or not isinstance(owner, dict) or owner.get("project") != guard_api.PROJECT_NAME or owner.get("root") is not True):
        raise RuntimeError("Native OpenCode session allocation could not be verified; marker preserved")
