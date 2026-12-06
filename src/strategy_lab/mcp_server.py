"""MCP transport for the restricted discovery service."""

from hmac import compare_digest
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .mcp_discovery import Discovery
from .paper_review import get_review, list_reviews

READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False
)


def transport_security(port: int, public_url: str | None) -> TransportSecuritySettings:
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    origins = [f"http://{host}" for host in hosts]
    if public_url is not None:
        target = urlsplit(public_url)
        if (target.scheme != "https" or not target.hostname or target.username is not None
                or target.password is not None
                or target.path != "/mcp" or target.query or target.fragment):
            raise ValueError("public MCP endpoint must be an HTTPS URL ending in /mcp")
        # Validate the port even if the terminal server binds locally.
        if target.port == 0:
            raise ValueError("invalid public MCP port")
        hosts.append(target.netloc)
        origins.append(f"https://{target.netloc}")
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)


def build_server(service: Discovery, security: TransportSecuritySettings | None = None,
                 paper_reviews: Path | None = None) -> FastMCP:
    mcp = FastMCP(
        "Strategy Lab",
        instructions=(
            "Use approved discovery snapshots and declarative strategy specifications. "
            "Discovery reports are exploratory. Published paper reviews describe historical simulation. "
            "Use the standalone workflow for confirmation and paper campaigns."
        ),
        stateless_http=True,
        json_response=True,
        max_request_body_size=65_536,
        transport_security=security,
    )

    @mcp.tool(annotations=READ, structured_output=True)
    def list_discovery_datasets() -> dict[str, Any]:
        """List discovery snapshots approved by the operator, with their coverage boundaries."""
        return {"datasets": [dataset.summary() for dataset in service.catalog.datasets.values()]}

    @mcp.tool(annotations=WRITE, structured_output=True)
    def submit_strategy_spec(spec: dict[str, Any]) -> dict[str, Any]:
        """Store a JSON grid with schema_version 1, windows (train_bars, test_bars, validation_folds,
        gap_bars), and families (rule, hypothesis, lookbacks). Rules are momentum, breakout, mean_reversion.
        """
        return service.submit(spec)

    @mcp.tool(annotations=WRITE, structured_output=True)
    def start_discovery_run(snapshot_id: str, spec_id: str) -> dict[str, Any]:
        """Start a bounded walk-forward run or return the existing run for the same inputs."""
        return service.start(snapshot_id, spec_id)

    @mcp.tool(annotations=READ, structured_output=True)
    def get_discovery_run(run_id: str) -> dict[str, Any]:
        """Read run status and the discovery summary. A pending run can be retried with its original inputs."""
        return service.run_status(run_id)

    @mcp.tool(annotations=READ, structured_output=True)
    def get_trial_page(run_id: str, fold: int, offset: int = 0, limit: int = 20) -> dict[str, Any]:
        """Read a page of up to 50 candidate trials for a zero-based fold in a completed run."""
        return service.trials(run_id, fold, offset, limit)

    if paper_reviews is not None:
        @mcp.tool(annotations=READ, structured_output=True)
        def list_paper_reviews(offset: int = 0, limit: int = 20) -> dict[str, Any]:
            """List operator-published paper summaries. Use next_offset for additional pages."""
            return list_reviews(paper_reviews, offset, limit)

        @mcp.tool(annotations=READ, structured_output=True)
        def get_paper_review(review_id: str) -> dict[str, Any]:
            """Read one published historical paper report, including its data cutoff and review blockers."""
            return get_review(paper_reviews, review_id)

    return mcp


class StaticBearer:
    """Require an operator-provisioned bearer token on HTTP requests."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        if len(token) < 32 or not token.isascii() or not token.isprintable() or any(c.isspace() for c in token):
            raise ValueError("set STRATEGY_LAB_MCP_TOKEN to a random ASCII token of at least 32 characters")
        self.app = app
        self.token = token.encode("ascii")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            values = [value for key, value in scope["headers"] if key.lower() == b"authorization"]
            scheme, _, credential = values[0].partition(b" ") if len(values) == 1 else (b"", b"", b"")
            if scheme.lower() != b"bearer" or not compare_digest(credential, self.token):
                response = JSONResponse(
                    {"error": "valid bearer token required"}, status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def serve(service: Discovery, *, transport: str, port: int, public_url: str | None, token: str,
          paper_reviews: Path | None = None) -> None:
    if transport == "stdio":
        if public_url is not None:
            raise ValueError("a public URL applies only to streamable HTTP")
        build_server(service, paper_reviews=paper_reviews).run(transport="stdio")
    else:
        security = transport_security(port, public_url)
        app = StaticBearer(build_server(service, security, paper_reviews).streamable_http_app(), token)
        uvicorn.run(app, host="127.0.0.1", port=port, proxy_headers=False)
