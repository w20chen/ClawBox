"""Shared input contract for the managed simulator and its launcher."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ReturnCacheSpec(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True, allow_inf_nan=False)

    trigger: Literal['tool-finished', 'timer', 'demand'] = 'tool-finished'
    budget_mib: int = Field(default=4096, gt=0)
    min_tokens: int = Field(default=16384, gt=0)
    protect_after_seconds: float = Field(default=5., gt=0)
    prefetch_after_seconds: float = Field(default=30., gt=0)
    ttl_seconds: float = Field(default=120., gt=0)

    @model_validator(mode='after')
    def check_window(self):
        if not (self.protect_after_seconds <= self.prefetch_after_seconds
                < self.protect_after_seconds + self.ttl_seconds):
            raise ValueError('return_cache prefetch must fall within the protection window')
        return self
