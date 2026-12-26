"""MCP server with read-only tools for looking at pods, deployments and events.

What it may read is decided by its ServiceAccount's Role, not by this code: a
namespace the Role doesn't cover comes back as "not allowed".
"""

import logging
import os

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

TIMEOUT = 5  # seconds per Kubernetes API call
# Host headers to accept (DNS rebinding protection). Entries ending in :* match any port.
ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*").split(",")

log = logging.getLogger("cluster")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

try:
    config.load_incluster_config()
except config.ConfigException:
    config.load_kube_config()  # outside a cluster, for trying it from a laptop
core = client.CoreV1Api()
apps = client.AppsV1Api()

mcp = MCPServer("cluster", version="0.1.1")


def fail(e: ApiException, what: str, namespace: str) -> ToolError:
    log.info("%s in %s: %s", what, namespace, e.status)
    if e.status == 403:
        return ToolError(f"not allowed to read {what} in namespace {namespace!r}")
    if e.status == 404:
        return ToolError(f"{what} not found in namespace {namespace!r}")
    return ToolError(f"Kubernetes API error {e.status} reading {what}")


def when(ts) -> str | None:
    return ts.isoformat() if ts else None


def container_state(s) -> str | None:
    if s is None:
        return None
    if s.running:
        return "running"
    if s.waiting:
        return f"waiting: {s.waiting.reason}"
    if s.terminated:
        return f"terminated: {s.terminated.reason}, exit code {s.terminated.exit_code}"
    return None


@mcp.tool()
def list_pods(namespace: str = "default") -> list[dict]:
    """List the pods in a namespace with their phase, ready containers and restarts."""
    try:
        pods = core.list_namespaced_pod(namespace, _request_timeout=TIMEOUT).items
    except ApiException as e:
        raise fail(e, "pods", namespace)
    out = []
    for p in pods:
        statuses = p.status.container_statuses or []
        out.append({
            "name": p.metadata.name,
            "phase": p.status.phase,
            "ready": f"{sum(s.ready for s in statuses)}/{len(p.spec.containers)}",
            "restarts": sum(s.restart_count for s in statuses),
            "node": p.spec.node_name,
            "created": when(p.metadata.creation_timestamp),
        })
    return out


@mcp.tool()
def get_pod(name: str, namespace: str = "default") -> dict:
    """Describe one pod: its conditions, each container's state and last state, and its events."""
    try:
        p = core.read_namespaced_pod(name, namespace, _request_timeout=TIMEOUT)
        events = core.list_namespaced_event(
            namespace, field_selector=f"involvedObject.name={name}", _request_timeout=TIMEOUT
        ).items
    except ApiException as e:
        raise fail(e, f"pod {name!r}", namespace)
    return {
        "name": p.metadata.name,
        "phase": p.status.phase,
        "node": p.spec.node_name,
        "conditions": {c.type: c.status for c in p.status.conditions or []},
        "containers": [
            {
                "name": s.name,
                "image": s.image,
                "ready": s.ready,
                "restarts": s.restart_count,
                "state": container_state(s.state),
                "last_state": container_state(s.last_state),
            }
            for s in p.status.container_statuses or []
        ],
        "events": [
            {"type": e.type, "reason": e.reason, "message": e.message, "count": e.count}
            for e in events[-10:]
        ],
    }


@mcp.tool()
def list_deployments(namespace: str = "default") -> list[dict]:
    """List the deployments in a namespace with desired, updated and ready replicas and images."""
    try:
        deps = apps.list_namespaced_deployment(namespace, _request_timeout=TIMEOUT).items
    except ApiException as e:
        raise fail(e, "deployments", namespace)
    return [
        {
            "name": d.metadata.name,
            "desired": d.spec.replicas,
            "updated": d.status.updated_replicas or 0,
            "ready": d.status.ready_replicas or 0,
            "images": [c.image for c in d.spec.template.spec.containers],
        }
        for d in deps
    ]


@mcp.tool()
def list_events(namespace: str = "default", warnings_only: bool = True, limit: int = 20) -> list[dict]:
    """List the most recent events in a namespace, by default only warnings."""
    limit = max(1, min(limit, 50))
    selector = "type=Warning" if warnings_only else None
    try:
        events = core.list_namespaced_event(
            namespace, field_selector=selector, _request_timeout=TIMEOUT
        ).items
    except ApiException as e:
        raise fail(e, "events", namespace)
    events.sort(key=lambda e: e.last_timestamp or e.event_time or e.metadata.creation_timestamp)
    return [
        {
            "object": f"{e.involved_object.kind}/{e.involved_object.name}",
            "type": e.type,
            "reason": e.reason,
            "message": e.message,
            "count": e.count,
            "last_seen": when(e.last_timestamp or e.event_time),
        }
        for e in events[-limit:]
    ]


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


app = mcp.streamable_http_app(
    stateless_http=True,
    json_response=True,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=True, allowed_hosts=ALLOWED_HOSTS
    ),
)
