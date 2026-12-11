"""Identifiers and objectives shared by controller protocols."""

from typing import Annotated

from pydantic import Field

Name = Annotated[
    str, Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$")
]
Objective = Annotated[str, Field(min_length=1, max_length=8192, pattern=r"\S")]
SKILL_NAME_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
SkillName = Annotated[str, Field(max_length=64, pattern=SKILL_NAME_PATTERN)]
