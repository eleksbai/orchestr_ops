from __future__ import annotations

import argparse
import asyncio

import uvicorn

from orchestr_ops.node.agent import run_private_agent
from orchestr_ops.node.app import create_node_app
from orchestr_ops.node.identity import default_node_id
from orchestr_ops.operations import write_default_commands_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestr-node")
    parser.add_argument("--id")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int)
    parser.add_argument("--public-url")
    parser.add_argument("--private", action="store_true")
    parser.add_argument("--relay", default="http://127.0.0.1:9001")
    parser.add_argument("--commands-config", default="config/commands.json")
    parser.add_argument("--security-config", default="config/security.json")
    return parser


def build_init_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestr-node init-commands")
    parser.add_argument("--path", default="config/commands.json")
    parser.add_argument("--force", action="store_true")
    return parser


def main() -> None:
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "init-commands":
        args = build_init_parser().parse_args(sys.argv[2:])
        path = write_default_commands_config(args.path, force=args.force)
        print(f"Created commands config: {path}")
        return

    parser = build_parser()
    args = parser.parse_args()
    node_id = args.id or default_node_id()
    if args.private:
        asyncio.run(run_private_agent(node_id, args.relay, args.commands_config, args.security_config))
        return

    if args.port is None:
        parser.error("orchestr-node requires --port unless --private is set")
    public_url = args.public_url or f"http://{args.host}:{args.port}"
    app = create_node_app(
        node_id,
        public_url,
        public_enabled=True,
        commands_config_path=args.commands_config,
        security_config_path=args.security_config,
    )
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
