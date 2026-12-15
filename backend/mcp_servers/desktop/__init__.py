"""Standalone Windows Desktop Computer Use MCP Server."""
from mcp_servers.desktop.server import create_desktop_mcp_server
from mcp_servers.desktop.session import DesktopSession

__all__ = ["DesktopSession", "create_desktop_mcp_server"]
