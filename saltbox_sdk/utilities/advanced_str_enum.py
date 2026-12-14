from __future__ import annotations

from typing import ClassVar, Self

from pydantic import GetCoreSchemaHandler
from pydantic_core import core_schema


class EnumItem:
    def __init__(self, value: str | None = None) -> None:
        self._explicit_value = value

    def __set_name__(self, owner: type, name: str) -> None:
        self.value = name if self._explicit_value is None else self._explicit_value

    def __get__[EnumT: AdvancedStrEnum](self, obj: object, owner: type[EnumT]) -> EnumT:
        return owner(self.value)


class AdvancedStrEnum(str):
    """The only intended extension to StrEnum is subclassing enums that already define values."""

    values: ClassVar[tuple[str, ...]] = ()

    def __init_subclass__(cls) -> None:
        super().__init_subclass__()
        own_values = (item.value for item in vars(cls).values() if isinstance(item, EnumItem))
        cls.values = (*cls.values, *own_values)

    def __new__(cls, value: str) -> Self:
        if value not in cls.values:
            msg = f'Unknown {cls.__name__}: {value!r}'
            raise ValueError(msg)
        return super().__new__(cls, value)

    @classmethod
    def __get_pydantic_core_schema__(cls, source: object, handler: GetCoreSchemaHandler) -> core_schema.CoreSchema:
        return core_schema.no_info_after_validator_function(
            cls, core_schema.literal_schema(list(cls.values)), ref=cls.__name__
        )
