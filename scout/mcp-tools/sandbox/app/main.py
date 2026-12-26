"""MCP server with one tool, run_python, that runs each snippet in its own sandbox.

A call claims a sandbox from an Agent Sandbox warm pool (a SandboxClaim), posts
the code to the runtime in it, and deletes the claim, which deletes the
sandbox. Nothing carries over between calls. gVisor, the network rules and the
pod's limits come from the SandboxTemplate (manifests/m5/sandbox), not from
this code.
"""

import json
import logging
import os
import shlex
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

NAMESPACE = os.environ.get("SANDBOX_NAMESPACE", "sandboxes")
WARM_POOL = os.environ.get("SANDBOX_WARM_POOL", "python")
CLAIM_TIMEOUT = float(os.environ.get("SANDBOX_CLAIM_TIMEOUT_SECONDS", "15"))
RUN_TIMEOUT = float(os.environ.get("SANDBOX_RUN_TIMEOUT_SECONDS", "10"))
RUNTIME_PORT = int(os.environ.get("SANDBOX_RUNTIME_PORT", "8888"))
MAX_CODE = 20_000  # characters
MAX_OUTPUT = 4_000  # characters kept from the end of stdout and of stderr
API_TIMEOUT = 5  # seconds per Kubernetes API call
# A claim that outlives its call (this server died mid-run) is deleted by the controller.
CLAIM_LIFETIME = timedelta(minutes=5)
# Host headers to accept (DNS rebinding protection). Entries ending in :* match any port.
ALLOWED_HOSTS = os.environ.get("MCP_ALLOWED_HOSTS", "127.0.0.1:*,localhost:*").split(",")

GROUP, VERSION, PLURAL = "extensions.agents.x-k8s.io", "v1beta1", "sandboxclaims"

log = logging.getLogger("sandbox")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

try:
    config.load_incluster_config()
except config.ConfigException:
    config.load_kube_config()  # outside a cluster, for trying it from a laptop
api = client.CustomObjectsApi()

mcp = MCPServer("sandbox", version="0.1.0")


def claim() -> tuple[str, str]:
    """Create a SandboxClaim and wait until its sandbox is Ready: (claim name, pod IP)."""
    expires = datetime.now(timezone.utc) + CLAIM_LIFETIME
    body = {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "SandboxClaim",
        "metadata": {"generateName": "run-python-"},
        "spec": {
            "warmPoolRef": {"name": WARM_POOL},
            "lifecycle": {
                "shutdownTime": expires.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "shutdownPolicy": "Delete",
            },
        },
    }
    c = api.create_namespaced_custom_object(GROUP, VERSION, NAMESPACE, PLURAL, body, _request_timeout=API_TIMEOUT)
    name = c["metadata"]["name"]
    deadline = time.monotonic() + CLAIM_TIMEOUT
    try:
        while time.monotonic() < deadline:
            status = c.get("status") or {}
            ready = any(x["type"] == "Ready" and x["status"] == "True" for x in status.get("conditions") or [])
            ips = (status.get("sandbox") or {}).get("podIPs") or []
            if ready and ips:
                return name, ips[0]
            time.sleep(0.2)
            c = api.get_namespaced_custom_object(GROUP, VERSION, NAMESPACE, PLURAL, name, _request_timeout=API_TIMEOUT)
        raise ToolError(f"no sandbox was ready within {CLAIM_TIMEOUT:g} s")
    except BaseException:
        release(name)
        raise


def release(name: str):
    try:
        api.delete_namespaced_custom_object(GROUP, VERSION, NAMESPACE, PLURAL, name, _request_timeout=API_TIMEOUT)
    except ApiException as e:
        if e.status != 404:
            log.warning("could not delete claim %s: %s", name, e.status)


def execute(ip: str, code: str) -> dict:
    req = urllib.request.Request(
        f"http://{ip}:{RUNTIME_PORT}/execute",
        data=json.dumps({"command": "python3 -c " + shlex.quote(code), "timeout_seconds": RUN_TIMEOUT}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=RUN_TIMEOUT + 5) as r:
        return json.load(r)


@mcp.tool()
def run_python(code: str) -> dict:
    """Run a Python 3.12 snippet in a fresh, isolated sandbox and return its stdout, stderr
    and exit code. Standard library only, no network, nothing kept between calls, 10 s limit.
    Print the values you want to see."""
    if len(code) > MAX_CODE:
        raise ToolError(f"code is longer than {MAX_CODE} characters")
    t0 = time.monotonic()
    try:
        name, ip = claim()
    except ApiException as e:
        log.info("claim failed: %s", e.status)
        raise ToolError(f"could not claim a sandbox (Kubernetes API error {e.status})")
    t_claim = time.monotonic() - t0
    try:
        out = execute(ip, code)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        log.info("sandbox %s: run failed: %r", name, e)
        raise ToolError(f"the sandbox did not answer ({type(e).__name__}); it may have been "
                        "killed for using more than its 256 MiB of memory")
    finally:
        release(name)
    log.info("sandbox %s: claimed in %.2fs, ran in %.2fs, exit %s",
             name, t_claim, time.monotonic() - t0 - t_claim, out["exit_code"])
    return {
        "exit_code": out["exit_code"],
        "timed_out": out.get("timed_out", False),
        "stdout": out["stdout"][-MAX_OUTPUT:],
        "stderr": out["stderr"][-MAX_OUTPUT:],
    }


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
