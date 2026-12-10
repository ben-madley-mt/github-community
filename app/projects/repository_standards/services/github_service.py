import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock, local
from time import perf_counter
from typing import Callable, List

from github import Auth, Github, GithubException, RateLimitExceededException
from github.Repository import Repository
from github.Team import Team

from app.projects.repository_standards.clients.github_client import (
    retries_github_rate_limit_exception_at_next_reset_once,
    GitHubApiError,
    GitHubClient,
)
from app.shared.services.github_app_client import (
    GitHubRequestCoordinator,
    CoordinatedGithubRetry,
)
from app.projects.repository_standards.models.repository_info import (
    RepositoryInfo,
    RepositoryInfoFactory,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_FAILURE_RATIO = 0.02
DEFAULT_IGNORED_TEAMS = (
    "organisation-security-auditor",
    "organisation-security-auditor-external",
    "organisation-security-auditor-architects",
)


class RepositoryCollectionError(RuntimeError):
    pass


class _BatchBuffer:
    """Hands collected repositories to a callback in fixed-size batches so the
    caller can persist progress before the whole organisation is collected."""

    def __init__(
        self, on_batch: Callable[[List[RepositoryInfo]], None] | None, batch_size: int
    ) -> None:
        if batch_size < 1:
            raise ValueError("GitHub collection batch size must be at least 1")
        self._on_batch = on_batch
        self._batch_size = batch_size
        self._pending: List[RepositoryInfo] = []

    def add(self, repository: RepositoryInfo) -> None:
        if self._on_batch is None:
            return
        self._pending.append(repository)
        if len(self._pending) >= self._batch_size:
            self.flush()

    def flush(self) -> None:
        if not self._pending:
            return
        batch, self._pending = self._pending, []
        self._on_batch(batch)


class GithubService:
    def __init__(
        self,
        app_client_id: str = "",
        app_private_key: str = "",
        app_installation_id: int = 0,
        request_coordinator: GitHubRequestCoordinator | None = None,
        organisation_name: str = "ministryofjustice",
        *,
        token: str | None = None,
    ) -> None:
        self._credentials = (app_client_id, app_private_key, app_installation_id)
        self._token = token
        self._request_coordinator = request_coordinator or GitHubRequestCoordinator()
        self.organisation_name = organisation_name
        self.failed_repositories: list[str] = []
        self._max_failures = 0
        if token is None:
            app_auth = Auth.AppAuth(app_client_id, app_private_key)
            auth = app_auth.get_installation_auth(app_installation_id)
        else:
            auth = Auth.Token(token)
        self.github_client_core_api: Github = Github(
            auth=auth,
            retry=CoordinatedGithubRetry(
                self._request_coordinator, total=3, backoff_factor=1
            ),
        )
        self.github_client = GitHubClient(
            app_client_id=app_client_id,
            app_private_key=app_private_key,
            app_installation_id=app_installation_id,
            org=self.organisation_name,
            request_coordinator=self._request_coordinator,
            token=token,
        )

    def _new_worker_service(self):
        return GithubService(
            *self._credentials,
            request_coordinator=self._request_coordinator,
            organisation_name=self.organisation_name,
            token=self._token,
        )

    def close(self) -> None:
        try:
            self.github_client_core_api.close()
        finally:
            self.github_client.close()

    @staticmethod
    def _is_collectable(repository: Repository) -> bool:
        return not (repository.archived or repository.fork)

    def _find_repository(self, repo_name: str) -> Repository:
        return self.github_client_core_api.get_organization(
            self.organisation_name
        ).get_repo(name=repo_name)

    def get_repository(self, repo_name: str) -> RepositoryInfo | None:
        repository = self.github_client_core_api.get_repo(
            f"{self.organisation_name}/{repo_name}"
        )
        if not self._is_collectable(repository):
            return None
        return self._collect_repository(
            repository, list(DEFAULT_IGNORED_TEAMS), {}, {}, allow_partial_access=True
        )

    @retries_github_rate_limit_exception_at_next_reset_once
    def __get_all_parents_team_names_of_team(
        self, team: Team, team_parent_cache: dict[str, List[str]]
    ) -> list[str]:
        if team.slug in team_parent_cache:
            logging.debug("Teams parents cache hit!")
            return team_parent_cache[team.slug]

        parents = []
        team_to_check = team

        while team_to_check and team_to_check.parent:
            parent_slug = team_to_check.parent.slug
            parents.append(parent_slug)
            team_to_check = team_to_check.parent

        team_parent_cache[team.slug] = parents
        return parents

    @retries_github_rate_limit_exception_at_next_reset_once
    def __get_teams_with_access(
        self,
        repository: Repository,
        teams_to_ignore: List[str],
        team_parent_cache: dict[str, List[str]],
    ) -> tuple[list[str], list[str], list[str], list[str]]:
        teams_with_admin_access = []
        teams_with_admin_access_parents = []
        teams_with_any_access = []
        teams_with_any_access_parents = []

        for team in list(repository.get_teams()):
            logger.debug(f"Processing Team: [ {team.slug} ]")
            if team.slug in teams_to_ignore:
                logging.debug("Team specified to ignore, skipping...")
                continue
            permissions = team.permissions
            team_parents = self.__get_all_parents_team_names_of_team(
                team, team_parent_cache
            )
            if permissions and permissions.admin:
                teams_with_admin_access.append(team.slug)
                teams_with_admin_access_parents.extend(team_parents)
            if permissions and (
                permissions.admin
                or permissions.maintain
                or permissions.push
                or permissions.pull
                or permissions.triage
            ):
                teams_with_any_access.append(team.slug)
                teams_with_any_access_parents.extend(team_parents)
        return (
            teams_with_admin_access,
            teams_with_admin_access_parents,
            teams_with_any_access,
            teams_with_any_access_parents,
        )

    @retries_github_rate_limit_exception_at_next_reset_once
    def _collect_repository(
        self, repo, teams_to_ignore, team_parent_cache, team_maintainer_count_cache,
        *, allow_partial_access: bool = False,
    ) -> RepositoryInfo:
        started = perf_counter()
        teams_available = True
        try:
            teams = self.__get_teams_with_access(repo, teams_to_ignore, team_parent_cache)
        except GithubException as error:
            if (
                not allow_partial_access
                or isinstance(error, RateLimitExceededException)
                or error.status not in {403, 404}
            ):
                raise
            teams_available = False
            teams = ([], [], [], [])
            logger.warning(
                "GitHub repository team access could not be verified (HTTP %s). "
                "Use a token that can list repository teams.",
                error.status,
            )
        teams_with_admin_access = teams[0]
        admin_team_maintainer_counts = {}
        for team_slug in teams_with_admin_access:
            if team_slug not in team_maintainer_count_cache:
                try:
                    team_maintainer_count_cache[team_slug] = (
                        self.github_client.get_team_maintainer_count(team_slug)
                    )
                except GitHubApiError as error:
                    if not allow_partial_access or (
                        error.status_code != 404
                        and not (error.status_code == 403 and error.accepted_permissions)
                    ):
                        raise
                    logger.warning(
                        "Could not verify maintainer count for team %s (HTTP %s).",
                        team_slug,
                        error.status_code,
                    )
                    continue
            admin_team_maintainer_counts[team_slug] = team_maintainer_count_cache[team_slug]

        result = RepositoryInfoFactory.from_github_repo(
            repo,
            *teams,
            self.github_client,
            admin_team_maintainer_counts,
            organisation=self.organisation_name,
        )
        if not teams_available:
            result.access.teams_available = False
        logger.info("Collected repository %s in %.2fs", repo.name, perf_counter() - started)
        return result

    def get_repositories(
        self,
        repo_name: str | None = None,
        limit: int | None = 1500,
        teams_to_ignore: List[str] | None = None,
        workers: int = 1,
        visibility: str = "public",
        max_failure_ratio: float = DEFAULT_MAX_FAILURE_RATIO,
        on_batch: Callable[[List[RepositoryInfo]], None] | None = None,
        batch_size: int = 100,
    ) -> List[RepositoryInfo]:
        """Collects repositories, passing them to ``on_batch`` every ``batch_size``
        successes and once more at the end. If the failure threshold aborts the
        run, the repositories collected so far are still passed on first."""
        if not 1 <= workers <= 8:
            raise ValueError("GitHub collection workers must be between 1 and 8")
        if visibility not in {"public", "all"}:
            raise ValueError("Repository visibility must be 'public' or 'all'")
        started = perf_counter()
        if teams_to_ignore is None:
            teams_to_ignore = list(DEFAULT_IGNORED_TEAMS)
        response = []
        team_parent_cache = {}
        team_maintainer_count_cache = {}
        repositories: list
        if not repo_name:
            repositories = list(
                self.github_client_core_api.get_organization(
                    self.organisation_name
                ).get_repos(type=visibility)
            )
        else:
            repositories = [self._find_repository(repo_name)]
        repositories_to_check = [
            repository
            for repository in repositories
            if self._is_collectable(repository)
        ]
        logger.info(f"Total Repositories: [ {len(repositories_to_check)} ]")
        if limit is not None and len(repositories_to_check) > limit:
            logger.info("Limit reached: collecting only %s repositories", limit)
            repositories_to_check = repositories_to_check[:limit]
        logger.info(
            "GitHub collection: workers=%s repositories=%s discovery=%.2fs",
            workers, len(repositories_to_check), perf_counter() - started,
        )
        self.failed_repositories = []
        self._max_failures = int(len(repositories_to_check) * max_failure_ratio)
        batches = _BatchBuffer(on_batch, batch_size)
        try:
            if workers > 1:
                response = self._collect_concurrently(
                    repositories_to_check, teams_to_ignore, workers, batches
                )
            else:
                for counter, repo in enumerate(repositories_to_check, start=1):
                    logger.info(
                        f"Processing Repository: [ {repo.name} ] {counter}/{len(repositories_to_check)}"
                    )
                    result = self._try_collect_repository(
                        self, repo, repo.name, teams_to_ignore,
                        team_parent_cache, team_maintainer_count_cache,
                    )
                    if self._record_outcome(repo.name, result):
                        response.append(result)
                        batches.add(result)
        except RepositoryCollectionError:
            batches.flush()
            raise
        batches.flush()
        self._log_collection_summary(started, workers, len(response))
        return response

    def _try_collect_repository(
        self, worker, repo, repository_name, teams_to_ignore, parents, maintainers
    ):
        """Collect one repository without raising, so a single bad repository
        cannot abort the whole run. Returns the RepositoryInfo or the exception
        that caused the failure."""
        try:
            return worker._collect_repository(repo, teams_to_ignore, parents, maintainers)
        except Exception as error:
            logger.warning(
                "Failed to collect repository %s", repository_name, exc_info=True
            )
            return error

    def _record_outcome(self, repository_name, result) -> bool:
        """Returns True if the result is a collected repository; otherwise records
        the skip and raises once the failure threshold is exceeded."""
        if isinstance(result, Exception):
            self.failed_repositories.append(repository_name)
            if len(self.failed_repositories) > self._max_failures:
                raise RepositoryCollectionError(
                    f"Too many repository collection failures for "
                    f"{self.organisation_name}: {len(self.failed_repositories)} failed "
                    f"(limit {self._max_failures}): {self.failed_repositories}"
                ) from result
            return False
        return True

    def _log_collection_summary(self, started, workers, count):
        coordinator = getattr(self, "_request_coordinator", None)
        logger.info(
            "GitHub collection complete: repositories=%s workers=%s elapsed=%.2fs "
            "custom_rest_requests=%s custom_rest_request_seconds=%.2f",
            count, workers, perf_counter() - started,
            coordinator.request_count if coordinator else 0,
            coordinator.request_seconds if coordinator else 0,
        )
        if self.failed_repositories:
            logger.warning(
                "Skipped repositories that failed collection (%s/%s allowed): %s",
                len(self.failed_repositories), self._max_failures,
                self.failed_repositories,
            )

    def _collect_concurrently(self, repositories, teams_to_ignore, workers, batches=None):
        batches = batches or _BatchBuffer(None, 1)
        worker_state = local()
        worker_services = []
        registry_lock = Lock()

        def collect(item):
            index, repository_name = item
            if not hasattr(worker_state, "service"):
                worker_state.service = self._new_worker_service()
                worker_state.parents = {}
                worker_state.maintainers = {}
                with registry_lock:
                    worker_services.append(worker_state.service)
            worker = worker_state.service
            self._request_coordinator.wait()
            logger.info(
                "Processing Repository: [ %s ] %s/%s",
                repository_name, index, len(repositories),
            )
            try:
                repo = worker.github_client_core_api.get_repo(
                    f"{self.organisation_name}/{repository_name}", lazy=True
                )
                return self._try_collect_repository(
                    worker, repo, repository_name, teams_to_ignore,
                    worker_state.parents, worker_state.maintainers,
                )
            except Exception as error:
                logger.warning(
                    "Failed to collect repository %s", repository_name, exc_info=True
                )
                return error

        try:
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="github-collector") as executor:
                futures = {
                    executor.submit(collect, (index + 1, repo.name)): index
                    for index, repo in enumerate(repositories)
                }
                results = {}
                completed = 0
                try:
                    for future in as_completed(futures):
                        index = futures[future]
                        result = future.result()
                        if self._record_outcome(repositories[index].name, result):
                            results[index] = result
                            # Runs on the calling thread, so the callback may use
                            # the caller's database session.
                            batches.add(result)
                        completed += 1
                        logger.info("Repository collection progress: %s/%s complete", completed, len(repositories))
                except Exception as error:
                    for future in futures:
                        future.cancel()
                    # Save now: leaving the executor waits for in-flight workers,
                    # which may be paused on a rate-limit reset.
                    if isinstance(error, RepositoryCollectionError):
                        batches.flush()
                    raise
                return [results[index] for index in sorted(results)]
        finally:
            for worker in worker_services:
                worker.github_client_core_api.close()
                worker.github_client.session.close()
