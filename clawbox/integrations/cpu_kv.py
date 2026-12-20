"""Configuration of CPU-informed native KV replacement."""
from pydantic import BaseModel, ConfigDict, Field, model_validator


class CpuKVSpec(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    horizon_s: float = Field(default=2., gt=0)
    ready_grace_s: float = Field(default=1., gt=0)
    scan_blocks: int = Field(default=256, ge=1)
    reorder_kv: bool = True
    rank_native_pauses: bool = False
    lend_native_reservations: bool = False
    pause_horizon_s: float = Field(default=5., gt=0)

    @model_validator(mode='after')
    def lending_requires_native_signals(self):
        if self.lend_native_reservations and not self.rank_native_pauses:
            raise ValueError('lend_native_reservations requires rank_native_pauses')
        return self
