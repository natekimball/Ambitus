"""Direct Daytona calls, used only for cleanup. Harbor creates and normally deletes sandboxes itself.
We step in when Harbor couldn't: the worker was killed, the run was cancelled, or Harbor hung.

Safety: the Daytona org is shared, so every query filters on our app label (server side). This module can
only ever see, and therefore delete, sandboxes this platform created.
Every call runs in a thread under a hard timeout, so a hung Daytona API can't block the worker's event loop.
"""
import asyncio
import logging

from . import config

log = logging.getLogger("sandbox")
_client = None


def _daytona():
    global _client
    if _client is None:
        from daytona import Daytona
        _client = Daytona()  # reads DAYTONA_API_KEY / DAYTONA_API_URL
    return _client


def run_labels(run_id: str, claim_token: str) -> dict[str, str]:
    return {"app": config.SANDBOX_APP_LABEL, "run_id": run_id, "claim": claim_token[:12]}


def _delete_matching(labels: dict[str, str]) -> list[str]:
    from daytona import ListSandboxesQuery
    labels = {"app": config.SANDBOX_APP_LABEL, **labels}
    d = _daytona()
    deleted = []
    for sb in d.list(ListSandboxesQuery(labels=labels)):
        if (sb.labels or {}).get("app") != config.SANDBOX_APP_LABEL:  # belt and braces
            continue
        try:
            d.delete(sb, timeout=config.DAYTONA_CALL_TIMEOUT_SEC)
            deleted.append(sb.id)
        except Exception as e:  # noqa: BLE001
            # Harbor often deletes the sandbox at the same moment we list it; "not found" means it's gone. Good.
            if "not found" in str(e).lower() or getattr(e, "status_code", None) == 404:
                continue
            if getattr(e, "status_code", None) == 409:  # mid start/stop transition; the next sweep pass retries it
                log.info("sandbox %s busy (state change in progress); will retry on next sweep", sb.id)
                continue
            raise
    return deleted


def _list_ours():
    from daytona import ListSandboxesQuery
    return [(sb.id, dict(sb.labels or {}), str(sb.state)) for sb in
            _daytona().list(ListSandboxesQuery(labels={"app": config.SANDBOX_APP_LABEL}))]


async def delete_for_run(run_id: str) -> list[str]:
    """Delete every sandbox of ours labeled with this run_id. Safe to call repeatedly."""
    if config.HARBOR_ENV_TYPE != "daytona":
        return []
    try:
        ids = await asyncio.wait_for(asyncio.to_thread(_delete_matching, {"run_id": run_id}),
                                     timeout=config.DAYTONA_CALL_TIMEOUT_SEC * 2)
        if ids:
            log.info("deleted sandboxes %s for run %s", ids, run_id)
        return ids
    except Exception as e:  # noqa: BLE001 - cleanup is best effort; the TTL is the last line of defense
        log.warning("sandbox cleanup for run %s failed: %r", run_id, e)
        return []


async def list_ours() -> list[tuple[str, dict, str]]:
    if config.HARBOR_ENV_TYPE != "daytona":
        return []
    return await asyncio.wait_for(asyncio.to_thread(_list_ours), timeout=config.DAYTONA_CALL_TIMEOUT_SEC)


def _list_detailed():
    from daytona import ListSandboxesQuery
    out = []
    for sb in _daytona().list(ListSandboxesQuery(labels={"app": config.SANDBOX_APP_LABEL})):
        out.append({
            "id": sb.id,
            "state": str(sb.state).split(".")[-1],
            "run_id": (sb.labels or {}).get("run_id"),
            "created_at": str(getattr(sb, "created_at", "") or ""),
            "cpu": getattr(sb, "cpu", None),
            "memory_gb": getattr(sb, "memory", None),
            "snapshot": getattr(sb, "snapshot", None),
        })
    return out


async def list_detailed() -> list[dict]:
    """Our sandboxes with state, owning run and resources (for the Sandboxes page)."""
    if config.HARBOR_ENV_TYPE != "daytona":
        return []
    return await asyncio.wait_for(asyncio.to_thread(_list_detailed), timeout=config.DAYTONA_CALL_TIMEOUT_SEC)
