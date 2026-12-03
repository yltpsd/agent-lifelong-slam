"""Fail-closed consumer contract for `/go2edge/localization/gate`."""

import math
import re
import time

from .wire_contract import SCHEMA


_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class GateError(ValueError):
    pass


def _safe_identifier(value, name):
    if not isinstance(value, str) or value in (".", ".."):
        raise GateError("{} is invalid".format(name))
    if not _IDENTIFIER_RE.fullmatch(value):
        raise GateError("{} is invalid".format(name))
    return value


def _integer(value, name, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise GateError("{} must be an integer >= {}".format(name, minimum))
    return value


def _map_base(value):
    if not isinstance(value, dict) or not {"x", "y", "yaw"}.issubset(value):
        raise GateError("reliable gate requires map_base")
    result = {}
    for name in ("x", "y", "yaw"):
        raw = value[name]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise GateError("map_base.{} must be numeric".format(name))
        result[name] = float(raw)
        if not math.isfinite(result[name]):
            raise GateError("map_base.{} must be finite".format(name))
    result["yaw"] = math.atan2(math.sin(result["yaw"]), math.cos(result["yaw"]))
    return result


class GateTracker:
    """Bind one localization identity and invalidate on malformed/stale input."""

    def __init__(
        self,
        *,
        expected_session_id,
        expected_map_id,
        expected_manifest_sha256,
        timeout_s=1.5,
        monotonic=time.monotonic,
    ):
        self.expected_session_id = _safe_identifier(
            expected_session_id, "expected_session_id"
        )
        self.expected_map_id = _safe_identifier(expected_map_id, "expected_map_id")
        if not isinstance(expected_manifest_sha256, str) or not _SHA256_RE.fullmatch(
            expected_manifest_sha256
        ):
            raise GateError("expected manifest SHA-256 is invalid")
        self.expected_manifest = expected_manifest_sha256
        self.timeout_s = float(timeout_s)
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0.0:
            raise GateError("timeout_s must be positive")
        self.monotonic = monotonic
        self.last_received_at = None
        self.last_bridge_sequence = 0
        self.last_gate_sequence = 0
        self.last_source_sequence = 0
        self.last_adapter_sequence = 0
        self.last_alignment_epoch = 0
        self.latest = None
        self.failure_reason = "no localization gate received"

    def invalidate(self, reason):
        self.latest = None
        self.last_received_at = None
        self.failure_reason = str(reason or "localization gate invalid")[:512]

    def update(self, payload):
        try:
            parsed = self._parse(payload)
        except GateError as error:
            self.invalidate(str(error))
            raise
        self.latest = parsed
        self.last_received_at = self.monotonic()
        self.last_bridge_sequence = parsed["bridge_sequence"]
        self.last_gate_sequence = parsed["gate_sequence"]
        self.last_source_sequence = parsed["source_sequence"]
        self.last_adapter_sequence = parsed["adapter_sequence"]
        self.last_alignment_epoch = parsed["alignment_epoch"]
        self.failure_reason = ""
        return self.snapshot()

    def _parse(self, payload):
        if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
            raise GateError("localization gate schema mismatch")
        session_id = _safe_identifier(payload.get("session_id"), "session_id")
        map_id = _safe_identifier(payload.get("map_id"), "map_id")
        manifest = payload.get("map_manifest_sha256")
        if session_id != self.expected_session_id:
            raise GateError("localization gate session mismatch")
        if map_id != self.expected_map_id or manifest != self.expected_manifest:
            raise GateError("localization gate map identity mismatch")
        gate_sequence = _integer(payload.get("gate_sequence"), "gate_sequence", 1)
        sequence = _integer(payload.get("bridge_sequence"), "bridge_sequence")
        source_sequence = _integer(payload.get("source_sequence"), "source_sequence")
        adapter_sequence = _integer(payload.get("adapter_sequence"), "adapter_sequence")
        epoch = _integer(payload.get("alignment_epoch"), "alignment_epoch")
        if gate_sequence <= self.last_gate_sequence:
            raise GateError("gate sequence is not strictly increasing")
        if sequence < self.last_bridge_sequence:
            raise GateError("bridge sequence moved backwards")
        if source_sequence < self.last_source_sequence:
            raise GateError("source sequence moved backwards")
        if adapter_sequence < self.last_adapter_sequence:
            raise GateError("adapter sequence moved backwards")
        if epoch < self.last_alignment_epoch:
            raise GateError("alignment epoch moved backwards")
        reliable = payload.get("reliable")
        estimate_available = payload.get("estimate_available")
        pose_valid = payload.get("pose_valid")
        if not all(
            isinstance(value, bool)
            for value in (reliable, estimate_available, pose_valid)
        ):
            raise GateError("gate validity fields must be boolean")
        if reliable != (estimate_available and pose_valid):
            raise GateError("reliable disagrees with atomic validity")
        expected_mode = "mid360_lio" if reliable else "mid360_invalid"
        if payload.get("mode") != expected_mode:
            raise GateError("gate mode disagrees with reliability")
        result = {
            "schema": SCHEMA,
            "session_id": session_id,
            "map_id": map_id,
            "map_manifest_sha256": manifest,
            "alignment_epoch": epoch,
            "source_sequence": source_sequence,
            "adapter_sequence": adapter_sequence,
            "bridge_sequence": sequence,
            "gate_sequence": gate_sequence,
            "reliable": reliable,
            "estimate_available": estimate_available,
            "pose_valid": pose_valid,
            "mode": expected_mode,
            "reason": str(payload.get("reason") or "unknown")[:512],
            "map_base": None,
        }
        if reliable:
            result["map_base"] = _map_base(payload.get("map_base"))
        elif "map_base" in payload:
            raise GateError("invalid gate must not carry map_base")
        return result

    def snapshot(self):
        if self.latest is None or self.last_received_at is None:
            return {
                "reliable": False,
                "mode": "mid360_invalid",
                "reason": self.failure_reason,
                "map_base": None,
            }
        age = self.monotonic() - self.last_received_at
        if age > self.timeout_s:
            return {
                "reliable": False,
                "mode": "mid360_invalid",
                "reason": "localization gate receive timeout",
                "map_base": None,
                "source_age_s": age,
            }
        output = dict(self.latest)
        output["source_age_s"] = age
        return output
