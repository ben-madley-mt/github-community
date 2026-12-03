import json
import logging
from datetime import datetime, timedelta
from typing import List

from flask import g
from sqlalchemy.orm import scoped_session

from app.projects.repository_standards.db_models import Asset, Owner, Relationship, db
from app.projects.repository_standards.models.repository_info import RepositoryInfo
from app.projects.repository_standards.repositories.owner_repository import (
    OwnerView,
)

DEFAULT_ORGANISATION = "ministryofjustice"


class RepositoryView:
    def __init__(
        self,
        id: int,
        name: str,
        owner_names: List[str],
        admin_owner_names: List[str],
        business_unit_owner_names: List[str],
        business_unit_admin_owner_names: List[str],
        team_owner_names: List[str],
        team_admin_owner_names: List[str],
        data: RepositoryInfo,
        last_updated: datetime | None = None,
        organisation: str = DEFAULT_ORGANISATION,
    ):
        self.id = id
        self.name = name
        self.organisation = organisation
        self.admin_owner_names = admin_owner_names
        self.owner_names = owner_names
        self.business_unit_owners_names = business_unit_owner_names
        self.business_unit_admin_owners_names = business_unit_admin_owner_names
        self.team_owners_names = team_owner_names
        self.team_admin_owners_names = team_admin_owner_names
        self.data = data
        self.last_updated = last_updated

    @classmethod
    def from_asset(cls, asset: Asset):
        owners = [relationship.owner for relationship in asset.relationships]
        admin_owners = [
            relationship.owner
            for relationship in asset.relationships
            if "ADMIN_ACCESS" in relationship.type
        ]

        return cls(
            id=asset.id,
            name=asset.name,
            organisation=asset.organisation,
            owner_names=[owner.name for owner in owners],
            admin_owner_names=[owner.name for owner in admin_owners],
            business_unit_owner_names=[
                owner.name for owner in owners if owner.type.name == "BUSINESS_UNIT"
            ],
            business_unit_admin_owner_names=[
                owner.name
                for owner in admin_owners
                if owner.type.name == "BUSINESS_UNIT"
            ],
            team_owner_names=[
                owner.name for owner in owners if owner.type.name == "TEAM"
            ],
            team_admin_owner_names=[
                owner.name for owner in admin_owners if owner.type.name == "TEAM"
            ],
            data=RepositoryInfo.from_dict(asset.data),
            last_updated=asset.last_updated,
        )


