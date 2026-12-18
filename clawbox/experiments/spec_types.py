from enum import StrEnum


class WorkloadSource(StrEnum):
    SWE_REBENCH = "swe_rebench"
    RECORDED_TRACE = "recorded_trace"
    SYNTHETIC = "synthetic"


class SessionAssignment(StrEnum):
    SINGLE_CASE = "single_case"
    ROUND_ROBIN = "round_robin"
    UNIQUE = "unique"
    GROUPED = "grouped"


class ArrivalSchedule(StrEnum):
    BURST = "burst"
    FIXED_STAGGER = "fixed_stagger"
    POISSON = "poisson"
    NORMAL = "normal"


class AgentDriver(StrEnum):
    OPENCLAW = "openclaw"


class InferenceBackend(StrEnum):
    API = "api"
    REPLAY = "replay"
    SERVING_SIM = "serving_sim"


class AdmissionPolicy(StrEnum):
    OFF = "off"
    FIXED = "fixed"
    PREDICTED = "predicted"


class RuntimeControl(StrEnum):
    OFF = "off"
    EXPLICIT = "explicit"

    @property
    def adaptive(self):
        return self is self.EXPLICIT


class ReclamationPolicy(StrEnum):
    RESIDENT = "resident"
    SNAPSHOT_PAUSE = "snapshot_pause"


class EvictionPolicy(StrEnum):
    NONE = "none"
    WAIT_AWARE_PRESSURE = "wait_aware_pressure"
    GPU_AWARE_PRESSURE = "gpu_aware_pressure"


class SnapshotTier(StrEnum):
    LOCAL = "local"
    WARM = "warm"
    COLD = "cold"


class RestorePolicy(StrEnum):
    NONE = "none"
    REACTIVE = "reactive"
