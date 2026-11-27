"""Narrow decoded JSON, YAML and BSON objects at their input boundaries."""

import json
from typing import TypeGuard, cast

Document = dict[str, object]


def is_document(value: object) -> TypeGuard[Document]:
    return isinstance(value, dict) and all(isinstance(key, str) for key in cast(dict[object, object], value))


def is_string_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(item, str) for item in cast(list[object], value))


def document(value: object) -> Document:
    if not is_document(value):
        raise ValueError("Expected an object with string keys")
    return value


def load_json(raw: str | bytes) -> object:
    return cast(object, json.loads(raw))


def load_document(raw: str | bytes) -> Document:
    return document(load_json(raw))


def string_field(record: Document, key: str) -> str:
    value = record[key]
    if not isinstance(value, str):
        raise TypeError(f"Expected a string field: {key}")
    return value
