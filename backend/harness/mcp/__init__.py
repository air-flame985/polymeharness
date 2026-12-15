"""Model Context Protocol (MCP) integration for Polyme Harness."""
from harness.mcp.client import HttpMCPClient, MCPError, StdioMCPClient, build_mcp_client
from harness.mcp.protocol import MCPServerConfig, exposed_tool_name, parse_annotations, translate_call_result
from harness.mcp.provider import MCPToolProvider, builtin_desktop_mcp_config, load_mcp_configs
from harness.mcp.server import MCPServer, image_content, text_content

__all__ = [
    "HttpMCPClient",
    "MCPError",
    "MCPServer",
    "MCPServerConfig",
    "MCPToolProvider",
    "StdioMCPClient",
    "build_mcp_client",
    "builtin_desktop_mcp_config",
    "exposed_tool_name",
    "image_content",
    "load_mcp_configs",
    "parse_annotations",
    "text_content",
    "translate_call_result",
]
