"""Configuration of CPU-informed native KV replacement."""
from pydantic import BaseModel, ConfigDict, Field


class CpuKVSpec(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    horizon_s: float = Field(default=2., gt=0)
    ready_grace_s: float = Field(default=1., gt=0)
    scan_blocks: int = Field(default=256, ge=1)
    reorder_kv: bool = True
    rank_native_pauses: bool = False
    pause_horizon_s: float = Field(default=5., gt=0)
