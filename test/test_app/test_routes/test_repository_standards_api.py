import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask

from app.projects.repository_standards.config.technical_standard_config import _check
from app.projects.repository_standards.models.repository_info import (
    BasicRepositoryInfo,
    RepositoryAccess,
    RepositoryInfo,
)
from app.projects.repository_standards.routes.api import repository_standards_api
from app.projects.repository_standards.routes.deprecated import repository_standards_deprecated
from app.projects.repository_standards.services.technical_standard_service import (
    TechnicalStandardService,
)


class TestRepositoryStandardsStatusRoute(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.register_blueprint(
            repository_standards_api, url_prefix="/repository-standards/api"
        )
        self.client = app.test_client()
        self.service = Mock()
        self.service.get_repository_by_name.return_value = SimpleNamespace(
            compliant=False,
            visibility="PUBLIC",
            checks=[
                _check(1, "Owner", "1-must-have-an-authoritative-owner", "pass", ""),
                _check(2, "Review", "2-must-have-pull-request-review-protection", "fail", ""),
                _check(7, "Branch", "7-must-use-main-as-the-default-branch", "not_checked", ""),
            ],
        )
        self.service_patch = patch(
            "app.projects.repository_standards.routes.api.get_technical_standard_service",
            return_value=self.service,
        )
        self.service_patch.start()
        self.addCleanup(self.service_patch.stop)

    def test_public_status_includes_all_rule_states_without_authentication(self):
        response = self.client.get("/repository-standards/api/.github/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json, {
            "compliant": "false",
            "rules": {
                "has_authoritative_owner": "true",
                "has_pull_request_review_protection": "false",
                "must_use_main_as_the_default_branch": "not_checked",
            },
        })
        self.service.get_repository_by_name.assert_called_once_with(
            ".github", "ministryofjustice"
        )

    def test_qualified_status_uses_requested_organisation(self):
        self.service.get_repository_by_name.return_value.compliant = True
        response = self.client.get(
            "/repository-standards/api/moj-analytical-services/shared/status"
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["compliant"], "true")
        self.service.get_repository_by_name.assert_called_once_with(
            "shared", "moj-analytical-services"
        )

    def test_status_uses_all_actual_technical_standard_checks(self):
        repository = SimpleNamespace(
            name="example",
            organisation="ministryofjustice",
            business_unit_owners_names=[],
            team_owners_names=[],
            data=RepositoryInfo(
                basic=BasicRepositoryInfo("example", "public", True, "main"),
                access=RepositoryAccess([], [], [], []),
            ),
        )
        asset_service = Mock()
        asset_service.get_repository_by_name.return_value = repository
        service = TechnicalStandardService(asset_service)
        with patch(
            "app.projects.repository_standards.routes.api.get_technical_standard_service",
            return_value=service,
        ):
            response = self.client.get("/repository-standards/api/example/status")

        report = service.get_repository_by_name("example")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["compliant"], str(report.compliant).lower())
        self.assertEqual(len(response.json["rules"]), len(report.checks))
        self.assertIn("has_authoritative_owner", response.json["rules"])
        self.assertIn("has_pull_request_review_protection", response.json["rules"])

    def test_status_is_returned_for_any_known_visibility(self):
        repository = self.service.get_repository_by_name.return_value
        for visibility in ("private", "internal", None):
            with self.subTest(visibility=visibility):
                repository.visibility = visibility
                response = self.client.get("/repository-standards/api/example/status")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json["compliant"], "false")
                self.assertEqual(
                    response.json["rules"]["has_authoritative_owner"], "true"
                )

    def test_unknown_repository_returns_not_found(self):
        self.service.get_repository_by_name.return_value = None
        response = self.client.get("/repository-standards/api/example/status")
        self.assertEqual(response.status_code, 404)


