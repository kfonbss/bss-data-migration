"""Deterministic legacy-key -> UUID mapping from configs/id_namespaces.yaml."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from src.config.config_loader import load_yaml


@dataclass
class IdRegistry:
    tenant: str
    fmt: str
    entities: set[str]
    # (entity, legacy_id) -> (uuid, origin, source_ref)
    issued: dict[tuple[str, str], tuple[UUID, str, str]] = field(default_factory=dict)

    @classmethod
    def load(cls, tenant: str) -> "IdRegistry":
        config = load_yaml("configs/id_namespaces.yaml")
        return cls(
            tenant=tenant.upper(),
            fmt=config["format"],
            entities=set(config["entities"].keys()),
        )

    def _check(self, entity: str) -> None:
        if entity not in self.entities:
            raise KeyError(f"Entity '{entity}' is not registered in configs/id_namespaces.yaml")

    def compute(self, entity: str, legacy_id: Any) -> UUID:
        """The UUID for a legacy key, without recording it."""
        self._check(entity)
        name = self.fmt.format(tenant=self.tenant, entity=entity, legacy_id=str(legacy_id).strip())
        return uuid5(NAMESPACE_URL, name)

    def generate(self, entity: str, legacy_id: Any, source_ref: str) -> UUID:
        """The UUID for a legacy key, recorded for the crosswalk."""
        value = self.compute(entity, legacy_id)
        self.issued[(entity, str(legacy_id).strip())] = (value, "generated", source_ref)
        return value

    def match(self, entity: str, legacy_id: Any, existing: UUID, source_ref: str) -> UUID:
        """Record that a legacy key maps to a row that already exists in the target."""
        self._check(entity)
        self.issued[(entity, str(legacy_id).strip())] = (existing, "matched", source_ref)
        return existing

    def get(self, entity: str, legacy_id: Any) -> UUID | None:
        hit = self.issued.get((entity, str(legacy_id).strip()))
        return hit[0] if hit else None
