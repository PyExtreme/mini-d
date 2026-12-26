"""Runs commands inside an Agent Sandbox pod for scout's run_python tool.

Same /execute API as Agent Sandbox's python-runtime-sandbox example, so either
image works: POST {"command", "timeout_seconds"} returns
{"stdout", "stderr", "exit_code", "timed_out"}. Standard library only.
"""

import json
import os
import signal
import subprocess
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("SANDBOX_PORT", "8888"))
BASE_DIR = os.environ.get("SANDBOX_BASE_DIR", "/workspace")
MAX_TIMEOUT = float(os.environ.get("SANDBOX_EXEC_TIMEOUT_SECONDS", "30"))
MAX_BODY = 256 * 1024
MAX_OUTPUT = 64 * 1024  # characters kept from the end of stdout and of stderr
TIMEOUT_EXIT_CODE = 124  # what GNU timeout reports


def execute(command: str, timeout: float) -> dict:
    with subprocess.Popen(
        ["/bin/sh", "-c", command],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        cwd=BASE_DIR,
        start_new_session=True,  # its own process group, killed whole on timeout
    ) as p:
        try:
            out, err = p.communicate(timeout=timeout)
            code, timed_out = p.returncode, False
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(p.pid, signal.SIGKILL)
            out, err = p.communicate()
            if err and not err.endswith("\n"):
                err += "\n"
            err += f"Command timed out after {timeout:g} seconds"
            code, timed_out = TIMEOUT_EXIT_CODE, True
    return {"stdout": out[-MAX_OUTPUT:], "stderr": err[-MAX_OUTPUT:], "exit_code": code, "timed_out": timed_out}


class Handler(BaseHTTPRequestHandler):
    def reply(self, status: int, body: dict):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/":
            self.reply(200, {"status": "ok"})
        else:
            self.reply(404, {"detail": "not found"})

    def do_POST(self):
        if self.path != "/execute":
            return self.reply(404, {"detail": "not found"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            return self.reply(413, {"detail": f"body over {MAX_BODY} bytes"})
        try:
            req = json.loads(self.rfile.read(length))
            command = req["command"]
            timeout = req.get("timeout_seconds") or MAX_TIMEOUT
            if not isinstance(command, str) or not isinstance(timeout, (int, float)) or timeout <= 0:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            return self.reply(422, {"detail": "want {\"command\": str, \"timeout_seconds\": number > 0}"})
        self.reply(200, execute(command, min(float(timeout), MAX_TIMEOUT)))


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
