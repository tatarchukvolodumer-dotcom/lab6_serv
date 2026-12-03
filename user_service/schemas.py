from dataclasses import dataclass

from marshmallow import Schema, ValidationError, fields, post_load, validate, validates
from models import VALID_ROLES


def validate_non_blank(value: str) -> None:
    if not value or not value.strip():
        raise ValidationError("Field must not be blank.")


@dataclass(frozen=True)
class RegisterDTO:
    name: str
    username: str
    password: str


@dataclass(frozen=True)
class LoginDTO:
    username: str
    password: str


@dataclass(frozen=True)
class RoleUpdateDTO:
    role: str


@dataclass(frozen=True)
class CreateUserDTO:
    name: str


class RegisterSchema(Schema):
    name = fields.String(
        required=True,
        validate=[validate.Length(min=1, max=100), validate_non_blank],
    )
    username = fields.String(
        required=True,
        validate=[validate.Length(min=3, max=80), validate_non_blank],
    )
    password = fields.String(
        required=True,
        validate=[validate.Length(min=6, max=128)],
    )

    @validates("username")
    def validate_username_format(self, value: str, **kwargs) -> None:
        if " " in value.strip():
            raise ValidationError("Username must not contain spaces.")

    @post_load
    def make_dto(self, data: dict, **kwargs) -> RegisterDTO:
        return RegisterDTO(**data)


class LoginSchema(Schema):
    username = fields.String(
        required=True,
        validate=[validate.Length(min=1, max=80), validate_non_blank],
    )
    password = fields.String(
        required=True,
        validate=[validate.Length(min=1, max=128)],
    )

    @post_load
    def make_dto(self, data: dict, **kwargs) -> LoginDTO:
        return LoginDTO(**data)


class RoleUpdateSchema(Schema):
    role = fields.String(required=True, validate=validate.OneOf(VALID_ROLES))

    @post_load
    def make_dto(self, data: dict, **kwargs) -> RoleUpdateDTO:
        return RoleUpdateDTO(**data)


class UserCreateSchema(Schema):
    name = fields.String(
        required=True,
        validate=[validate.Length(min=1, max=100), validate_non_blank],
    )

    @post_load
    def make_dto(self, data: dict, **kwargs) -> CreateUserDTO:
        return CreateUserDTO(name=data["name"].strip())
