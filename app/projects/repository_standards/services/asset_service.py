from typing import List

from flask import g

from app.projects.repository_standards.db_models import Asset
from app.projects.repository_standards.repositories.asset_repository import (
    AssetRepository,
    DEFAULT_ORGANISATION,
    RepositoryView,
    get_asset_repository,
)
from app.projects.repository_standards.repositories.owner_repository import (
    OwnerView,
)


class AssetService:
    def __init__(self, asset_repository: AssetRepository):
        self.__asset_repository = asset_repository

    def get_all_repositories(
        self, organisation: str | None = None, visibility: str | None = None
    ) -> List[RepositoryView]:
        repositories = self.__asset_repository.find_all(organisation, visibility)
        return repositories

    def get_organisations(self) -> list[str]:
        return self.__asset_repository.find_all_organisations()

    def is_owner_authoritative_for_repository(
        self, repository: RepositoryView, owner_to_filter_by: str
    ) -> bool:
        owner_has_admin_access = bool(
            owner_to_filter_by in repository.admin_owner_names
        )
        owner_has_other_access = bool(owner_to_filter_by in repository.owner_names)
        no_repository_admins = len(repository.admin_owner_names) == 0

        has_authoritative_ownership = bool(
            owner_has_admin_access or (owner_has_other_access and no_repository_admins)
        )

        return has_authoritative_ownership

    def update_relationships_with_owner(
        self, asset: Asset, owner: OwnerView, relationship_type: str
    ):
        self.__asset_repository.update_relationship_with_owner(
            asset, owner, relationship_type
        )

    def find_asset_by_id(self, asset_id: int) -> Asset | None:
        return self.__asset_repository.find_by_id(asset_id)

    def update_asset_by_name(
        self, name: str, data: dict, organisation: str = DEFAULT_ORGANISATION
    ) -> Asset:
        return self.__asset_repository.update_by_name(name, data, organisation)

    def get_repository_by_name(
        self, name: str, organisation: str = DEFAULT_ORGANISATION
    ) -> RepositoryView | None:
        asset = self.__asset_repository.find_by_name(name, organisation)
        return RepositoryView.from_asset(asset[0]) if len(asset) > 0 else None

    def remove_stale_assets(
        self,
        organisations: list[str] | None = None,
        visibility: str | None = None,
        exclude_names: list[str] | None = None,
    ):
        self.__asset_repository.remove_stale_assets(
            organisations, visibility, exclude_names
        )

    def remove_stale_relationships(
        self,
        organisations: list[str] | None = None,
        visibility: str | None = None,
        exclude_names: list[str] | None = None,
    ):
        self.__asset_repository.remove_stale_relationships(
            organisations, visibility, exclude_names
        )


def get_asset_service() -> AssetService:
    if "asset_service" not in g:
        g.asset_service = AssetService(get_asset_repository())
    return g.asset_service
