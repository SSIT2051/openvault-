"""Apply deploy/site_configs.json to the sites table.

Run after a fresh bootstrap so the crawl knows each site's listing pattern.
Existing rows are matched by URL; missing rows are created.
"""

import argparse
import json
import pathlib

from onionvault.api import AppState


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--file", default="deploy/site_configs.json")
    args = parser.parse_args()

    entries = json.loads(pathlib.Path(args.file).read_text())
    state = AppState()
    created = updated = 0
    for entry in entries:
        existing = state.db.one("SELECT id FROM sites WHERE url = ?", (entry["url"],))
        if existing:
            state.db.update_site(
                int(existing["id"]),
                adapter=entry["adapter"],
                config=entry["config"],
                depth=entry["depth"],
                max_pages=entry["max_pages"],
                enabled=int(bool(entry["enabled"])),
            )
            updated += 1
        else:
            state.db.add_site(
                entry["url"],
                adapter=entry["adapter"],
                config=entry["config"],
                depth=entry["depth"],
                max_pages=entry["max_pages"],
                note=entry.get("note") or "",
            )
            created += 1
    print(f"updated {updated} sites, created {created}")


if __name__ == "__main__":
    main()
