"""Manage OpenQuantLab MCP identities without displaying their credentials."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from tempfile import NamedTemporaryFile

os.umask(0o077)
directory = Path("/etc/openquantlab-mcp")
index = directory / "tokens.json"
NAME = re.compile(r"[a-z][a-z0-9-]{0,47}")


def save(entries):
    with NamedTemporaryFile(dir=directory, prefix="tokens-", delete=False) as output:
        temp = Path(output.name)
        output.write((json.dumps(entries, indent=2) + "\n").encode())
    temp.replace(index)


def add(entries, name, role):
    if not NAME.fullmatch(name) or any(item["name"] == name for item in entries):
        raise SystemExit("Name must be unique and use lowercase letters, dashes and numbers")
    path = directory / f"{name}.token"
    token = secrets.token_urlsafe(36)
    with path.open("x", encoding="utf-8") as output:
        output.write(token + "\n")
    entries.append({"name": name, "role": role, "sha256": hashlib.sha256(token.encode()).hexdigest()})
    try:
        save(entries)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    print(f"Credential saved privately at {path}")


def main():
    parser = argparse.ArgumentParser()
    subcommands = parser.add_subparsers(dest="command")
    create = subcommands.add_parser("add")
    create.add_argument("name")
    create.add_argument("role", choices=("user", "superadmin"))
    revoke = subcommands.add_parser("revoke")
    revoke.add_argument("name")
    subcommands.add_parser("list")
    args = parser.parse_args()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if args.command is None:
        if not index.exists():
            entries = []
            for name, role in (("local-user", "user"), ("local-superadmin", "superadmin")):
                add(entries, name, role)
        return
    entries = json.loads(index.read_text(encoding="utf-8"))
    if args.command == "add":
        add(entries, args.name, args.role)
    elif args.command == "revoke":
        kept = [item for item in entries if item["name"] != args.name]
        if not NAME.fullmatch(args.name) or len(kept) == len(entries):
            raise SystemExit("Unknown identity")
        save(kept)
        (directory / f"{args.name}.token").unlink(missing_ok=True)
    else:
        for item in entries:
            print(item["name"], item["role"])


if __name__ == "__main__":
    main()
