from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from backend.repositories import RepositoryImpl


class ServiceImpl[R: RepositoryImpl](BaseModel):
    repository: R

    model_config = ConfigDict(arbitrary_types_allowed=True)
