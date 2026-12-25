import argparse
import os
import pathlib

from onionvault.api import AppState


def main() -> None:
    parser = argparse.ArgumentParser(description="Import the cloud catalogue into the local DB")
    parser.add_argument("--source", default="turso", choices=["turso", "supabase"])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--token-file", default="", help="file holding the Turso database JWT")
    args = parser.parse_args()

    state = AppState()
    token = os.environ.get("OV_TURSO_TOKEN") or ""
    if not token and args.token_file:
        token = pathlib.Path(args.token_file).read_text().strip()
    if token:
        state.settings.set("turso_token", token)

    result = state.cloud.bootstrap(source=args.source, limit=args.limit)
    print("bootstrap:", result)
    print("media_total:", state.db.media_total())
    print("hosts:", state.db.stats()["media_hosts"])
    print("coverage:", state.db.catalogue_coverage())


if __name__ == "__main__":
    main()
