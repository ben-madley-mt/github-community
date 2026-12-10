"""Print MoJ Technical Standard results for a list of repositories."""

import argparse
import json
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import urlopen


BASE_URL = "https://github-community.service.justice.gov.uk/repository-standards"
RULE_LABELS = {"true": "PASS", "false": "FAIL", "not_checked": "NOT CHECKED"}


def repository_path(entry: str) -> str:
    path = entry if "/" in entry else f"ministryofjustice/{entry}"
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", path) or path.endswith(
        ("/.", "/..")
    ):
        raise ValueError("expected repo-name or organisation/repo-name")
    return path


def print_report(repository: str) -> None:
    with urlopen(f"{BASE_URL}/api/{repository}/status", timeout=15) as response:
        status = json.load(response)

    if (
        not isinstance(status, dict)
        or status.get("compliant") not in ("true", "false")
        or not isinstance(status.get("rules"), dict)
        or any(
            not isinstance(value, str) or value not in RULE_LABELS
            for value in status["rules"].values()
        )
    ):
        raise ValueError("unexpected response from the compliance API")

    result = "COMPLIANT" if status["compliant"] == "true" else "NON-COMPLIANT"
    print(f"{repository}: {result}")
    for rule, value in status["rules"].items():
        print(f"  {RULE_LABELS[value]:<12} {rule}")
    print(f"  Report: {BASE_URL}/technical-standard/repositories/{repository}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repos",
        type=argparse.FileType("r", encoding="utf-8-sig"),
        help="file with one repo name or organisation/repo per line; use - for stdin",
    )
    args = parser.parse_args()
    source = args.repos
    had_errors = False
    found_entries = False
    try:
        for line in source:
            entry = line.strip()
            if not entry or entry.startswith("#"):
                continue
            found_entries = True
            try:
                print_report(repository_path(entry))
            except HTTPError as error:
                message = "no report found" if error.code == 404 else f"HTTP {error.code}"
                print(f"{entry}: ERROR: {message}", file=sys.stderr)
                had_errors = True
            except (URLError, TimeoutError, ValueError) as error:
                print(f"{entry}: ERROR: {error}", file=sys.stderr)
                had_errors = True
    except (OSError, UnicodeError) as error:
        parser.exit(1, f"Could not read repository list: {error}\n")
    finally:
        if source is not sys.stdin:
            source.close()
    if not found_entries:
        parser.error("the repository list is empty")
    return int(had_errors)


if __name__ == "__main__":
    sys.exit(main())
