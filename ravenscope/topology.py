"""Validated, dependency-free YAML for APs, receivers, and sensing links."""

from __future__ import annotations

import ast
import ipaddress
import json
import math
import os
import re
import stat
import tempfile

from .capture.base import normalize_bssid

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_ROOT_KEYS = ("access_points", "receivers", "sensing_links")
_LIST_FIELDS = {
    "access_points": {"bssids"},
    "receivers": {"allowed_sources"},
    "sensing_links": set(),
}


def _strip_comment(line: str) -> str:
    quote = None
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
        elif char == "\\" and quote == '"':
            escaped = True
        elif quote:
            if char == quote:
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#":
            return line[:index]
    return line


def _scalar(value: str, field: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{field} must not be empty")
    if value[0] in ("'", '"'):
        try:
            value = (json.loads(value) if value[0] == '"'
                     else ast.literal_eval(value))
        except (ValueError, SyntaxError, json.JSONDecodeError) as exc:
            raise ValueError(f"invalid quoted {field}") from exc
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
    elif value.startswith(("[", "{", "|", ">")):
        raise ValueError(f"{field} must be a plain or quoted string")
    value = value.strip()
    if not value:
        raise ValueError(f"{field} must not be empty")
    return value


def _as_id(value, field):
    value = _scalar(value, field)
    if not _ID_RE.fullmatch(value):
        raise ValueError(f"{field} must use letters, digits, '.', '_' or '-'")
    return value


def _as_bool(value, field):
    normalized = _scalar(value, field).lower()
    if normalized not in ("true", "false"):
        raise ValueError(f"{field} must be true or false")
    return normalized == "true"


def _as_int(value, field, minimum, maximum):
    try:
        number = int(_scalar(value, field), 10)
    except ValueError as exc:
        raise ValueError(f"{field} must be an integer") from exc
    if not minimum <= number <= maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return number


def load_topology(path: str) -> dict:
    """Parse and validate the supported YAML subset for the sensing topology."""
    try:
        with open(os.path.expanduser(path), "r", encoding="utf-8") as stream:
            lines = stream.readlines()
    except OSError as exc:
        raise ValueError(f"cannot read topology configuration: {exc}") from exc

    config = {key: [] for key in _ROOT_KEYS}
    root_seen = set()
    section = current = list_field = list_item = None
    current_fields = set()

    for number, raw in enumerate(lines, 1):
        if "\t" in raw:
            raise ValueError(f"line {number}: tabs are not allowed in YAML indentation")
        line = _strip_comment(raw.rstrip("\r\n")).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        text = line.strip()

        if indent == 0:
            key, separator, value = text.partition(":")
            if not separator or value.strip() or key not in _ROOT_KEYS:
                raise ValueError(
                    f"line {number}: expected one of: {', '.join(_ROOT_KEYS)}")
            if key in root_seen:
                raise ValueError(f"line {number}: duplicate top-level key {key!r}")
            root_seen.add(key)
            section = key
            current = None
            list_field = None
            continue

        if section is None:
            raise ValueError(f"line {number}: expected a top-level section")

        if indent == 2 and text.startswith("- "):
            key, separator, value = text[2:].partition(":")
            if not separator or key.strip() != "id":
                raise ValueError(f"line {number}: each {section} entry must start with '- id:'")
            current = {"id": _as_id(value, f"line {number} {section} id")}
            current_fields = {"id"}
            config[section].append(current)
            list_field = None
            list_item = None
            continue

        if current is None:
            raise ValueError(f"line {number}: list entry expected under {section!r}")

        if indent == 6 and text.startswith("- "):
            if list_field not in _LIST_FIELDS[section]:
                raise ValueError(f"line {number}: list item outside a list field")
            item_text = text[2:].strip()
            key, separator, value = item_text.partition(":")
            if section == "access_points" and list_field == "bssids" and (
                    separator and key.strip() == "bssid"):
                list_item = {
                    "bssid": _scalar(
                        value, f"line {number} BSSID item"),
                }
                current[list_field].append(list_item)
            else:
                current[list_field].append(
                    _scalar(item_text, f"line {number} {list_field} item"))
                list_item = None
            continue

        if (indent == 8 and section == "access_points" and
                list_field == "bssids" and isinstance(list_item, dict)):
            key, separator, value = text.partition(":")
            key = key.strip()
            if not separator or key not in (
                    "label", "band", "channel"):
                raise ValueError(
                    f"line {number}: unsupported BSSID metadata field {key!r}")
            if key in list_item:
                raise ValueError(
                    f"line {number}: duplicate BSSID metadata field {key!r}")
            list_item[key] = value.strip()
            continue

        if indent == 4:
            key, separator, value = text.partition(":")
            key = key.strip()
            allowed = {
                "access_points": {"name", "location", "bssids"},
                "receivers": {
                    "name", "type", "location", "interface", "node_id",
                    "expected_node_id",
                    "allowed_sources", "bind_address", "port",
                    "management_address",
                    "calibration_seconds", "csi_algorithm",
                    "ruview_top_k", "ruview_presence_threshold",
                    "ruview_max_subcarriers",
                },
                "sensing_links": {
                    "receiver", "measurement", "enabled",
                },
            }[section]
            if not separator or key not in allowed:
                raise ValueError(
                    f"line {number}: unsupported {section} field {key!r}")
            if key in current_fields:
                raise ValueError(f"line {number}: duplicate field {key!r}")
            current_fields.add(key)
            if key in _LIST_FIELDS[section]:
                if value.strip():
                    raise ValueError(
                        f"line {number}: use an indented list under {key!r}")
                current[key] = []
                list_field = key
                list_item = None
            else:
                list_field = None
                list_item = None
                current[key] = value.strip()
            continue

        raise ValueError(f"line {number}: invalid indentation or unsupported YAML")

    if root_seen != set(_ROOT_KEYS):
        missing = sorted(set(_ROOT_KEYS) - root_seen)
        raise ValueError("missing top-level section(s): " + ", ".join(missing))

    aps, receivers, links = (
        config["access_points"], config["receivers"], config["sensing_links"])
    if not receivers:
        raise ValueError("'receivers' must contain at least one receiver")
    if not links:
        raise ValueError("'sensing_links' must contain at least one link")

    def unique_ids(records, label):
        ids = [record["id"] for record in records]
        if len(set(ids)) != len(ids):
            raise ValueError(f"{label} IDs must be unique")

    unique_ids(aps, "access point")
    unique_ids(receivers, "receiver")
    unique_ids(links, "sensing link")

    bssid_to_ap = {}
    ap_by_id = {}
    for ap in aps:
        if "name" not in ap or "location" not in ap or not ap.get("bssids"):
            raise ValueError(
                f"access point {ap['id']!r} requires name, location, and BSSIDs")
        ap["name"] = _scalar(ap["name"], "access point name")
        ap["location"] = _scalar(ap["location"], "access point location")
        normalized = []
        bssid_metadata = {}
        for value in ap["bssids"]:
            if isinstance(value, dict):
                if set(value) - {
                        "bssid", "label", "band", "channel"}:
                    raise ValueError("unsupported BSSID metadata field")
                if "bssid" not in value:
                    raise ValueError(
                        f"access point {ap['id']!r} BSSID entry requires bssid")
                bssid = normalize_bssid(
                    _scalar(value["bssid"], "BSSID"))
                metadata = {}
                for key in ("label", "band"):
                    if key in value:
                        metadata[key] = _scalar(value[key], f"BSSID {key}")
                if "channel" in value:
                    metadata["channel"] = _as_int(
                        value["channel"], "BSSID channel", 1, 233)
                if metadata:
                    bssid_metadata[bssid] = metadata
            else:
                bssid = normalize_bssid(value)
            if bssid in bssid_to_ap:
                raise ValueError(f"BSSID {bssid} is assigned more than once")
            bssid_to_ap[bssid] = ap["id"]
            normalized.append(bssid)
        ap["bssids"] = tuple(normalized)
        ap["bssid_metadata"] = bssid_metadata
        ap_by_id[ap["id"]] = ap

    receiver_by_id = {}
    linux_receivers = []
    for receiver in receivers:
        required = {"name", "location", "type"}
        if not required.issubset(receiver):
            raise ValueError(
                f"receiver {receiver['id']!r} requires name, type, and location")
        receiver["name"] = _scalar(receiver["name"], "receiver name")
        receiver["location"] = _scalar(receiver["location"], "receiver location")
        receiver_type = _scalar(receiver["type"], "receiver type").lower()
        if receiver_type not in ("linux_wifi", "esp32_csi"):
            raise ValueError(
                f"receiver {receiver['id']!r} type must be linux_wifi or esp32_csi")
        receiver["type"] = receiver_type
        if receiver_type == "linux_wifi":
            if "interface" not in receiver:
                raise ValueError(
                    f"linux_wifi receiver {receiver['id']!r} requires interface")
            receiver["interface"] = _scalar(
                receiver["interface"], "Linux Wi-Fi interface")
            linux_receivers.append(receiver)
            for forbidden in (
                    "node_id", "expected_node_id", "allowed_sources",
                    "bind_address", "port",
                    "management_address",
                    "calibration_seconds", "csi_algorithm", "ruview_top_k",
                    "ruview_presence_threshold", "ruview_max_subcarriers"):
                if forbidden in receiver:
                    raise ValueError(
                        f"linux_wifi receiver cannot set {forbidden}")
        else:
            if "interface" in receiver:
                raise ValueError("esp32_csi receiver cannot set interface")
            # Keep the legacy node_id field readable for compatibility, but
            # only the explicitly named expected_node_id is a strict runtime
            # expectation in dynamic identity mode.
            if "node_id" in receiver and "expected_node_id" in receiver:
                raise ValueError(
                    f"receiver {receiver['id']!r} cannot set both node_id "
                    "and expected_node_id")
            expected_node_id = receiver.get(
                "expected_node_id", receiver.get("node_id"))
            if expected_node_id is not None:
                clean_expected = _as_int(
                    expected_node_id, "expected CSI node_id", 0, 255)
                if "expected_node_id" in receiver:
                    receiver["expected_node_id"] = clean_expected
                else:
                    receiver["node_id"] = clean_expected
            sources = receiver.get("allowed_sources", [])
            if not sources:
                raise ValueError(
                    f"esp32_csi receiver {receiver['id']!r} requires allowed_sources")
            networks = []
            for source in sources:
                try:
                    network = ipaddress.ip_network(source, strict=False)
                except ValueError as exc:
                    raise ValueError(
                        f"invalid CSI allowed source {source!r}") from exc
                if network.version != 4:
                    raise ValueError("CSI allowed sources must be IPv4 networks")
                networks.append(str(network))
            receiver["allowed_sources"] = tuple(networks)
            if "management_address" in receiver:
                receiver["management_address"] = _scalar(
                    receiver["management_address"], "management_address")
                try:
                    ipaddress.IPv4Address(receiver["management_address"])
                except ipaddress.AddressValueError as exc:
                    raise ValueError(
                        "management_address must be an IPv4 address") from exc
            receiver["bind_address"] = _scalar(
                receiver.get("bind_address", "127.0.0.1"), "CSI bind_address")
            try:
                ipaddress.IPv4Address(receiver["bind_address"])
            except ipaddress.AddressValueError as exc:
                raise ValueError("CSI bind_address must be an IPv4 address") from exc
            receiver["port"] = _as_int(
                str(receiver.get("port", "5005")), "CSI port", 1, 65535)
            try:
                calibration = float(receiver.get("calibration_seconds", "30"))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError("CSI calibration_seconds must be a number") from exc
            if not math.isfinite(calibration) or calibration < 0:
                raise ValueError(
                    "CSI calibration_seconds must be finite and non-negative")
            receiver["calibration_seconds"] = calibration
            algorithm = _scalar(
                receiver.get("csi_algorithm", "ravenscope"),
                "CSI algorithm").lower()
            if algorithm not in ("ravenscope", "ruview_reference"):
                raise ValueError(
                    "csi_algorithm must be ravenscope or ruview_reference")
            receiver["csi_algorithm"] = algorithm
            receiver["ruview_top_k"] = _as_int(
                str(receiver.get("ruview_top_k", "8")),
                "RuView top-K", 1, 32)
            try:
                presence_threshold = float(
                    receiver.get("ruview_presence_threshold", "0"))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    "ruview_presence_threshold must be a number") from exc
            if (not math.isfinite(presence_threshold) or
                    not 0.0 <= presence_threshold <= 65.535):
                raise ValueError(
                    "ruview_presence_threshold must be between 0 and 65.535")
            receiver["ruview_presence_threshold"] = presence_threshold
            max_subcarriers = _as_int(
                str(receiver.get("ruview_max_subcarriers", "128")),
                "RuView max subcarriers", 128, 256)
            if max_subcarriers not in (128, 256):
                raise ValueError(
                    "ruview_max_subcarriers must be 128 or 256")
            receiver["ruview_max_subcarriers"] = max_subcarriers
        receiver_by_id[receiver["id"]] = receiver
    linux_interfaces = [receiver["interface"] for receiver in linux_receivers]
    if len(set(linux_interfaces)) != len(linux_interfaces):
        raise ValueError("each linux_wifi receiver must use a unique interface")

    seen_links = set()
    for link in links:
        required = {"receiver", "measurement"}
        if not required.issubset(link):
            raise ValueError(
                f"sensing link {link['id']!r} requires receiver and measurement")
        receiver_id = _as_id(link["receiver"], "sensing-link receiver")
        if receiver_id not in receiver_by_id:
            raise ValueError(
                f"sensing link {link['id']!r} references unknown receiver {receiver_id!r}")
        link["receiver"] = receiver_id
        measurement = _scalar(link["measurement"], "sensing-link measurement").lower()
        if measurement not in ("rssi", "csi"):
            raise ValueError("sensing-link measurement must be rssi or csi")
        receiver_type = receiver_by_id[receiver_id]["type"]
        if (measurement == "rssi" and receiver_type == "linux_wifi" and
                not aps):
            raise ValueError(
                "RSSI sensing links require at least one authorized access point")
        if (measurement == "csi" and receiver_type != "esp32_csi"):
            raise ValueError(
                "CSI sensing links require an esp32_csi receiver")
        link["measurement"] = measurement
        link["enabled"] = (
            _as_bool(link["enabled"], "sensing-link enabled")
            if "enabled" in link else True)
        identity = (receiver_id, measurement)
        if identity in seen_links:
            raise ValueError(
                f"duplicate {measurement} sensing link for receiver {receiver_id!r}")
        seen_links.add(identity)
        link["receiver_name"] = receiver_by_id[receiver_id]["name"]
        link["receiver_location"] = receiver_by_id[receiver_id]["location"]
        link["receiver_type"] = receiver_type
        if measurement == "csi":
            expected_node_id = receiver_by_id[receiver_id].get(
                "expected_node_id",
                receiver_by_id[receiver_id].get("node_id"))
            if expected_node_id is not None:
                # Compatibility for old topology/API consumers. The dynamic
                # route is populated only from validated runtime metadata.
                link["node_id"] = expected_node_id

    return config


