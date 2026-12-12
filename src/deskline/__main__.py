"""Run the gateway: `uv run deskline` (or `python -m deskline`)."""

from __future__ import annotations

import argparse
import logging

import uvicorn

from deskline.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(prog="deskline")
    parser.add_argument(
        "--host", default="127.0.0.1", help="bind address (keep local; use a tunnel)"
    )
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    # Twilio's client logs every request's headers at INFO; keep the log readable.
    logging.getLogger("twilio.http_client").setLevel(logging.WARNING)
    uvicorn.run(create_app(), host=args.host, port=args.port, proxy_headers=True)


if __name__ == "__main__":
    main()
