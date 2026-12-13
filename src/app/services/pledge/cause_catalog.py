"""Loader for ``data/pledge/causes.v1.yaml``, the Mirror Pledge cause catalog.

The catalog is the closed set of cause categories (one per Figma
Component 7 icon). Partner organisations are deliberately not catalog data:
they are picked per cycle and stored on the ``pledge-cycles`` row with an
agreement reference, so the schema here forbids extra fields.

Validated at load (ids well-formed and unique, icons from the Figma set), so
a bad edit fails at boot rather than at request time.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from ...core.exceptions import ConfigLoadError
from ..reflection import _config_io

_DEFAULT_RELATIVE_PATH = "src/app/data/pledge/causes.v1.yaml"
_ENV_VAR = "PLEDGE_CAUSE_CATALOG_PATH"

# The variants of Figma "Component 7" (8162:2360).
CauseIcon = Literal[
    "women+child",
    "human rights",
    "education",
    "environmental",
    "animal welfare",
    "cancer ribbon",
    "mental",
]


class Cause(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    cause_id: str = Field(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")
    icon: CauseIcon
    name: str = Field(min_length=1)
    description: Optional[str] = None


class CauseCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int
    causes: List[Cause] = Field(min_length=1)

    def by_id(self) -> Dict[str, Cause]:
        return {c.cause_id: c for c in self.causes}

    def get(self, cause_id: str) -> Cause:
        """Raises KeyError for an unknown cause."""
        return self.by_id()[cause_id]


@lru_cache(maxsize=1)
def load_cause_catalog() -> CauseCatalog:
    catalog = _config_io.load_yaml_with_model(
        _ENV_VAR, _DEFAULT_RELATIVE_PATH, CauseCatalog
    )
    ids = [c.cause_id for c in catalog.causes]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise ConfigLoadError(f"cause catalog has duplicate cause_id: {duplicates}")
    return catalog


_config_io.register_clear(load_cause_catalog.cache_clear)
