#!/bin/sh
# Smoke test: initialize + tools/list + tools/call (demo fixture, no key).
# Run from the repo root: sh examples/mcp-smoke.sh
printf '%s\n' \
'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"1.0"}}}' \
'{"jsonrpc":"2.0","method":"notifications/initialized"}' \
'{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
'{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"preflight_check","arguments":{"mint":"DemoMint1111111111111111111111111111111","side":"buy","size_usd":500,"demo":true}}}' \
'{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"max_safe_size","arguments":{"mint":"DemoMint1111111111111111111111111111111","demo":true}}}' \
| python3 mcp_server.py
