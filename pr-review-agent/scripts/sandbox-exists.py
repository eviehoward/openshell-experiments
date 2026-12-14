#!/usr/bin/env python3
"""Check every OpenShell sandbox page, failing closed on gateway errors."""

import json
import subprocess
import sys


def main():
    gateway, name = sys.argv[1:]
    token = ""
    seen = set()
    while True:
        args = (["openshell"] if gateway == "openshell" else ["bash", gateway])
        args += ["sandbox", "list", "-o", "json"]
        if token:
            args += ["--page-token", token]
        page = json.loads(subprocess.check_output(args, text=True))
        sandboxes = page["sandboxes"]
        next_token = page["next_page_token"]
        if not isinstance(sandboxes, list) or not isinstance(next_token, str):
            raise ValueError("Invalid sandbox list response")
        if any(sandbox["name"] == name for sandbox in sandboxes):
            print("present")
            return
        if not next_token:
            print("absent")
            return
        if next_token in seen:
            raise ValueError("Repeated sandbox continuation token")
        seen.add(next_token)
        token = next_token


if __name__ == "__main__":
    main()