def topology_capture_allowlist(config: dict) -> dict:
    """Return the AP-only shape consumed by the platform capture backends."""
    return {
        ap["name"]: {
            "id": ap["id"],
            "location": ap["location"],
            "bssids": ap["bssids"],
        }
        for ap in config["access_points"]
    }


def enabled_sensing_links(config: dict) -> list:
    return [link for link in config.get("sensing_links", ()) if link["enabled"]]


def save_topology(path: str, config: dict) -> None:
    """Atomically rewrite a validated topology while preserving file mode."""
    lines = []
    for section in _ROOT_KEYS:
        lines.append(f"{section}:")
        for record in config[section]:
            lines.append(f"  - id: {json.dumps(record['id'], ensure_ascii=False)}")
            if section == "access_points":
                lines.extend([
                    f"    name: {json.dumps(record['name'], ensure_ascii=False)}",
                    f"    location: {json.dumps(record['location'], ensure_ascii=False)}",
                    "    bssids:",
                ])
                metadata_by_bssid = record.get("bssid_metadata", {})
                for bssid in record["bssids"]:
                    metadata = metadata_by_bssid.get(bssid, {})
                    if not metadata:
                        lines.append(f"      - {json.dumps(bssid)}")
                        continue
                    lines.append(f"      - bssid: {json.dumps(bssid)}")
                    for key in ("label", "band", "channel"):
                        if key not in metadata:
                            continue
                        value = metadata[key]
                        rendered = (
                            json.dumps(value, ensure_ascii=False)
                            if isinstance(value, str) else str(value))
                        lines.append(f"        {key}: {rendered}")
            elif section == "receivers":
                for key in ("name", "type", "location"):
                    lines.append(
                        f"    {key}: {json.dumps(record[key], ensure_ascii=False)}")
                if record["type"] == "linux_wifi":
                    lines.append(
                        f"    interface: {json.dumps(record['interface'])}")
                else:
                    if record.get("expected_node_id") is not None:
                        lines.append(
                            "    expected_node_id: "
                            f"{record['expected_node_id']}")
                    elif record.get("node_id") is not None:
                        lines.append(f"    node_id: {record['node_id']}")
                    lines.append("    allowed_sources:")
                    lines.extend(
                        f"      - {json.dumps(source)}"
                        for source in record["allowed_sources"])
                    if record.get("management_address"):
                        lines.append(
                            "    management_address: "
                            f"{json.dumps(record['management_address'])}")
                    lines.append(
                        f"    bind_address: {json.dumps(record['bind_address'])}")
                    lines.append(f"    port: {record['port']}")
                    lines.append(
                        f"    calibration_seconds: {record['calibration_seconds']:g}")
                    lines.extend([
                        "    csi_algorithm: "
                        f"{json.dumps(record.get('csi_algorithm', 'ravenscope'))}",
                        f"    ruview_top_k: {record.get('ruview_top_k', 8)}",
                        "    ruview_presence_threshold: "
                        f"{record.get('ruview_presence_threshold', 0.0):g}",
                        "    ruview_max_subcarriers: "
                        f"{record.get('ruview_max_subcarriers', 128)}",
                    ])
            else:
                lines.extend([
                    f"    receiver: {json.dumps(record['receiver'])}",
                    f"    measurement: {record['measurement']}",
                    f"    enabled: {'true' if record['enabled'] else 'false'}",
                ])
    destination = os.path.realpath(os.path.expanduser(path))
    parent = os.path.dirname(destination) or "."
    mode = stat.S_IMODE(os.stat(destination).st_mode)
    fd, temporary = tempfile.mkstemp(
        prefix=".ravenscope-topology-", suffix=".tmp", dir=parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write("\n".join(lines) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        try:
            directory_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            pass
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
