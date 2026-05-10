from __future__ import annotations

import argparse
import asyncio
import multiprocessing
import time

import uvicorn

from .brain import create_brain_app
from .node import create_node_app, run_private_agent


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestr-ops")
    sub = parser.add_subparsers(dest="command", required=True)

    brain = sub.add_parser("brain")
    brain.add_argument("--entry", default="http://127.0.0.1:9001")
    brain.add_argument("--host", default="127.0.0.1")
    brain.add_argument("--port", type=int, default=8000)

    node = sub.add_parser("node")
    node.add_argument("--id", required=True)
    node.add_argument("--host", default="127.0.0.1")
    node.add_argument("--port", type=int)
    node.add_argument("--public-url")
    node.add_argument("--private", action="store_true")
    node.add_argument("--relay", default="http://127.0.0.1:9001")

    demo = sub.add_parser("demo")
    demo.add_argument("--host", default="127.0.0.1")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.command == "brain":
        app = create_brain_app(args.entry)
        uvicorn.run(app, host=args.host, port=args.port)
    elif args.command == "node" and args.private:
        asyncio.run(run_private_agent(args.id, args.relay))
    elif args.command == "node":
        if args.port is None:
            build_parser().error("node requires --port unless --private is set")
        public_url = args.public_url or f"http://{args.host}:{args.port}"
        app = create_node_app(args.id, public_url, public_enabled=True)
        uvicorn.run(app, host=args.host, port=args.port)
    elif args.command == "demo":
        run_demo(args.host)


def run_demo(host: str) -> None:
    processes = [
        multiprocessing.Process(target=_run_node, args=("relay-a", host, 9001)),
        multiprocessing.Process(target=_run_private, args=("private-b", "http://127.0.0.1:9001")),
        multiprocessing.Process(target=_run_private, args=("private-c", "http://127.0.0.1:9001")),
        multiprocessing.Process(target=_run_brain, args=("http://127.0.0.1:9001", host, 8000)),
    ]
    try:
        processes[0].start()
        time.sleep(1.0)
        for process in processes[1:]:
            process.start()
        print("Demo running:")
        print("  Brain: http://127.0.0.1:8000")
        print("  Relay: http://127.0.0.1:9001")
        print("Press Ctrl+C to stop.")
        for process in processes:
            process.join()
    except KeyboardInterrupt:
        for process in processes:
            process.terminate()
        for process in processes:
            process.join()


def _run_brain(entry: str, host: str, port: int) -> None:
    uvicorn.run(create_brain_app(entry), host=host, port=port, log_level="warning")


def _run_node(node_id: str, host: str, port: int) -> None:
    uvicorn.run(create_node_app(node_id, f"http://127.0.0.1:{port}", True), host=host, port=port, log_level="warning")


def _run_private(node_id: str, relay: str) -> None:
    asyncio.run(run_private_agent(node_id, relay))
