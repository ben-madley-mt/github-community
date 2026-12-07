import logging
from contextlib import nullcontext
from time import perf_counter
from typing import List

from sentry_sdk.crons import monitor

from app.app import create_app
from app.projects.repository_standards.models.repository_info import RepositoryInfo
from app.projects.repository_standards.config.collection_config import (
    parse_organisation_installations,
)
from app.projects.repository_standards.repositories.asset_repository import (
    AssetRepository,
)
from app.projects.repository_standards.repositories.owner_repository import (
    OwnerRepository,
)
from app.projects.repository_standards.services.owner_service import (
    OwnerService,
)
from app.projects.repository_standards.services.asset_service import AssetService
from app.projects.repository_standards.services.github_service import GithubService
from app.shared.config.app_config import app_config
from app.shared.config.logging_config import configure_logging

logger = logging.getLogger(__name__)


def contains_one_or_more(values: list[str], lists_to_check: list[list[str]]) -> bool:
    found = False

    for value in values:
        for list_to_check in lists_to_check:
            if value in list_to_check:
                found = True

    return found


def _resolve_owners(owners_config, owner_service: OwnerService, organisation: str):
    resolved = []
    for owner_config in owners_config:
        if owner_config.config.organisation != organisation:
            continue
        owners = owner_service.find_by_name(owner_config.name)
        if not owners:
            logger.error(f"Owner [ {owner_config.name} ] not found")
            continue
        resolved.append((owner_config, owners[0]))
    return resolved


def _relationship_type(repository: RepositoryInfo, owner_config) -> str | None:
    if contains_one_or_more(
        owner_config.config.teams,
        [
            repository.access.teams_with_admin,
            repository.access.teams_with_admin_parents,
        ],
    ):
        return "ADMIN_ACCESS"
    repository_name_starts_with_prefix = (
        repository.basic.name.startswith(owner_config.config.prefix)
        if owner_config.config.prefix
        else False
    )
    if (
        contains_one_or_more(
            owner_config.config.teams,
            [repository.access.teams, repository.access.teams_parents],
        )
        or repository_name_starts_with_prefix
    ):
        return "OTHER"
    return None


def _save_batch(
    repositories: List[RepositoryInfo], owners, asset_service: AssetService
):
    for repository in repositories:
        logger.debug(f"Mapping Repository [ {repository.basic.name} ]")
        asset = asset_service.update_asset_by_name(
            repository.basic.name,
            repository.to_dict(),
            organisation=repository.basic.organisation,
        )
        for owner_config, owner in owners:
            if repository.basic.organisation != owner_config.config.organisation:
                continue
            relationship = _relationship_type(repository, owner_config)
            if relationship:
                asset_service.update_relationships_with_owner(asset, owner, relationship)


def _remove_stale(
    asset_service: AssetService, organisation: str, visibility: str,
    failed_repositories: list[str],
):
    # Repositories that errored keep their previous snapshot rather than being
    # treated as stale.
    asset_service.remove_stale_assets([organisation], visibility, failed_repositories)
    asset_service.remove_stale_relationships([organisation], visibility, failed_repositories)


def main():
    configure_logging(app_config.logging_level)
    logger.info("Running...")

    asset_service = AssetService(AssetRepository())
    owner_service = OwnerService(OwnerRepository())
    installations = parse_organisation_installations(
        app_config.github.repository_standards_orgs,
        app_config.github.app.installation_id,
    )
    owners_config = owner_service.find_all()
    if not owners_config:
        logger.info("No owners found; collected repositories will remain unowned")

    repository_count = 0
    collection_seconds = 0.0
    mapping_seconds = 0.0
    visibility = app_config.github.repository_visibility
    for installation in installations:
        remaining_limit = max(0, app_config.github.repository_limit - repository_count)
        if remaining_limit == 0:
            logger.warning(
                "Repository limit reached before collecting organization=%s",
                installation.organisation,
            )
            break
        logger.info("Organization collection starting: organisation=%s", installation.organisation)
        owners = _resolve_owners(owners_config, owner_service, installation.organisation)
        saved = {"repositories": 0, "seconds": 0.0}

        def save_batch(batch: List[RepositoryInfo]):
            batch_started = perf_counter()
            _save_batch(batch, owners, asset_service)
            saved["repositories"] += len(batch)
            saved["seconds"] += perf_counter() - batch_started
            logger.info(
                "Saved batch: organisation=%s batch=%s saved=%s",
                installation.organisation, len(batch), saved["repositories"],
            )

        collection_started = perf_counter()
        github_service = GithubService(
            app_config.github.app.client_id,
            app_config.github.app.private_key,
            installation.installation_id,
            organisation_name=installation.organisation,
        )
        repositories = github_service.get_repositories(
            workers=app_config.github.collection_workers,
            visibility=visibility,
            limit=remaining_limit,
            on_batch=save_batch,
            batch_size=app_config.github.collection_batch_size,
        )
        failed_repositories = list(github_service.failed_repositories)
        attempted_count = len(repositories) + len(failed_repositories)
        collection_elapsed = perf_counter() - collection_started - saved["seconds"]
        collection_seconds += collection_elapsed
        repository_count += attempted_count
        collection_complete = attempted_count < remaining_limit
        if not collection_complete:
            logger.warning(
                "Repository cap reached for organisation=%s; skipping stale cleanup",
                installation.organisation,
            )
        logger.info(
            "Organization collection complete: organisation=%s repositories=%s elapsed=%.2fs",
            installation.organisation, len(repositories), collection_elapsed,
        )
        cleanup_started = perf_counter()
        if collection_complete:
            _remove_stale(
                asset_service, installation.organisation, visibility, failed_repositories
            )
        mapping_elapsed = saved["seconds"] + perf_counter() - cleanup_started
        mapping_seconds += mapping_elapsed
        logger.info(
            "Organization save complete: organisation=%s repositories=%s cleanup=%s elapsed=%.2fs",
            installation.organisation, saved["repositories"], collection_complete, mapping_elapsed,
        )

    logger.info(
        "Collection phase complete: repositories=%s workers=%s elapsed=%.2fs",
        repository_count, app_config.github.collection_workers, collection_seconds,
    )
    logger.info("Mapping and cleanup complete: elapsed=%.2fs", mapping_seconds)
    logger.info("Complete!")


def _sentry_monitor():
    """Reports start/finish check-ins so Sentry alerts on failed, overrunning or
    missed runs. A no-op when Sentry is not configured."""
    if not app_config.sentry.cron_schedule:
        return nullcontext()
    return monitor(
        monitor_slug="map-github-repositories-to-owners-job",
        monitor_config={
            "schedule": {"type": "crontab", "value": app_config.sentry.cron_schedule},
            "timezone": "UTC",
            "checkin_margin": 10,
            "max_runtime": app_config.sentry.cron_max_runtime_minutes,
            "failure_issue_threshold": 1,
            "recovery_threshold": 1,
        },
    )


if __name__ == "__main__":
    app = create_app()
    with app.app_context(), _sentry_monitor():
        main()
