"""Observe protocol errors at the same boundary for both MCP protocol generations."""

import logging

from anyio.abc import ObjectReceiveStream, ObjectSendStream
from mcp import types
from mcp.server import MCPServer
from mcp.server.stdio import stdio_server

from plugin_logging import configure_logging


logger = logging.getLogger("remote_hello.protocol")


class LoggedInput(ObjectReceiveStream):
    def __init__(self, stream):
        self.stream = stream

    @property
    def last_context(self):
        return self.stream.last_context

    async def receive(self):
        item = await self.stream.receive()
        if isinstance(item, Exception):
            # A validation exception may contain the complete incoming frame.
            logger.error("mcp.invalid_frame", extra={"fields": {"exception_type": type(item).__name__}})
        return item

    async def aclose(self):
        await self.stream.aclose()


class LoggedOutput(ObjectSendStream):
    def __init__(self, stream):
        self.stream = stream

    async def send(self, item):
        frame = item.message
        if isinstance(frame, types.JSONRPCError):
            logger.error("mcp.request_failed", extra={"fields": {
                "request_id": frame.id, "code": frame.error.code, "diagnostic": frame.error.message,
            }})
        elif isinstance(frame, types.JSONRPCResponse) and frame.result.get("isError"):
            logger.error("mcp.tool_error_response", extra={"fields": {"request_id": frame.id}})
        await self.stream.send(item)

    async def aclose(self):
        await self.stream.aclose()


class LoggedMCPServer(MCPServer):
    async def run_stdio_async(self):
        configure_logging()
        # The pinned SDK exposes the stream pair on its low-level server. Observe
        # it here so even errors rejected before the tool dispatch are recorded.
        server = self._lowlevel_server
        async with stdio_server() as (reader, writer):
            await server.run(LoggedInput(reader), LoggedOutput(writer), server.create_initialization_options())