class AssetRepository:
    def __init__(self, db_session: scoped_session = db.session):
        self.db_session = db_session

    def find_all(
        self, organisation: str | None = None, visibility: str | None = None
    ) -> list[RepositoryView]:
        query = self.db_session.query(Asset)
        if organisation is not None:
            query = query.filter(Asset.organisation == organisation)
        if visibility is not None:
            query = query.filter(
                Asset.data["basic"]["visibility"].as_string() == visibility
            )
        assets = query.all()

        return [RepositoryView.from_asset(asset) for asset in assets]

    def find_all_organisations(self) -> list[str]:
        return [
            organisation
            for (organisation,) in self.db_session.query(Asset.organisation)
            .distinct()
            .order_by(Asset.organisation)
            .all()
        ]

    def find_all_by_owners(self, owner_names: list[str]) -> list[RepositoryView]:
        assets = (
            self.db_session.query(Asset)
            .join(Asset.relationships.owners)
            .filter(Owner.name.in_(owner_names))
            .distinct()
            .all()
        )

        return [RepositoryView.from_asset(asset) for asset in assets]

    def find_all_by_owner(self, owner_name: str) -> list[RepositoryView]:
        assets = (
            self.db_session.query(Asset)
            .join(Asset.relationships.owners)
            .filter(Asset.relationships.owners.any(name=owner_name))
            .all()
        )

        return [RepositoryView.from_asset(asset) for asset in assets]

    def add_asset(
        self, name: str, type: str, data: dict,
        organisation: str = DEFAULT_ORGANISATION,
    ) -> Asset:
        asset = Asset()
        asset.name = name
        asset.organisation = organisation
        asset.type = type
        asset.last_updated = datetime.now()
        asset.data = data
        self.db_session.add(asset)
        self.db_session.commit()
        return asset

    def create_relationship(
        self, asset: Asset, owner: OwnerView, relationship_type: str
    ) -> Relationship:
        relationship = Relationship()
        relationship.owners_id = owner.id
        relationship.assets_id = asset.id
        relationship.type = relationship_type
        relationship.last_updated = datetime.now()
        self.db_session.add(relationship)
        self.db_session.commit()
        return relationship

    def find_by_name(
        self, name: str, organisation: str = DEFAULT_ORGANISATION
    ) -> List[Asset]:
        assets = (
            self.db_session.query(Asset)
            .filter(Asset.name == name, Asset.organisation == organisation)
            .all()
        )
        return assets

    def find_by_id(self, asset_id: int) -> Asset | None:
        asset = self.db_session.query(Asset).filter(Asset.id == asset_id).first()
        return asset

    def update_relationship_with_owner(
        self, asset: Asset, owner: OwnerView, relationship_type: str
    ) -> Relationship:
        relationships = (
            self.db_session.query(Relationship)
            .filter_by(assets_id=asset.id, owners_id=owner.id)
            .all()
        )

        if len(relationships) > 1:
            raise ValueError(
                f"Asset [ {asset.name} ] has multiple relationships with Owner [ {owner.name} ]"
            )

        if len(relationships) == 0:
            logging.debug(
                f"Asset [ {asset.name} ] has no relationships with [ {owner.name} ] - creating new relationship [ {relationship_type} ] "
            )
            return self.create_relationship(asset, owner, relationship_type)

        relationship = relationships[0]

        if relationship.type == relationship_type:
            logging.debug(
                f"No relationship change between Asset [ {asset.name} ] and Owner [ {owner.name} ] - only updating last_updated date"
            )
            relationship.last_updated = datetime.now()
            self.db_session.commit()
            return relationship

        logging.debug(
            f"Asset [ {asset.name} ] has one relationships with [ {owner.name} ] - updating relationship from [ {relationship.type} ] to new relationship [ {relationship_type} ] "
        )
        relationship.type = relationship_type
        relationship.last_updated = datetime.now()
        self.db_session.commit()

        return relationship

    def update_by_name(
        self, name: str, data: dict, organisation: str = DEFAULT_ORGANISATION
    ) -> Asset:
        assets = self.find_by_name(name, organisation)

        if len(assets) > 1:
            raise ValueError(
                f"Multiple Repositories Named [ {name} ] - Remove The Duplicates"
            )

        if len(assets) == 0:
            logging.debug(f"No repository found [ {name} ] - creating a new asset...")
            return self.add_asset(name, "REPOSITORY", data, organisation)

        asset = assets[0]
        logging.debug(
            f"Found existing respoistory with ID [ {asset.id} ] - updating existing assets data..."
        )
        asset.organisation = organisation
        asset.last_updated = datetime.now()
        asset.data = data
        self.db_session.commit()

        return assets[0]

    def remove_stale_assets(
        self,
        organisations: list[str] | None = None,
        visibility: str | None = None,
        exclude_names: list[str] | None = None,
    ):
        stale_assets = self.db_session.query(Asset).filter(
            Asset.last_updated < datetime.today() - timedelta(days=1)
        )
        if organisations is not None:
            stale_assets = stale_assets.filter(Asset.organisation.in_(organisations))
        if exclude_names:
            stale_assets = stale_assets.filter(Asset.name.not_in(exclude_names))
        if visibility is not None and visibility != "all":
            stale_assets = stale_assets.filter(
                Asset.data["basic"]["visibility"].as_string() == visibility
            )
        for asset in stale_assets:
            logging.info(f"Removing stale asset: {asset.name}")
            self.db_session.query(Relationship).filter_by(assets_id=asset.id).delete()
            self.db_session.delete(asset)

        self.db_session.commit()

    def remove_stale_relationships(
        self,
        organisations: list[str] | None = None,
        visibility: str | None = None,
        exclude_names: list[str] | None = None,
    ):
        stale_relationships = self.db_session.query(Relationship).filter(
            Relationship.last_updated < datetime.today() - timedelta(days=1)
        )
        if (
            organisations is not None
            or exclude_names
            or (visibility is not None and visibility != "all")
        ):
            stale_relationships = stale_relationships.join(Relationship.asset)
            if organisations is not None:
                stale_relationships = stale_relationships.filter(
                    Asset.organisation.in_(organisations)
                )
            if exclude_names:
                stale_relationships = stale_relationships.filter(
                    Asset.name.not_in(exclude_names)
                )
            if visibility is not None and visibility != "all":
                stale_relationships = stale_relationships.filter(
                    Asset.data["basic"]["visibility"].as_string() == visibility
                )
        for relationship in stale_relationships:
            logging.info(f"Removing stale relationship: {relationship.id}")
            self.db_session.delete(relationship)

        self.db_session.commit()


def get_asset_repository() -> AssetRepository:
    if "asset_repository" not in g:
        g.asset_repository = AssetRepository()
    return g.asset_repository
