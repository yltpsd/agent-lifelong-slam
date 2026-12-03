"""Receiver-side validation for the MID360 gateway wire contract."""

import hashlib
import hmac
import json
import math
import re


SCHEMA = "go2edge.mid360.localization.v1"
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


class ContractError(ValueError):
    pass


def _integer(value, name, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ContractError("{} must be an integer >= {}".format(name, minimum))
    return value


def _identifier(value, name):
    if not isinstance(value, str):
        raise ContractError("{} must be a string".format(name))
    if value in (".", "..") or not _IDENTIFIER_RE.fullmatch(value):
        raise ContractError("{} is not a safe identifier".format(name))
    return value


def _sha256(value):
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ContractError("manifest_sha256 must be lowercase hexadecimal")
    return value


def _planar(value, name):
    if not isinstance(value, dict) or set(value) != {"x", "y", "yaw"}:
        raise ContractError("{} must contain exactly x, y and yaw".format(name))
    output = {}
    for field in ("x", "y", "yaw"):
        raw = value[field]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise ContractError("{}.{} must be numeric".format(name, field))
        output[field] = float(raw)
        if not math.isfinite(output[field]):
            raise ContractError("{}.{} must be finite".format(name, field))
    output["yaw"] = math.atan2(math.sin(output["yaw"]), math.cos(output["yaw"]))
    return output


def _canonical_bytes(packet):
    return json.dumps(
        packet, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _verify_mac(packet, secret):
    supplied = packet.get("mac_sha256")
    if not isinstance(supplied, str) or not _SHA256_RE.fullmatch(supplied):
        raise ContractError("packet MAC is missing or malformed")
    unsigned = dict(packet)
    unsigned.pop("mac_sha256", None)
    expected = hmac.new(secret, _canonical_bytes(unsigned), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(supplied, expected):
        raise ContractError("packet MAC does not match")


def _compose(first, second):
    cosine = math.cos(first["yaw"])
    sine = math.sin(first["yaw"])
    return {
        "x": first["x"] + cosine * second["x"] - sine * second["y"],
        "y": first["y"] + sine * second["x"] + cosine * second["y"],
        "yaw": math.atan2(
            math.sin(first["yaw"] + second["yaw"]),
            math.cos(first["yaw"] + second["yaw"]),
        ),
    }


def validate_packet(
    packet,
    *,
    expected_session_id,
    expected_map_id,
    expected_manifest_sha256,
    secret,
    now_unix_ns,
    max_age_ns,
    future_tolerance_ns,
    max_composition_error_m,
    max_composition_error_rad
):
    if not isinstance(secret, bytes) or len(secret) < 16:
        raise ContractError("gateway secret must contain at least 16 bytes")
    if not isinstance(packet, dict) or packet.get("schema") != SCHEMA:
        raise ContractError("gateway schema mismatch")
    _verify_mac(packet, secret)
    sequence = _integer(packet.get("bridge_sequence"), "bridge_sequence", 1)
    sent_ns = _integer(packet.get("sent_unix_ns"), "sent_unix_ns", 1)
    pose_ns = _integer(packet.get("pose_unix_ns"), "pose_unix_ns")
    if sent_ns > now_unix_ns + future_tolerance_ns:
        raise ContractError("packet timestamp is in the future")
    if now_unix_ns - sent_ns > max_age_ns:
        raise ContractError("packet timestamp is stale")
    identity = packet.get("identity")
    if not isinstance(identity, dict):
        raise ContractError("identity object is missing")
    session_id = _identifier(identity.get("session_id"), "session_id")
    map_id = _identifier(identity.get("map_id"), "map_id")
    manifest = _sha256(identity.get("manifest_sha256"))
    if session_id != expected_session_id:
        raise ContractError("session identity mismatch")
    if map_id != expected_map_id or manifest != expected_manifest_sha256:
        raise ContractError("map identity mismatch")
    for field in ("alignment_epoch", "source_sequence", "adapter_sequence"):
        _integer(identity.get(field), field)
    reliable = packet.get("reliable")
    if not isinstance(reliable, bool):
        raise ContractError("reliable must be boolean")
    mode = "mid360_lio" if reliable else "mid360_invalid"
    if packet.get("mode") != mode:
        raise ContractError("mode and reliability disagree")
    result = {
        "bridge_sequence": sequence,
        "sent_unix_ns": sent_ns,
        "pose_unix_ns": pose_ns,
        "identity": identity,
        "reliable": reliable,
        "mode": mode,
        "reason": str(packet.get("reason") or "unknown")[:512],
    }
    if reliable:
        if pose_ns <= 0:
            raise ContractError("reliable packet requires a pose timestamp")
        if pose_ns > now_unix_ns + future_tolerance_ns:
            raise ContractError("pose timestamp is in the future")
        if now_unix_ns - pose_ns > max_age_ns:
            raise ContractError("pose timestamp is stale")
        map_base = _planar(packet.get("map_base"), "map_base")
        map_odom = _planar(packet.get("map_odom"), "map_odom")
        odom_base = _planar(packet.get("odom_base"), "odom_base")
        composed = _compose(map_odom, odom_base)
        distance = math.hypot(
            map_base["x"] - composed["x"], map_base["y"] - composed["y"]
        )
        yaw_error = abs(
            math.atan2(
                math.sin(map_base["yaw"] - composed["yaw"]),
                math.cos(map_base["yaw"] - composed["yaw"]),
            )
        )
        if distance > max_composition_error_m or yaw_error > max_composition_error_rad:
            raise ContractError("TF composition disagrees with atomic planar pose")
        result.update(
            map_base=map_base, map_odom=map_odom, odom_base=odom_base
        )
    else:
        for field in ("map_base", "map_odom", "odom_base"):
            if field in packet:
                raise ContractError("invalid packet carries {}".format(field))
        result.update(map_base=None, map_odom=None, odom_base=None)
    return result
