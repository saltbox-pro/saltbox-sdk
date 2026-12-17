from typing import Any

from pymongo.errors import BulkWriteError

from saltbox_sdk.db.mongo.schemas_base import PyObjectId


class PartialBulkCreateError(BulkWriteError):
    """Unordered write failed after creating some documents outside a transaction."""

    def __init__(self, details: dict[str, Any], inserted_ids: list[PyObjectId]) -> None:
        super().__init__(details)
        self.inserted_ids = inserted_ids

    def __reduce__(self) -> tuple[Any, Any]:
        return type(self), (self.details, self.inserted_ids)
