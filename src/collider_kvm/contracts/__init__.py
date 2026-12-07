"""Version 1.0 public records and backend seam; see docs/contracts-v1.md."""

from collider_kvm.contracts.actions import (
    Acknowledgement,
    Action,
    ActionError,
    ActionKind,
    ActionProposal,
    KeyPress,
    MediaEject,
    MediaMount,
    Operation,
    PointerClick,
    PointerMove,
    Power,
    ReleaseAll,
    Scroll,
)
from collider_kvm.contracts.backend import (
    Backend,
    BackendStatus,
    Capabilities,
    ContractViolation,
    validate_action,
)
from collider_kvm.contracts.observations import (
    CaptureMetadata,
    CoordinateTransform,
    Dimensions,
    Observation,
    Point,
)
from collider_kvm.contracts.tasks import (
    AgentTask,
    FaultConfiguration,
    TaskBudgets,
    TaskManifest,
)

__all__ = [
    "Action",
    "ActionError",
    "ActionKind",
    "ActionProposal",
    "Acknowledgement",
    "AgentTask",
    "Backend",
    "BackendStatus",
    "Capabilities",
    "CaptureMetadata",
    "ContractViolation",
    "CoordinateTransform",
    "Dimensions",
    "FaultConfiguration",
    "KeyPress",
    "MediaEject",
    "MediaMount",
    "Observation",
    "Operation",
    "Point",
    "PointerClick",
    "PointerMove",
    "Power",
    "ReleaseAll",
    "Scroll",
    "TaskBudgets",
    "TaskManifest",
    "validate_action",
]
