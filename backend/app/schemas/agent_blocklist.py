"""V2b : requête de l'agent pour sa liste de blocage. Strict : aucun champ inconnu, aucune coercition.

L'agent y rapporte ce qu'il a appliqué en dernier ; le backend répond avec la liste à appliquer.
L'erreur est une CATÉGORIE (ex. nft_failed), jamais un texte libre : rien de sensible ne remonte."""
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.schemas.agent_heartbeat import CATEGORY


class BlocklistRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_version: StrictInt = Field(alias="schema")
    applied_version: Optional[str] = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    applied_mode: Optional[Literal["simulate", "enforce"]] = None
    applied_count: Optional[StrictInt] = Field(default=None, ge=0, le=100_000)
    error: Optional[str] = Field(default=None, pattern=CATEGORY)

    @field_validator("schema_version")
    @classmethod
    def _version(cls, v: int) -> int:
        if v != 1:
            raise ValueError("version de schéma non prise en charge")
        return v
