from __future__ import annotations

import argparse
import sys

import uvicorn

from orchestr_ops.brain.app import create_brain_app
from orchestr_ops.llm import write_default_llm_config


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestr-brain")
    parser.add_argument("--entry", default="http://127.0.0.1:9001")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--db-path", default="var/orchestr_ops.sqlite3")
    parser.add_argument("--llm-config", default="config/llm.json")
    return parser


def build_init_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="orchestr-brain init-config")
    parser.add_argument("--path", default="config/llm.json")
    parser.add_argument("--force", action="store_true")
    return parser


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "init-config":
        args = build_init_parser().parse_args(sys.argv[2:])
        path = write_default_llm_config(args.path, force=args.force)
        print(f"Created LLM config: {path}")
        return

    args = build_parser().parse_args()
    app = create_brain_app(args.entry, args.db_path, args.llm_config)
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
