"""Task contract models for A.E.B.

Implements Task, Step, and GoalRequest according to DECISION-CONTRACT.md.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional
from enum import Enum
import uuid
import math
import re


class TaskStatus(Enum):
    """Task lifecycle states (maps to Goal states)."""
    ADMITTED = "admitted"
    ACCEPTED = "accepted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    CANCELED = "canceled"
    UNKNOWN = "unknown"


class StepStatus(Enum):
    """Step execution states (maps to Command states)."""
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


class ContractError(Exception):
    """Base exception for contract violations."""
    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(f"{code}: {message}")


def validate_uuid(value: str, field_name: str) -> None:
    """Validate UUID v4 format."""
    if not value or not isinstance(value, str):
        raise ContractError("INVALID_OWNER", f"{field_name} cannot be empty")

    uuid_pattern = re.compile(
        r'^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$',
        re.IGNORECASE
    )
    if not uuid_pattern.match(value):
        raise ContractError("INVALID_OWNER", f"{field_name} must be valid UUID v4")


def validate_non_empty_string(value: str, field_name: str, max_length: int) -> None:
    """Validate non-empty string with length limit."""
    if not value or not isinstance(value, str) or not value.strip():
        raise ContractError("EMPTY_GOAL", f"{field_name} cannot be empty")

    if len(value) > max_length:
        raise ContractError(
            "GOAL_TOO_LONG",
            f"{field_name} exceeds {max_length} characters",
            {"length": len(value), "max": max_length}
        )


def validate_number(value: Any, field_name: str) -> None:
    """Validate number is finite."""
    if isinstance(value, (int, float)):
        if math.isnan(value) or math.isinf(value):
            raise ContractError("INVALID_NUMBER", f"{field_name} cannot be NaN or Infinity")
    elif isinstance(value, dict):
        for k, v in value.items():
            validate_number(v, f"{field_name}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            validate_number(v, f"{field_name}[{i}]")


def validate_positive_int(value: int, field_name: str) -> None:
    """Validate positive integer."""
    if not isinstance(value, int) or value <= 0:
        raise ContractError("NEGATIVE_LEASE", f"{field_name} must be > 0")


@dataclass
class GoalRequest:
    """Goal request received from EX (parsed from ZMQ message)."""
    schema_version: str
    goal_id: str
    ex_session_id: str
    goal_text_en: str
    allowed_actions: List[str]
    parameters: Dict[str, Any]
    completion_timeout_ms: int
    lease_ms: int
    timestamp_ms: int

    def __post_init__(self):
        # Schema version
        if self.schema_version != "1.0":
            raise ContractError("UNSUPPORTED_SCHEMA", f"Unsupported schema version: {self.schema_version}")

        # UUIDs
        validate_uuid(self.goal_id, "goal_id")
        validate_uuid(self.ex_session_id, "ex_session_id")

        # Goal text
        validate_non_empty_string(self.goal_text_en, "goal_text_en", 500)

        # Allowed actions
        if not self.allowed_actions or not isinstance(self.allowed_actions, list):
            raise ContractError("MISSING_PARAMS", "allowed_actions cannot be empty")

        for action in self.allowed_actions:
            if not action or not isinstance(action, str):
                raise ContractError("UNKNOWN_ACTION", f"Invalid action id: {action}")

        # Parameters
        if self.parameters is not None:
            validate_number(self.parameters, "parameters")

        # Timeouts
        validate_positive_int(self.completion_timeout_ms, "completion_timeout_ms")
        validate_positive_int(self.lease_ms, "lease_ms")

        if self.lease_ms <= self.completion_timeout_ms:
            raise ContractError(
                "LEASE_TOO_SHORT",
                f"lease_ms ({self.lease_ms}) must be > completion_timeout_ms ({self.completion_timeout_ms})"
            )

        # Timestamp
        validate_positive_int(self.timestamp_ms, "timestamp_ms")

    @classmethod
    def from_zmq_payload(cls, payload: Dict[str, Any]) -> "GoalRequest":
        """Parse from ZMQ decision.goal.submit payload."""
        completion = payload["completion"]
        return cls(
            schema_version=payload["schema_version"],
            goal_id=payload["goal_id"],
            ex_session_id=payload["ex_session_id"],
            goal_text_en=payload["goal_text_en"],
            allowed_actions=payload["allowed_actions"],
            parameters=payload.get("parameters", {}),
            completion_timeout_ms=completion["timeout_ms"],
            lease_ms=payload["lease_ms"],
            timestamp_ms=payload["timestamp_ms"]
        )

    def payload_hash(self) -> str:
        """Compute hash for idempotency check (excludes timestamp_ms)."""
        import hashlib
        import json

        data = {
            "schema_version": self.schema_version,
            "goal_id": self.goal_id,
            "ex_session_id": self.ex_session_id,
            "goal_text_en": self.goal_text_en,
            "allowed_actions": self.allowed_actions,
            "parameters": self.parameters,
            "completion_timeout_ms": self.completion_timeout_ms,
            "lease_ms": self.lease_ms
        }

        canonical = json.dumps(data, sort_keys=True)
        return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass
class Step:
    """Single action execution step."""
    step_id: str
    action_id: str
    params: Dict[str, Any]
    status: StepStatus
    result: Optional[Dict[str, Any]] = None
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action_id": self.action_id,
            "params": self.params,
            "status": self.status.value,
            "result": self.result,
            "error": self.error
        }


@dataclass
class Task:
    """Internal task representation in AEB."""
    task_id: str  # Maps to goal_id
    ex_session_id: str
    goal_text_en: str
    allowed_actions: List[str]
    parameters: Dict[str, Any]
    status: TaskStatus
    steps: List[Step]
    revision: int = 1
    created_ms: int = 0
    updated_ms: int = 0
    payload_hash: Optional[str] = None

    def can_transition_to(self, new_status: TaskStatus) -> bool:
        """Check if state transition is legal."""
        transitions = {
            TaskStatus.ADMITTED: [TaskStatus.ACCEPTED, TaskStatus.CANCELED],
            TaskStatus.ACCEPTED: [TaskStatus.RUNNING, TaskStatus.CANCELED],
            TaskStatus.RUNNING: [
                TaskStatus.SUCCEEDED,
                TaskStatus.FAILED,
                TaskStatus.TIMED_OUT,
                TaskStatus.CANCELED,
                TaskStatus.UNKNOWN
            ],
            # Terminal states
            TaskStatus.SUCCEEDED: [],
            TaskStatus.FAILED: [],
            TaskStatus.TIMED_OUT: [],
            TaskStatus.CANCELED: [],
            TaskStatus.UNKNOWN: []
        }

        return new_status in transitions.get(self.status, [])

    def transition_to(self, new_status: TaskStatus) -> None:
        """Transition to new status with validation."""
        if not self.can_transition_to(new_status):
            raise ContractError(
                "INVALID_STATE_TRANSITION",
                f"Cannot transition from {self.status.value} to {new_status.value}"
            )

        self.status = new_status
        self.revision += 1

    def add_step(self, action_id: str, params: Dict[str, Any]) -> Step:
        """Add new step with validation."""
        if action_id not in self.allowed_actions:
            raise ContractError(
                "ACTION_NOT_ALLOWED",
                f"Action '{action_id}' not in allowed_actions"
            )

        validate_number(params, "params")

        step = Step(
            step_id=str(uuid.uuid4()),
            action_id=action_id,
            params=params,
            status=StepStatus.PENDING
        )

        self.steps.append(step)
        return step

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "ex_session_id": self.ex_session_id,
            "goal_text_en": self.goal_text_en,
            "allowed_actions": self.allowed_actions,
            "parameters": self.parameters,
            "status": self.status.value,
            "steps": [s.to_dict() for s in self.steps],
            "revision": self.revision,
            "created_ms": self.created_ms,
            "updated_ms": self.updated_ms
        }

    @classmethod
    def from_goal_request(cls, request: GoalRequest, created_ms: int) -> "Task":
        """Create task from goal request."""
        return cls(
            task_id=request.goal_id,
            ex_session_id=request.ex_session_id,
            goal_text_en=request.goal_text_en,
            allowed_actions=request.allowed_actions,
            parameters=request.parameters,
            status=TaskStatus.ADMITTED,
            steps=[],
            revision=1,
            created_ms=created_ms,
            updated_ms=created_ms,
            payload_hash=request.payload_hash()
        )


def validate_action_exists(action_id: str, registered_actions: List[str]) -> None:
    """Validate action is registered."""
    if action_id not in registered_actions:
        raise ContractError(
            "UNKNOWN_ACTION",
            f"Action '{action_id}' not registered",
            {
                "unknown_actions": [action_id],
                "available_actions": registered_actions
            }
        )
