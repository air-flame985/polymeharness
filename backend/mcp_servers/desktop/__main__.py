"""Entry point: `python -m mcp_servers.desktop` (JSON-RPC 2.0 over stdio)."""
from mcp_servers.desktop.server import create_desktop_mcp_server


def main() -> None:
    create_desktop_mcp_server().run_stdio()


if __name__ == "__main__":
    main()
