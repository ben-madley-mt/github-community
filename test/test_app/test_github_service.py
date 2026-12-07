import unittest
from threading import Barrier, Event, Lock, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from github.GithubException import UnknownObjectException

from app.projects.repository_standards.services.github_service import (
    GithubService,
    RepositoryCollectionError,
)

MODULE = "app.projects.repository_standards.services.github_service"


class TestGithubService(unittest.TestCase):
    def test_concurrency_uses_separate_workers_and_preserves_order(self):
        service = GithubService.__new__(GithubService)
        service.organisation_name = "ministryofjustice"
        service._request_coordinator = Mock(request_count=0, request_seconds=0)
        service.github_client_core_api = Mock()
        repositories = [
            SimpleNamespace(name=f"repo-{index}", archived=False, fork=False)
            for index in range(3)
        ]
        service.github_client_core_api.get_organization.return_value.get_repos.return_value = repositories
        rendezvous = Barrier(3, timeout=5)
        registry_lock = Lock()
        threads = set()
        parent_caches = set()
        maintainer_caches = set()
        workers = []

        def new_worker():
            worker = Mock()
            worker.github_client_core_api.get_repo.side_effect = lambda name, lazy: name

            def collect(repo, ignored, parents, maintainers):
                with registry_lock:
                    threads.add(get_ident())
                    parent_caches.add(id(parents))
                    maintainer_caches.add(id(maintainers))
                rendezvous.wait()
                return repo

            worker._collect_repository.side_effect = collect
            with registry_lock:
                workers.append(worker)
            return worker

        with patch.object(service, "_new_worker_service", side_effect=new_worker):
            result = service.get_repositories(workers=3)

        self.assertEqual(result, [f"ministryofjustice/repo-{index}" for index in range(3)])
        self.assertEqual(len(threads), 3)
        self.assertEqual(len(workers), 3)
        self.assertEqual(len(parent_caches), 3)
        self.assertEqual(len(maintainer_caches), 3)
        for worker in workers:
            worker.github_client_core_api.close.assert_called_once()
            worker.github_client.session.close.assert_called_once()

    def test_workers_construct_independent_clients_with_shared_coordinator(self):
        with (
            patch(f"{MODULE}.Auth.AppAuth"),
            patch(f"{MODULE}.Github", side_effect=[Mock(), Mock(), Mock()]),
            patch(f"{MODULE}.GitHubClient", side_effect=[Mock(), Mock(), Mock()]),
        ):
            service = GithubService("client", "key", 123, organisation_name="moj-analytical-services")
            first = service._new_worker_service()
            second = service._new_worker_service()
        self.assertEqual(first.organisation_name, "moj-analytical-services")
        self.assertEqual(second.organisation_name, "moj-analytical-services")
        self.assertIsNot(first.github_client_core_api, second.github_client_core_api)
        self.assertIsNot(first.github_client, second.github_client)
        self.assertIsNot(first.github_client.session, second.github_client.session)
        self.assertIs(first._request_coordinator, second._request_coordinator)
        self.assertIs(first._request_coordinator, service._request_coordinator)

    def test_worker_failure_is_propagated_and_clients_are_closed(self):
        service = GithubService.__new__(GithubService)
        service.organisation_name = "ministryofjustice"
        service._request_coordinator = Mock()
        service.failed_repositories = []
        service._max_failures = 0
        worker = Mock()
        worker._collect_repository.side_effect = RuntimeError("Collection failed")
        with patch.object(service, "_new_worker_service", return_value=worker):
            with self.assertRaisesRegex(RepositoryCollectionError, "1 failed \\(limit 0\\)"):
                service._collect_concurrently([SimpleNamespace(name="repo")], [], 3)
        worker.github_client_core_api.close.assert_called_once()
        worker.github_client.session.close.assert_called_once()

    def _service_with_repositories(self, names):
        service = GithubService.__new__(GithubService)
        service.organisation_name = "ministryofjustice"
        service._request_coordinator = Mock(request_count=0, request_seconds=0)
        service.github_client_core_api = Mock()
        service.github_client_core_api.get_organization.return_value.get_repos.return_value = [
            SimpleNamespace(name=name, archived=False, fork=False) for name in names
        ]
        return service

    def test_ambiguous_404s_are_counted_as_repository_failures(self):
        service = self._service_with_repositories(
            ["inaccessible", "missing-during-lookup", "kept"]
        )
        worker = Mock()

        def get_repo(full_name, lazy):
            if full_name.endswith("/missing-during-lookup"):
                raise UnknownObjectException(404)
            return SimpleNamespace(name=full_name.split("/")[1])

        worker.github_client_core_api.get_repo.side_effect = get_repo

        def collect(repo, *args):
            if repo.name == "inaccessible":
                raise UnknownObjectException(404)
            return repo.name

        worker._collect_repository.side_effect = collect
        with patch.object(service, "_new_worker_service", return_value=worker):
            result = service.get_repositories(workers=2, max_failure_ratio=0.67)

        self.assertEqual(result, ["kept"])
        self.assertCountEqual(
            service.failed_repositories,
            ["inaccessible", "missing-during-lookup"],
        )
        self.assertEqual(
            worker.github_client_core_api.get_repo.call_count,
            3,
        )

    def test_failures_are_skipped_up_to_threshold_then_abort(self):
        service = self._service_with_repositories(["ok", "broken", "missing-teams"])
        errors = {
            "broken": RuntimeError("boom"),
            "missing-teams": UnknownObjectException(404),
        }

        def collect(repo, *args):
            if repo.name in errors:
                raise errors[repo.name]
            return repo.name

        with patch.object(service, "_collect_repository", side_effect=collect):
            self.assertEqual(service.get_repositories(max_failure_ratio=0.7), ["ok"])
            self.assertEqual(service.failed_repositories, ["broken", "missing-teams"])
            with self.assertRaisesRegex(RepositoryCollectionError, "2 failed \\(limit 1\\)"):
                service.get_repositories(max_failure_ratio=0.5)

    def test_batches_are_flushed_at_size_and_at_end(self):
        names = ["a", "b", "c", "d", "e"]
        for workers in (1, 3):
            with self.subTest(workers=workers):
                service = self._service_with_repositories(names)
                worker = Mock()
                worker.github_client_core_api.get_repo.side_effect = (
                    lambda full_name, lazy: SimpleNamespace(name=full_name.split("/")[1])
                )
                worker._collect_repository.side_effect = lambda repo, *args: repo.name
                batches = []
                with (
                    patch.object(service, "_collect_repository", side_effect=lambda repo, *args: repo.name),
                    patch.object(service, "_new_worker_service", return_value=worker),
                ):
                    result = service.get_repositories(
                        workers=workers, on_batch=batches.append, batch_size=2
                    )
                self.assertEqual([len(batch) for batch in batches], [2, 2, 1])
                self.assertCountEqual(sum(batches, []), names)
                self.assertEqual(result, names)

    def test_concurrent_threshold_abort_flushes_before_waiting_for_workers(self):
        service = self._service_with_repositories(["ok", "bad1", "bad2", "slow"])
        ok_recorded, flushed = Event(), Event()
        slow_saw_flush = []
        record_outcome = service._record_outcome

        def record(name, result):
            outcome = record_outcome(name, result)
            if name == "ok":
                ok_recorded.set()
            return outcome

        def collect(repo, *args):
            if repo.name == "slow":
                slow_saw_flush.append(flushed.wait(timeout=5))
                return repo.name
            if repo.name.startswith("bad"):
                ok_recorded.wait(timeout=5)
                raise RuntimeError("boom")
            return repo.name

        worker = Mock()
        worker.github_client_core_api.get_repo.side_effect = (
            lambda full_name, lazy: SimpleNamespace(name=full_name.split("/")[1])
        )
        worker._collect_repository.side_effect = collect
        batches = []

        def on_batch(batch):
            batches.append(batch)
            flushed.set()

        with (
            patch.object(service, "_record_outcome", side_effect=record),
            patch.object(service, "_new_worker_service", return_value=worker),
            self.assertRaises(RepositoryCollectionError),
        ):
            service.get_repositories(
                workers=4, max_failure_ratio=0.25, on_batch=on_batch, batch_size=100
            )
        self.assertEqual(batches, [["ok"]])
        self.assertEqual(slow_saw_flush, [True])

    def test_collected_repositories_are_flushed_before_threshold_abort(self):
        service = self._service_with_repositories(["ok", "broken", "also-broken"])

        def collect(repo, *args):
            if repo.name != "ok":
                raise RuntimeError("boom")
            return repo.name

        batches = []
        with (
            patch.object(service, "_collect_repository", side_effect=collect),
            self.assertRaises(RepositoryCollectionError),
        ):
            service.get_repositories(
                max_failure_ratio=0.5, on_batch=batches.append, batch_size=100
            )
        self.assertEqual(batches, [["ok"]])

    def test_concurrency_preserves_scope_and_limit(self):
        service = GithubService.__new__(GithubService)
        service.organisation_name = "ministryofjustice"
        service.github_client_core_api = Mock()
        service._request_coordinator = Mock(request_count=0, request_seconds=0)
        repositories = [
            SimpleNamespace(name="archived", archived=True, fork=False),
            SimpleNamespace(name="fork", archived=False, fork=True),
            SimpleNamespace(name="first", archived=False, fork=False),
            SimpleNamespace(name="second", archived=False, fork=False),
        ]
        service.github_client_core_api.get_organization.return_value.get_repos.return_value = repositories
        with patch.object(service, "_collect_concurrently", return_value=["result"]) as collect:
            self.assertEqual(
                service.get_repositories(limit=1, workers=3, visibility="all"), ["result"]
            )
        collect.assert_called_once_with([repositories[2]], unittest.mock.ANY, 3, unittest.mock.ANY)
        service.github_client_core_api.get_organization.return_value.get_repos.assert_called_once_with(
            type="all"
        )

    def test_default_scope_is_public_and_excludes_archived_and_forked(self):
        service = GithubService.__new__(GithubService)
        service.organisation_name = "ministryofjustice"
        service.github_client_core_api = Mock()
        service._request_coordinator = Mock(request_count=0, request_seconds=0)
        repositories = [
            SimpleNamespace(name="public", archived=False, fork=False),
            SimpleNamespace(name="archived", archived=True, fork=False),
            SimpleNamespace(name="fork", archived=False, fork=True),
        ]
        service.github_client_core_api.get_organization.return_value.get_repos.return_value = repositories
        with patch.object(service, "_collect_repository", side_effect=lambda repo, *args: repo.name):
            result = service.get_repositories(workers=1)
        self.assertEqual(result, ["public"])
        service.github_client_core_api.get_organization.return_value.get_repos.assert_called_once_with(
            type="public"
        )

    def test_invalid_worker_counts_are_rejected_before_collection(self):
        service = GithubService.__new__(GithubService)
        for workers in (0, -1, 9):
            with self.subTest(workers=workers), self.assertRaises(ValueError):
                service.get_repositories(workers=workers)

    def test_caches_maintainer_count_and_passes_it_to_factory(self):
        service = GithubService.__new__(GithubService)
        service.organisation_name = "ministryofjustice"
        service.github_client_core_api = Mock()
        service.github_client = Mock()
        service.github_client.get_team_maintainer_count.return_value = 2

        repositories = [
            SimpleNamespace(name="repo-one", archived=False, fork=False),
            SimpleNamespace(name="repo-two", archived=False, fork=False),
        ]
        organization = service.github_client_core_api.get_organization.return_value
        organization.get_repos.return_value = repositories

        with (
            patch.object(
                service,
                "_GithubService__get_teams_with_access",
                return_value=(["team-alpha"], [], ["team-alpha"], []),
            ),
            patch(
                "app.projects.repository_standards.services.github_service.RepositoryInfoFactory.from_github_repo",
                side_effect=lambda repo, *args, **kwargs: repo.name,
            ) as factory,
        ):
            result = service.get_repositories()

        self.assertEqual(result, ["repo-one", "repo-two"])
        service.github_client.get_team_maintainer_count.assert_called_once_with(
            "team-alpha"
        )
        self.assertEqual(
            [factory_call.args[-1] for factory_call in factory.call_args_list],
            [{"team-alpha": 2}, {"team-alpha": 2}],
        )
        self.assertEqual(
            [factory_call.kwargs["organisation"] for factory_call in factory.call_args_list],
            ["ministryofjustice", "ministryofjustice"],
        )