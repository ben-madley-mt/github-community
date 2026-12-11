"""Run the current MoJ Technical Standard checks against live GitHub data."""

import argparse
import logging
import os
import re
import subprocess
import sys

from app.projects.repository_standards.clients.live_repository_source import (
    GitHubLiveRepositorySource,
)
from app.projects.repository_standards.models.technical_standard import (
    TechnicalStandardReportView,
)
from app.projects.repository_standards.services.github_service import GithubService
from app.projects.repository_standards.services.live_technical_standard import (
    LiveRepositoryUnavailable,
    check_live_technical_standard,
)

logger = logging.getLogger("app.repository_compliance_cli")


def repository_path(value: str) -> tuple[str, str]:
    path = value if "/" in value else f"ministryofjustice/{value}"
    if not re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", path) or path.endswith(
        ("/.", "/..")
    ):
        raise argparse.ArgumentTypeError("expected repo-name or organisation/repo-name")
    organisation, name = path.split("/")
    return organisation, name


def repository_paths(value: str) -> list[tuple[str, str]]:
    return [repository_path(entry.strip()) for entry in value.split(",")]


def github_token() -> str:
    for variable in ("GH_TOKEN", "GITHUB_TOKEN"):
        if token := os.environ.get(variable, "").strip():
            logger.debug("Using GitHub credentials from %s", variable)
            return token
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com"],
            capture_output=True,
            text=True,
            check=True,
            timeout=10,
        )
        if token := result.stdout.strip():
            logger.debug("Using the active gh login for github.com")
            return token
    except (OSError, subprocess.SubprocessError):
        pass
    raise LiveRepositoryUnavailable(
        "No GitHub credentials found. Run `gh auth login --hostname github.com` "
        "or set GH_TOKEN."
    )


def print_report(report: TechnicalStandardReportView) -> None:
    status = "COMPLIANT" if report.compliant else "NON-COMPLIANT"
    print(f"{report.organisation}/{report.name}: {status}")
    for check in report.checks:
        print(f"  {check.status.replace('_', ' ').upper():<12} {check.number}. {check.name}")
        if check.status != "pass":
            print(f"    {check.description}")
            for recommendation in check.recommendations:
                print(f"    - {recommendation}")
            print(f"    Guidance: {check.link_to_guidance}")
    print(f"{report.checks_passed}/{len(report.checks)} checks passed", flush=True)


def check_repository(organisation: str, name: str, token: str) -> int:
    collector = GithubService(organisation_name=organisation, token=token)
    try:
        report = check_live_technical_standard(
            GitHubLiveRepositorySource(collector), name
        )
    except LiveRepositoryUnavailable as error:
        print(f"{organisation}/{name}: ERROR: {error}", file=sys.stderr)
        return 2
    finally:
        collector.close()
    print_report(report)
    return 0 if report.compliant else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "repositories", type=repository_paths,
        help="comma-separated repo-name or organisation/repo-name entries",
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="also show successful collection steps on stderr"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("app").setLevel(logging.DEBUG if args.verbose else logging.NOTSET)
    logging.getLogger("app.repository_standards.collection_failures").setLevel(logging.INFO)

    try:
        token = github_token()
    except LiveRepositoryUnavailable as error:
        organisation, name = args.repositories[0]
        print(f"{organisation}/{name}: ERROR: {error}", file=sys.stderr)
        return 2

    exit_code = 0
    for organisation, name in args.repositories:
        exit_code = max(exit_code, check_repository(organisation, name, token))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
