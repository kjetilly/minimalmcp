"""Validate JSON-RPC framing and log both MCP protocol generations on stdio."""

import json
import logging
import sys
from pathlib import Path

import anyio
from anyio.abc import ObjectSendStream
from jsonschema import Draft202012Validator
from mcp import types
from mcp.server import MCPServer
from mcp.server.stdio import stdio_server
from mcp.shared.inbound import (
    CLIENT_CAPABILITIES_META_KEY, PROTOCOL_VERSION_META_KEY,
    InboundLadderRejection, classify_inbound_request,
)
from mcp.shared.message import SessionMessage

from plugin_logging import configure_logging


logger = logging.getLogger("remote_hello.protocol")
REVISION = "2026-07-28"


def client_request_validators():
    schema = json.loads(Path(__file__).with_name(f"mcp-{REVISION}.schema.json").read_bytes())
    definitions = schema["$defs"]
    validators = {}
    for choice in definitions["ClientRequest"]["anyOf"]:
        name = choice["$ref"].rsplit("/", 1)[-1]
        method = definitions[name]["properties"]["method"]["const"]
        validators[method] = Draft202012Validator({"$defs": definitions, **choice})
    return validators


REQUEST_VALIDATORS = client_request_validators()


def reject_json_constant(_value):
    raise ValueError("Non-finite numbers are not JSON")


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

    async def reject(self, request_id, code, message, data=None):
        details = types.ErrorData(code=code, message=message)
        if data is not None:
            details.data = data
        frame = types.JSONRPCError(jsonrpc="2.0", id=request_id, error=details)
        if request_id is None:
            # The July error schema omits id when the request cannot be identified.
            frame.model_fields_set.discard("id")
        await self.send(SessionMessage(frame))


async def forward_stdin(lines, output):
    """Reject bad frames before the SDK can drop one or select a protocol era."""
    opening = True
    async with lines:
        async for line in anyio.wrap_file(sys.stdin.buffer):
            try:
                frame = json.loads(line.decode("utf-8"), parse_constant=reject_json_constant)
            except (ValueError, RecursionError):
                logger.error("mcp.invalid_frame")
                await output.reject(None, types.PARSE_ERROR, "Invalid JSON")
                continue

            request_id = frame.get("id") if isinstance(frame, dict) else None
            if type(request_id) not in (str, int):
                request_id = None
            if not isinstance(frame, dict) or frame.get("jsonrpc") != "2.0":
                logger.error("mcp.invalid_frame")
                await output.reject(request_id, types.INVALID_REQUEST, "Expected a JSON-RPC 2.0 object")
                continue

            # Replies belong to the SDK (legacy clients can answer server requests).
            if "method" not in frame and ("result" in frame or "error" in frame):
                model = types.JSONRPCError if "error" in frame else types.JSONRPCResponse
                try:
                    if "error" in frame and "result" in frame:
                        raise ValueError("Ambiguous response")
                    model.model_validate(frame, strict=True)
                except ValueError:
                    logger.error("mcp.invalid_frame")
                else:
                    await lines.send(line)
                continue
            if (not isinstance(frame.get("method"), str) or ("id" in frame and request_id is None)
                    or "result" in frame or "error" in frame):
                logger.error("mcp.invalid_frame")
                await output.reject(request_id, types.INVALID_REQUEST, "Invalid JSON-RPC request")
                continue
            params = frame.get("params", {})
            if not isinstance(params, dict):
                logger.error("mcp.invalid_frame")
                if request_id is not None:  # Notifications never receive replies.
                    await output.reject(request_id, types.INVALID_PARAMS, "params must be an object")
                continue

            meta = params.get("_meta")
            if opening and request_id is not None:
                marked = isinstance(meta, dict) and (
                    PROTOCOL_VERSION_META_KEY in meta or CLIENT_CAPABILITIES_META_KEY in meta
                )
                if marked or frame["method"] not in ("initialize", "ping"):
                    route = classify_inbound_request(frame)
                    if isinstance(route, InboundLadderRejection):
                        await output.reject(request_id, route.code, route.message, route.data)
                        continue
                    if frame["method"] == "initialize":
                        await output.reject(request_id, types.METHOD_NOT_FOUND, "Unknown method: initialize")
                        continue
            if request_id is not None:
                if isinstance(meta, dict) and meta.get(PROTOCOL_VERSION_META_KEY) == REVISION:
                    validator = REQUEST_VALIDATORS.get(frame["method"])
                    if validator is not None and not validator.is_valid(frame):
                        await output.reject(request_id, types.INVALID_PARAMS,
                                            "Invalid request parameters for " + frame["method"])
                        continue
                opening = False
            await lines.send(line)


class LoggedMCPServer(MCPServer):
    async def run_stdio_async(self):
        configure_logging()
        server = self._lowlevel_server
        sender, lines = anyio.create_memory_object_stream[bytes](0)
        async with lines, stdio_server(stdin=lines) as (reader, writer), anyio.create_task_group() as tasks:
            output = LoggedOutput(writer)
            tasks.start_soon(forward_stdin, sender, output)
            await server.run(reader, output, server.create_initialization_options())
