from github import GithubException
from requests import RequestException

from app.projects.repository_standards.clients.github_client import GitHubApiError
from app.projects.repository_standards.models.repository_info import RepositoryInfo
from app.projects.repository_standards.services.github_service import GithubService
from app.projects.repository_standards.services.live_technical_standard import (
    LiveRepositoryUnavailable,
)


class GitHubLiveRepositorySource:
    def __init__(self, collector: GithubService):
        self._collector = collector

    def get_repository(self, name: str) -> RepositoryInfo | None:
        try:
            return self._collector.get_repository(name)
        except GitHubApiError as error:
            status = error.status_code
            permissions = error.accepted_permissions
            request_id = error.request_id
        except GithubException as error:
            status = error.status
            headers = {key.lower(): value for key, value in (error.headers or {}).items()}
            permissions = headers.get("x-accepted-github-permissions")
            request_id = headers.get("x-github-request-id")
        except RequestException as error:
            raise LiveRepositoryUnavailable(
                f"GitHub could not be reached ({type(error).__name__})."
            ) from None

        message = f"GitHub collection stopped (HTTP {status})."
        if status in {401, 403, 404}:
            message += (
                " Verify the repository name and your access to it. "
                "If needed, supply a token with the required read permissions via GH_TOKEN."
            )
        if permissions:
            message += f" Accepted permissions: {permissions}."
        if request_id:
            message += f" GitHub request ID: {request_id}."
        raise LiveRepositoryUnavailable(message)
