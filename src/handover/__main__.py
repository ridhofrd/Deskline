"""Run the gateway: `uv run handover` (or `python -m handover`)."""

from __future__ import annotations

import argparse
import logging

import uvicorn

from handover.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="handover")
    parser.add_argument(
        "--host", default="127.0.0.1", help="bind address (keep local; use a tunnel)"
    )
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True)


if __name__ == "__main__":
    main()
