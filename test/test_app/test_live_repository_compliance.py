from subprocess import CompletedProcess
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from github import GithubException
from github.Auth import Token

from app.projects.repository_standards.models.repository_info import (
    RepositoryInfoFactory,
)
from app.projects.repository_standards.models.technical_standard import (
    TechnicalStandardReportView,
)
from app.projects.repository_standards.services.technical_standard_service import (
    TechnicalStandardService,
)
from contrib import check_repository_compliance as cli

SERVICE = "app.projects.repository_standards.services.github_service"


def test_live_cli_runs_dashboard_checks_even_when_gh_cannot_list_teams(
    monkeypatch, capsys, caplog
):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    repository = Mock(
        archived=False,
        fork=False,
        visibility="public",
        description=None,
        default_branch="main",
        license=SimpleNamespace(key="mit", path="LICENSE"),
        delete_branch_on_merge=True,
        security_and_analysis=None,
    )
    repository.name = "example"
    repository.get_teams.side_effect = GithubException(404, {"message": "Not Found"})
    repository.get_contents.return_value.decoded_content = b"* @example-org/owners"
    repository.get_branch.return_value.get_protection.side_effect = GithubException(
        404, {"message": "Not Found"}
    )
    snapshots = []
    real_factory = RepositoryInfoFactory.from_github_repo

    def collect_snapshot(*args, **kwargs):
        snapshot = real_factory(*args, **kwargs)
        snapshots.append(snapshot)
        return snapshot

    with (
        patch.object(
            cli.subprocess, "run",
            return_value=CompletedProcess([], 0, stdout="test-token\n"),
        ) as gh,
        patch(f"{SERVICE}.Github") as github,
        patch(f"{SERVICE}.GitHubClient") as rest,
        patch.object(RepositoryInfoFactory, "from_github_repo", side_effect=collect_snapshot),
    ):
        github.return_value.get_repo.return_value = repository
        rest_client = rest.return_value
        rest_client.get_repository_custom_properties.return_value = {
            "business-unit": "example"
        }
        rest_client.get_codeowners_errors.return_value = {"errors": []}
        rest_client.get_open_code_scanning_alerts.return_value = []
        rest_client.get_open_dependabot_alerts.return_value = [
            {
                "state": "open",
                "created_at": "2020-01-01T00:00:00Z",
                "security_advisory": {"severity": severity},
            }
            for severity in ("critical", "critical", "high")
        ]
        rest_client.get_open_secret_scanning_alerts.return_value = []
        rest_client.get_branch_rulesets.return_value = []
        assert cli.main(["example-org/example"]) == 1

    gh.assert_called_once()
    assert gh.call_args.args[0] == ["gh", "auth", "token", "--hostname", "github.com"]
    assert isinstance(github.call_args.kwargs["auth"], Token)
    assert rest.call_args.kwargs["token"] == "test-token"
    github.return_value.get_repo.assert_called_once_with("example-org/example")
    github.return_value.close.assert_called_once()
    rest_client.close.assert_called_once()
    (snapshot,) = snapshots
    assert snapshot.default_branch_protection.present is None
    source = Mock()
    source.get_repository_by_name.return_value = SimpleNamespace(
        name="example", organisation="example-org", data=snapshot,
        business_unit_owners_names=[], team_admin_owners_names=[],
    )
    dashboard = TechnicalStandardService(source).get_repository_by_name(
        "example", "example-org"
    )
    output = capsys.readouterr()
    assert "example-org/example: NON-COMPLIANT" in output.out
    assert output.out.splitlines()[-1] == "2/9 checks passed"
    reported_checks = [line.strip() for line in output.out.splitlines()
                       if line.startswith("  ") and not line.startswith("    ")]
    assert reported_checks == [
        f"{check.status.replace('_', ' ').upper():<12} {check.number}. {check.name}"
        for check in dashboard.checks
    ]
    assert "Repository team access could not be verified" in output.out
    assert "Could not read classic default branch protection (HTTP 404" in caplog.text
    assert "repository teams readable: no" not in caplog.text
    assert "admin teams observed: unknown" in caplog.text
    assert "classic effective approvals: unknown" in caplog.text
    assert "Dependabot critical alerts overdue (>72 hours): 2" in caplog.text
    assert "Dependabot high alerts overdue (>7 days): 1" in caplog.text
    assert "dependabot sla data incomplete" not in caplog.text
    assert "Rule 7 failed" not in caplog.text
    assert "test-token" not in output.out + output.err + caplog.text


def test_live_cli_reports_access_error_without_leaking_github_response(
    monkeypatch, capsys
):
    monkeypatch.setenv("GH_TOKEN", "test-token")
    with patch(f"{SERVICE}.Github") as github, patch(f"{SERVICE}.GitHubClient"):
        github.return_value.get_repo.side_effect = GithubException(
            403, {"message": "opaque response"}, {"x-github-request-id": "example-id"}
        )
        assert cli.main(["example"]) == 2
    output = capsys.readouterr()
    assert not output.out
    assert "ministryofjustice/example: ERROR:" in output.err
    assert "HTTP 403" in output.err and "example-id" in output.err
    assert "opaque response" not in output.err and "test-token" not in output.err


def test_live_cli_prints_each_report_before_checking_the_next_repository(capsys):
    with (
        patch.object(cli, "github_token", return_value="test-token") as token,
        patch.object(cli, "GithubService") as collector,
        patch.object(cli, "check_live_technical_standard") as check,
    ):
        def run_check(source, name):
            output = capsys.readouterr()
            if name == "first":
                assert not output.out
                return TechnicalStandardReportView("first", True, [])
            if name == "second":
                assert output.out == "ministryofjustice/first: COMPLIANT\n0/0 checks passed\n"
                raise cli.LiveRepositoryUnavailable("access denied")
            assert not output.out
            assert "other-org/second: ERROR: access denied" in output.err
            return TechnicalStandardReportView("third", False, [])

        check.side_effect = run_check
        assert cli.main(["first, other-org/second,third"]) == 2

    assert capsys.readouterr().out == "ministryofjustice/third: NON-COMPLIANT\n0/0 checks passed\n"
    assert [call.args[1] for call in check.call_args_list] == ["first", "second", "third"]
    assert [call.kwargs["organisation_name"] for call in collector.call_args_list] == [
        "ministryofjustice", "other-org", "ministryofjustice",
    ]
    assert collector.return_value.close.call_count == 3
    token.assert_called_once_with()


def test_live_cli_rejects_empty_list_entries_before_authentication(capsys):
    with patch.object(cli, "github_token") as token, pytest.raises(SystemExit) as error:
        cli.main(["first,,third"])
    assert error.value.code == 2
    assert "expected repo-name or organisation/repo-name" in capsys.readouterr().err
    token.assert_not_called()
