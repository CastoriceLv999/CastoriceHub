"""Minimal loopback MCP service for testing custom tool discovery and one-time approval."""
import argparse

from mcp.server.mcpserver import MCPServer

service = MCPServer('Castorice example')


@service.tool()
def add(a: int, b: int) -> str:
    """Add two integers and return the sum."""
    return str(a + b)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=19091)
    port = parser.parse_args().port
    if not 1024 <= port <= 65535:
        parser.error('Choose a port between 1024 and 65535.')
    print(f'Local MCP example at http://127.0.0.1:{port}/mcp. Press Ctrl+C to stop.')
    service.run(transport='streamable-http', host='127.0.0.1', port=port)
