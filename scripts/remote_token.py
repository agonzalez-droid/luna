#!/usr/bin/env python3
"""Mint a token for Luna's remote MCP face and print the two .env lines to paste.

    python scripts/remote_token.py

Nothing is written: you paste the lines into .env yourself (same rule as every secret here),
then restart Luna. The token is 48 URL-safe characters; the face refuses anything under 32.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from luna.tools.remote import mint_token  # noqa: E402

if __name__ == "__main__":
    print("LUNA_REMOTE=1")
    print(f"LUNA_REMOTE_TOKEN={mint_token()}")
