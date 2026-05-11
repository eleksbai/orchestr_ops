from __future__ import annotations

import argparse
import asyncio

import uvicorn

from orchestr_ops.node.agent import run_private_agent
from orchestr_ops.node.app import create_node_app
from orchestr_ops.node.identity import default_node_id


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestr-node")
    parser.add_argument("--id")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int)
    parser.add_argument("--public-url")
    parser.add_argument("--private", action="store_true")
    parser.add_argument("--relay", default="http://127.0.0.1:9001")
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    node_id = args.id or default_node_id()
    if args.private:
        asyncio.run(run_private_agent(node_id, args.relay))
        return

    if args.port is None:
        parser.error("orchestr-node requires --port unless --private is set")
    public_url = args.public_url or f"http://{args.host}:{args.port}"
    app = create_node_app(node_id, public_url, public_enabled=True)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
