from dataclasses import dataclass

from marshmallow import Schema, ValidationError, fields, post_load, validate


def validate_non_blank(value: str) -> None:
    if not value or not value.strip():
        raise ValidationError("Field must not be blank.")


def validate_positive(value: float) -> None:
    if value <= 0:
        raise ValidationError("Amount must be greater than 0.")


@dataclass(frozen=True)
class DepositAccountDTO:
    user_id: int
    amount: float


@dataclass(frozen=True)
class CreateCategoryDTO:
    name: str


@dataclass(frozen=True)
class CreateRecordDTO:
    user_id: int
    category_id: int
    amount: float


@dataclass(frozen=True)
class RecordFilterDTO:
    user_id: int | None = None
    category_id: int | None = None


class DepositSchema(Schema):
    user_id = fields.Integer(required=True, strict=True)
    amount = fields.Float(required=True, validate=validate_positive)

    @post_load
    def make_dto(self, data: dict, **kwargs) -> DepositAccountDTO:
        return DepositAccountDTO(**data)


class CategoryCreateSchema(Schema):
    name = fields.String(
        required=True,
        validate=[validate.Length(min=1, max=100), validate_non_blank],
    )

    @post_load
    def make_dto(self, data: dict, **kwargs) -> CreateCategoryDTO:
        return CreateCategoryDTO(name=data["name"].strip())


class RecordCreateSchema(Schema):
    user_id = fields.Integer(required=True, strict=True)
    category_id = fields.Integer(required=True, strict=True)
    amount = fields.Float(required=True, validate=validate_positive)

    @post_load
    def make_dto(self, data: dict, **kwargs) -> CreateRecordDTO:
        return CreateRecordDTO(**data)


class RecordFilterSchema(Schema):
    user_id = fields.Integer(load_default=None)
    category_id = fields.Integer(load_default=None)

    @post_load
    def make_dto(self, data: dict, **kwargs) -> RecordFilterDTO:
        return RecordFilterDTO(**data)
