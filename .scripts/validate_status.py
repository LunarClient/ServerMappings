"""
This module validates the status of Minecraft servers within ServerMappings using the latest
pings recorded by serverpinger.mcstats.com.
"""

import argparse

import requests
from utils import get_all_servers

TRACKED_URL = "https://serverpinger.mcstats.com/servers/tracked"


def main():
    """
    Main function to parse arguments and report each server's latest ping.
    """
    parser = argparse.ArgumentParser()
    parser.add_argument("--servers_dir", required=True, type=str)
    parser.add_argument("--inactive_file", required=True, type=str)
    args = parser.parse_args()

    # Load server mappings JSON
    servers = sorted(get_all_servers(args.servers_dir, args.inactive_file, False), key=lambda s: s["id"])

    response = requests.get(TRACKED_URL, timeout=30)
    response.raise_for_status()
    tracked = {server["server_mappings_id"]: server["last_ping"] for server in response.json()["servers"]}

    failed = 0
    untracked = 0
    for server in servers:
        if server["id"] not in tracked:
            untracked += 1
            print("\u2753", f"{server['name']} is not tracked by the server pinger")
            continue

        last_ping = tracked[server["id"]]
        if last_ping:
            print("\u2705", f"Succesfully pinged {server['name']}")
            print(
                f"    {last_ping['online_players']}/{last_ping.get('max_players') or '?'} players "
                f"at {last_ping['recorded_at']}"
            )
        else:
            failed += 1
            print("\u274C", f"Failed to ping {server['name']} at {server['primaryAddress']}")

    print(
        f"\n{len(servers) - failed - untracked}/{len(servers)} servers answered, "
        f"{failed} failed, {untracked} not tracked"
    )


if __name__ == "__main__":
    main()