class TestRepositoryStandardsBadgeRoute(unittest.TestCase):
    def test_org_qualified_badge_looks_up_the_requested_org(self):
        app = Flask(__name__)
        app.register_blueprint(repository_standards_api, url_prefix="/repository-standards/api")
        service = Mock()
        service.get_repository_by_name.return_value = SimpleNamespace(
            compliant=False, visibility="public"
        )
        with (
            patch("app.projects.repository_standards.routes.api.get_technical_standard_service", return_value=service),
            patch("app.projects.repository_standards.routes.api.requests.get", return_value=SimpleNamespace(
                content=b"badge-image", headers={"content-type": "image/svg+xml"}
            )),
        ):
            response = app.test_client().get(
                "/repository-standards/api/moj-analytical-services/shared/badge"
            )
        self.assertEqual(response.status_code, 200)
        service.get_repository_by_name.assert_called_once_with("shared", "moj-analytical-services")

    def test_existing_badge_url_uses_new_standard_and_keeps_style(self):
        app = Flask(__name__)
        app.register_blueprint(
            repository_standards_api, url_prefix="/repository-standards/api"
        )
        technical_standard_service = SimpleNamespace(
            get_repository_by_name=lambda name, organisation: SimpleNamespace(
                compliant=True, visibility="public"
            )
        )
        shields_response = SimpleNamespace(
            content=b"badge-image",
            headers={"content-type": "image/svg+xml"},
        )

        with (
            patch(
                "app.projects.repository_standards.routes.api.get_technical_standard_service",
                return_value=technical_standard_service,
            ),
            patch(
                "app.projects.repository_standards.routes.api.requests.get",
                return_value=shields_response,
            ) as shields_get,
        ):
            response = app.test_client().get(
                "/repository-standards/api/example-repo/badge?style=flat"
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"badge-image")
        self.assertEqual(response.content_type, "image/svg+xml")
        self.assertIn("/badge/MOJ-COMPLIANT-cce2d8", shields_get.call_args.args[0])
        self.assertIn("style=flat", shields_get.call_args.args[0])

    def test_missing_repository_gets_neutral_badge(self):
        app = Flask(__name__)
        app.register_blueprint(
            repository_standards_api, url_prefix="/repository-standards/api"
        )
        technical_standard_service = SimpleNamespace(
            get_repository_by_name=lambda name, organisation: None
        )
        shields_response = SimpleNamespace(
            content=b"badge-image",
            headers={"content-type": "image/svg+xml"},
        )

        with (
            patch(
                "app.projects.repository_standards.routes.api.get_technical_standard_service",
                return_value=technical_standard_service,
            ),
            patch(
                "app.projects.repository_standards.routes.api.requests.get",
                return_value=shields_response,
            ) as shields_get,
        ):
            response = app.test_client().get(
                "/repository-standards/api/missing-repo/badge"
            )

        self.assertEqual(response.status_code, 200)
        self.assertIn("/badge/MOJ-NOT%20FOUND-b1b4b6", shields_get.call_args.args[0])

    def test_badges_show_compliance_for_any_known_visibility(self):
        app = Flask(__name__)
        app.register_blueprint(
            repository_standards_api, url_prefix="/repository-standards/api"
        )
        service = Mock()
        service.get_repository_by_name.side_effect = [
            SimpleNamespace(compliant=True, visibility="private"),
            SimpleNamespace(compliant=False, visibility="internal"),
            SimpleNamespace(compliant=True, visibility=None),
        ]
        shields_response = SimpleNamespace(
            content=b"badge-image", headers={"content-type": "image/svg+xml"}
        )
        with (
            patch(
                "app.projects.repository_standards.routes.api.get_technical_standard_service",
                return_value=service,
            ),
            patch(
                "app.projects.repository_standards.routes.api.requests.get",
                return_value=shields_response,
            ) as shields_get,
        ):
            client = app.test_client()
            badge_cases = (
                ("private-repo", "MOJ-COMPLIANT-cce2d8"),
                ("internal-repo", "MOJ-NON--COMPLIANT-f4cdc6"),
                ("unknown-repo", "MOJ-COMPLIANT-cce2d8"),
            )
            for repository_name, expected_badge in badge_cases:
                with self.subTest(repository_name=repository_name):
                    response = client.get(
                        f"/repository-standards/api/{repository_name}/badge"
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(
                        f"/badge/{expected_badge}",
                        shields_get.call_args.args[0],
                    )


class TestLegacyBadgeCompatibility(unittest.TestCase):
    def test_legacy_badge_urls_return_the_new_moj_standard_result(self):
        app = Flask(__name__)
        app.register_blueprint(repository_standards_deprecated)
        service = Mock()
        service.get_repository_by_name.return_value = SimpleNamespace(
            compliant=True, visibility="public"
        )
        paths = (
            "/api/v1/compliant_public_repositories/example-repo",
            "/api/v1/compliant_public_repositories/endpoint/example-repo",
            "/api/v2/compliant-repository/example-repo",
        )
        with patch(
            "app.projects.repository_standards.routes.deprecated.get_technical_standard_service",
            return_value=service,
        ):
            for path in paths:
                with self.subTest(path=path):
                    response = app.test_client().get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json["message"], "COMPLIANT")
                    self.assertEqual(response.json["color"], "cce2d8")
                    self.assertEqual(response.json["label"], "MOJ")
        self.assertEqual(service.get_repository_by_name.call_count, len(paths))
        service.get_repository_by_name.assert_called_with(
            "example-repo", "ministryofjustice"
        )

    def test_legacy_badge_returns_current_noncompliant_and_missing_states(self):
        app = Flask(__name__)
        app.register_blueprint(repository_standards_deprecated)
        service = Mock()
        service.get_repository_by_name.side_effect = [
            SimpleNamespace(compliant=False, visibility="public"), None
        ]
        with patch(
            "app.projects.repository_standards.routes.deprecated.get_technical_standard_service",
            return_value=service,
        ):
            noncompliant = app.test_client().get(
                "/api/v2/compliant-repository/example-repo"
            ).json
            missing = app.test_client().get(
                "/api/v2/compliant-repository/missing-repo"
            ).json
        self.assertEqual(noncompliant["message"], "NON-COMPLIANT")
        self.assertEqual(noncompliant["color"], "f4cdc6")
        self.assertEqual(missing["message"], "NOT FOUND")
        self.assertEqual(missing["color"], "b1b4b6")

    def test_legacy_badge_exposes_nonpublic_compliance_and_unknown_visibility(self):
        app = Flask(__name__)
        app.register_blueprint(repository_standards_deprecated)
        service = Mock()
        service.get_repository_by_name.side_effect = [
            SimpleNamespace(compliant=True, visibility="private"),
            SimpleNamespace(compliant=False, visibility="internal"),
            SimpleNamespace(compliant=True, visibility=None),
        ]
        with patch(
            "app.projects.repository_standards.routes.deprecated.get_technical_standard_service",
            return_value=service,
        ):
            client = app.test_client()
            for repository_name in ("private-repo", "internal-repo", "unknown-repo"):
                with self.subTest(repository_name=repository_name):
                    response = client.get(
                        f"/api/v2/compliant-repository/{repository_name}"
                    )
                    self.assertEqual(response.status_code, 200)
                    expected = {
                        "private-repo": ("COMPLIANT", "cce2d8"),
                        "internal-repo": ("NON-COMPLIANT", "f4cdc6"),
                        "unknown-repo": ("COMPLIANT", "cce2d8"),
                    }[repository_name]
                    self.assertEqual(response.json["message"], expected[0])
                    self.assertEqual(response.json["color"], expected[1])