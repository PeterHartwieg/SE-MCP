"""The crew tools as a small stdio MCP server, proxied to the runner's worker pool (workers.py).

The runner starts one per Claude process through its mcp.json, with the pool's loopback URL and a token in
SE_MCP_CREW_URL / SE_MCP_CREW_TOKEN. SE_MCP_CREW_ROLE picks the tools: `main` (Martin) gets spawn_worker,
list_workers, cancel_worker, get_worker_result and steer_worker; `worker` gets report_progress and request_input.
Run as `python -m se_mcp.workers_mcp`.
"""

from __future__ import annotations

import json
import os
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

MAIN_INSTRUCTIONS = (
    "Martin's crew: background workers for the long jobs (programmable block scripts, navigation and docking, "
    "deep audits, long planning), so you stay on the radio. spawn_worker returns at once; the runner tells you "
    "with a [Worker] message when a job finishes, fails or needs a decision."
)
WORKER_INSTRUCTIONS = (
    "Report to Martin, who handed you this job: report_progress for milestones (silent), request_input when you "
    "need a decision or a confirmation (it waits for the answer)."
)


class Crew:
    """Calls the runner's crew API. No timeout: request_input is held until someone answers."""

    def __init__(self, url: str, token: str, client: httpx.AsyncClient | None = None):
        self.url, self.token = url.rstrip("/"), token
        self.client = client

    async def call(self, op: str, payload: dict[str, Any] | None = None) -> str:
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            if self.client is not None:
                response = await self.client.post(f"{self.url}/{op}", json=payload or {}, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=None) as client:
                    response = await client.post(f"{self.url}/{op}", json=payload or {}, headers=headers)
            body = response.json()
        except (httpx.HTTPError, ValueError) as e:
            return f"The crew link to the runner is down ({e}). Is se-mcp-runner still running?"
        if "error" in body:
            return f"Crew error: {body['error']}"
        result = body.get("result")
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


def create_server(url: str, token: str, role: str = "main", client: httpx.AsyncClient | None = None) -> MCPServer:
    crew = Crew(url, token, client)
    if role == "worker":
        server = MCPServer("crew-report", instructions=WORKER_INSTRUCTIONS)
        tool = server.tool(structured_output=False)

        @tool
        async def report_progress(message: str) -> str:
            """A short progress line for Martin (seen in list_workers; nobody hears it). Use for milestones."""
            return await crew.call("progress", {"message": message})

        @tool
        async def request_input(question: str, details: str | None = None) -> str:
            """Ask Martin (and through him the player) for a decision or a confirmation before something risky.
            Waits until they answer, however long that takes, then returns the answer."""
            return await crew.call("request_input", {"question": question, "details": details})

        return server

    server = MCPServer("martin-crew", instructions=MAIN_INSTRUCTIONS)
    tool = server.tool(structured_output=False)

    @tool
    async def spawn_worker(role: str, goal: str, model: str | None = None, name: str | None = None,
                           lock_grids: list[str] | None = None, lock_blocks: list[str] | None = None,
                           access: str | None = None) -> str:
        """Start a background worker on a long job and return at once; you're told when it finishes.

        role: coder (programmable block scripts), pilot (navigation, autopilot, docking), auditor (deep grid,
        resource or base audits), planner (long planning or research).
        goal: the full brief: ids, names, constraints, what the player asked for.
        model: optional model override. name: a short label for the radio, e.g. "hangar-script".
        lock_grids / lock_blocks: names or ids it works on (the ship a pilot flies, the PB a coder writes).
        access: read or write (default: write for coder and pilot, read for auditor and planner)."""
        return await crew.call("spawn", {"role": role, "goal": goal, "model": model, "name": name,
                                         "lock_grids": lock_grids, "lock_blocks": lock_blocks, "access": access})

    @tool
    async def list_workers() -> str:
        """Running, waiting and recently finished workers: id, name, role, status, goal, locks, elapsed seconds,
        last progress line."""
        return await crew.call("list")

    @tool
    async def cancel_worker(id: str) -> str:
        """Stop a worker: its Claude process is killed and a pilot's ship is stopped."""
        return await crew.call("cancel", {"id": id})

    @tool
    async def get_worker_result(id: str) -> str:
        """A worker's full report (STATUS, RADIO, RESULT) or error. Works after it finished."""
        return await crew.call("result", {"id": id})

    @tool
    async def steer_worker(id: str, message: str) -> str:
        """Answer a worker that's waiting for input, or send a running one a follow-up instruction (it gets it
        when its current step is done)."""
        return await crew.call("steer", {"id": id, "message": message})

    return server


def main() -> None:
    url, token = os.environ.get("SE_MCP_CREW_URL"), os.environ.get("SE_MCP_CREW_TOKEN")
    if not url or not token:
        raise SystemExit("se_mcp.workers_mcp needs SE_MCP_CREW_URL and SE_MCP_CREW_TOKEN (the runner sets them).")
    create_server(url, token, os.environ.get("SE_MCP_CREW_ROLE", "main")).run()


if __name__ == "__main__":
    main()
