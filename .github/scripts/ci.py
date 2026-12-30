"""Deterministic pytest sharding for offline CI (no pytest-xdist required)."""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys


VERBOSITY_FLAGS = {"-q", "-qq", "-qqq", "--quiet", "-v", "-vv", "--verbose"}


def collect_node_ids(runner: list[str]) -> list[str]:
    """Ask pytest for its full node-ID list using the given runner command."""
    base = [arg for arg in runner if arg not in VERBOSITY_FLAGS]
    proc = subprocess.run(
        [*base, "--collect-only", "-q"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip().startswith("tests/") and "::" in line
    ]


def shard(node_ids: list[str], shards: int, index: int) -> list[str]:
    """Assign each node ID by SHA-256 modulo so shards are stable and reproducible."""
    if shards < 1 or not 0 <= index < shards:
        raise ValueError(f"invalid shard spec: index={index}, shards={shards}")
    return [
        node
        for node in node_ids
        if int(hashlib.sha256(node.encode("utf-8")).hexdigest(), 16) % shards == index
    ]


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if "--" in raw:
        pos = raw.index("--")
        opts, runner = raw[:pos], raw[pos + 1 :]
    else:
        opts, runner = raw, []

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    shards_cmd = sub.add_parser("shards", help="run one deterministic pytest shard")
    shards_cmd.add_argument("--shards", type=int, required=True)
    shards_cmd.add_argument("--index", type=int, required=True)
    shards_cmd.add_argument("--list", action="store_true", help="print node IDs without running")
    args = parser.parse_args(opts)

    if not runner:
        runner = [sys.executable, "-m", "pytest", "-q"]
    chosen = shard(collect_node_ids(runner), args.shards, args.index)
    if args.list:
        print("\n".join(chosen))
        return 0
    if not chosen:
        print(f"shard {args.index}/{args.shards}: no tests", file=sys.stderr)
        return 0
    print(f"shard {args.index}/{args.shards}: {len(chosen)} tests", file=sys.stderr)
    return subprocess.call([*runner, *chosen])


if __name__ == "__main__":
    raise SystemExit(main())
