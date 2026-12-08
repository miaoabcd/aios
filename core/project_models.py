"""Project restrictions on model selection and the data sent to model providers."""

from pymongo.database import Database

from core.documents import Document
from core.identifiers import Name
from core.team_policy import DataClass, Management, PolicyModel


class ProjectDataDenied(PermissionError):
    def __init__(self, data_class: DataClass):
        super().__init__(f"项目未允许向模型发送 {data_class} 级资料。")


class ProjectModels(PolicyModel):
    # Both fields are required on writes. Null inherits, an empty list denies all.
    profiles: frozenset[Name] | None
    data_classes: frozenset[DataClass] | None

    @classmethod
    def load(cls, db: Database[Document], key: str) -> "ProjectModels":
        row = db.project_models.find_one({"_id": key}, {"_id": 0})
        return (
            cls.model_validate(row)
            if row is not None
            else cls(profiles=None, data_classes=None)
        )

    def save(self, db: Database[Document], key: str, policy: Management) -> None:
        if self.profiles and any(
            name not in (policy.primary, policy.approved_fallback)
            or not policy.profiles[name].enabled
            for name in self.profiles
        ):
            raise ValueError("Choose enabled deployment planning profiles")
        _ = db.project_models.replace_one(
            {"_id": key}, {"_id": key, **self.model_dump(mode="json")}, upsert=True
        )

    def probe_grade(self, supported: frozenset[DataClass]) -> DataClass | None:
        """Classify a synthetic health sample within both policies."""
        allowed = (
            supported if self.data_classes is None else supported & self.data_classes
        )
        for grade in ("public", "internal", "restricted"):
            if grade in allowed:
                return grade
        return None

    def check_data(self, data_class: DataClass) -> None:
        if self.data_classes is not None and data_class not in self.data_classes:
            raise ProjectDataDenied(data_class)
