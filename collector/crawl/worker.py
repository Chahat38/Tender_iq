"""Isolated single-source worker for the opt-in Crawlee scheduler.

Each source runs in its own child process. That gives the parent a safe
way to stop a wedged source: the process can be terminated and reaped,
while an in-process thread cannot. It also means the child owns its
``Storage`` connection for its whole lifetime, so no connection is ever
used from two threads.

This module deliberately imports no Crawlee code, and imports the
post-source stages only when they are enabled. The child process only
needs the adapter it was given, storage and ops; keeping Crawlee out
makes process startup cheaper and avoids creating event managers in the
child.
"""

from __future__ import annotations

import importlib
import os
import sys
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from compliance import ComplianceError
from ops import run_source
from storage import open_storage

if TYPE_CHECKING:  # pragma: no cover - typing only
    from crawl.stages import PostSourceStages


def _become_session_leader() -> None:
    """Give the POSIX worker its own process group.

    The parent kills a timed-out source with ``killpg`` so descendants
    (for example the Chrome fallback) die with it. ``killpg`` is only
    safe when the worker leads its own group; without ``setsid`` it
    would signal the parent's group and could kill the whole run. No-op
    on Windows, where ``taskkill /T`` walks the process tree instead.
    """
    if os.name != "posix":
        return
    try:
        os.setsid()
    except OSError:  # pragma: no cover - already a session leader
        pass


def _module_import_root(module_name: str, module_file: str | None) -> str | None:
    """Return the ``sys.path`` entry that makes ``module_name`` importable.

    For ``adapters.ppra_epms`` (file ``collector/adapters/ppra_epms.py``)
    that is ``collector``; for a top-level test module it is the test
    directory. The parent passes this to the child so a dynamically
    loaded adapter can still be imported under the Windows ``spawn``
    start method.
    """
    if not module_file:
        return None
    parts = module_name.split(".")
    if len(parts) > 1:
        return str(Path(module_file).resolve().parents[len(parts) - 1])
    return str(Path(module_file).resolve().parent)


def adapter_import_spec(adapters: Mapping[str, Any], adapter_key: str) -> dict[str, str]:
    """Describe an adapter class so a child process can import it.

    Only module-level classes are supported. A class defined inside a
    function cannot be pickled/imported by the child, so fail loudly at
    the parent instead of starting a process that cannot run it.
    """
    adapter_cls = adapters[adapter_key]
    module_name = getattr(adapter_cls, "__module__", None)
    qualname = getattr(adapter_cls, "__qualname__", None)
    if (
        not module_name
        or not qualname
        or module_name == "__main__"
        or "<locals>" in qualname
    ):
        raise ValueError(
            f"adapter {adapter_key!r} must be defined at module level to run "
            "in the isolated worker process"
        )
    module = sys.modules.get(module_name)
    module_file = getattr(module, "__file__", None) if module is not None else None
    return {
        "module": module_name,
        "qualname": qualname,
        "import_root": _module_import_root(module_name, module_file) or "",
    }


def load_adapter(spec: Mapping[str, str]) -> Any:
    """Import the adapter class described by :func:`adapter_import_spec`."""
    import_root = spec.get("import_root")
    if import_root and import_root not in sys.path:
        sys.path.insert(0, import_root)
    module = importlib.import_module(spec["module"])
    target: Any = module
    for part in spec["qualname"].split("."):
        target = getattr(target, part)
    return target


def run_one_source(
    adapter_key: str,
    *,
    adapters: Mapping[str, Any],
    db_path: str,
    offline: bool,
    enrich_details: bool,
    enrich_limit: int | None,
    generic_detail: bool = False,
    post_source: PostSourceStages | None = None,
) -> dict[str, Any]:
    """Collect one source in the calling process/thread.

    Opens and closes its own storage connection so the whole source lives
    in one process. The compliance gate stays inside :func:`ops.run_source`
    and therefore runs before any adapter call.

    When ``post_source`` is enabled, the production stages run on the
    same connection, in ``main.py`` order. A failure stops the remaining
    stages for this source only; storage is always closed by the
    ``finally`` block. An unexpected failure in the stage runner is
    converted into a failing stage report so the collection counts are
    still returned to the parent.
    An invalid ``enrich_limit`` is rejected here too: this function is
    also a public entry point, and the parent's validation alone would be
    bypassed by a direct call.
    """
    if enrich_limit is not None and enrich_limit < 0:
        raise ValueError("enrich_limit must be greater than or equal to zero")
    adapter = adapters[adapter_key](offline=offline)
    storage = open_storage(db_path)
    try:
        # Pass ``generic_detail`` only when True: a test double with the
        # older ``run()`` signature must keep working.
        detail_options: dict[str, Any] = {}
        if generic_detail:
            detail_options["generic_detail"] = True
        outcome = run_source(
            storage,
            adapter,
            adapter_key,
            enrich_details=enrich_details,
            enrich_limit=enrich_limit,
            **detail_options,
        )
        result = outcome["result"]
        unchanged = result.found - result.created - result.updated - result.failed
        summary = {
            "adapter": adapter_key,
            "source": adapter.source_name,
            "status": "ok" if result.failed == 0 else "partial",
            "found": result.found,
            "created": result.created,
            "updated": result.updated,
            "unchanged": unchanged,
            "failed": result.failed,
            "enriched": result.enriched,
            "detail_failures": result.detail_failures,
            "errors": list(result.errors),
            "alert": outcome["ops"]["alert"] is not None,
        }
        if post_source is not None and post_source.any_enabled():
            from crawl.stages import run_post_source

            try:
                post = run_post_source(storage, post_source)
            except Exception as exc:  # noqa: BLE001 - never lose collection counts
                error = f"{type(exc).__name__}: {exc}"
                post = {
                    "ok": False,
                    "stages": [
                        {
                            "stage": "post_source",
                            "status": "error",
                            "error": error,
                        }
                    ],
                    "index_warning": None,
                }
            summary["post"] = post
            if not post["ok"]:
                summary["status"] = "post_failed"
                summary["errors"].extend(
                    f"{stage['stage']} failed: {stage['error']}"
                    for stage in post["stages"]
                    if stage["status"] == "error"
                )
        return summary
    finally:
        storage.close()


def worker_entry(connection: Any, payload: Mapping[str, Any]) -> None:
    """Child-process entry point: run one source and send back a result.

    Results are plain dictionaries so the parent never has to unpickle
    arbitrary exception objects or tracebacks. A compliance refusal is
    reported as a distinct kind so the parent can keep exit code ``3``.
    """
    _become_session_leader()
    try:
        spec = payload["adapter_spec"]
        adapter_cls = load_adapter(spec)
        summary = run_one_source(
            payload["adapter_key"],
            adapters={payload["adapter_key"]: adapter_cls},
            db_path=payload["db_path"],
            offline=payload["offline"],
            enrich_details=payload["enrich_details"],
            enrich_limit=payload["enrich_limit"],
            generic_detail=payload.get("generic_detail", False),
            post_source=payload.get("post_source"),
        )
        connection.send({"kind": "ok", "summary": summary})
    except ComplianceError as exc:
        _safe_send(connection, {"kind": "refused", "error": str(exc)})
    except BaseException as exc:  # noqa: BLE001 - report child failures to parent
        _safe_send(
            connection,
            {
                "kind": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
            },
        )
    finally:
        try:
            connection.close()
        except OSError:
            pass


def _safe_send(connection: Any, message: Mapping[str, Any]) -> None:
    try:
        connection.send(dict(message))
    except (BrokenPipeError, EOFError, OSError):
        # The parent already timed out and closed its end; nothing to do.
        pass
