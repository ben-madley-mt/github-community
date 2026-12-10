import logging
from dataclasses import dataclass
from typing import Protocol

from app.projects.repository_standards.config.technical_standard_config import (
    FAIL,
    get_all_technical_standard_checks,
    is_technical_standard_compliant,
)
from app.projects.repository_standards.models.repository_info import RepositoryInfo
from app.projects.repository_standards.models.technical_standard import (
    TechnicalStandardReportView,
)

logger = logging.getLogger(__name__)


class LiveRepositoryUnavailable(RuntimeError):
    pass


class LiveRepositorySource(Protocol):
    def get_repository(self, name: str) -> RepositoryInfo | None: ...


@dataclass(frozen=True)
class _CheckInput:
    data: RepositoryInfo


def _format_observation(value: bool | int | str | None) -> str:
    if value is None:
        return "unknown"
    if isinstance(value, bool):
        return "yes"
    return repr(value)


def check_live_technical_standard(
    source: LiveRepositorySource, name: str
) -> TechnicalStandardReportView:
    repository = source.get_repository(name)
    if repository is None:
        raise LiveRepositoryUnavailable(
            "The standard collector skips archived repositories and forks."
        )
    checks = get_all_technical_standard_checks(_CheckInput(repository))
    for check in checks:
        if check.status == FAIL:
            facts = "; ".join(
                f"{label.replace('_', ' ')}: {_format_observation(value)}"
                for label, value in check.evidence.items()
                if value is not False
            )
            logger.warning(
                "Rule %s failed (%s).%s",
                check.number, check.name, f" Observed: {facts}" if facts else "",
            )
        else:
            logger.debug("Technical Standard rule %s: %s", check.number, check.status)
    return TechnicalStandardReportView(
        name=repository.basic.name,
        organisation=repository.basic.organisation,
        description=repository.basic.description,
        visibility=repository.basic.visibility,
        compliant=is_technical_standard_compliant(checks),
        checks=checks,
    )
