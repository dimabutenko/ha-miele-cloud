"""Pure logic for the Miele app API ("MAPPI"): login URLs, the event stream, patches, redaction.

No Home Assistant imports, so it can be tested on its own. The API is undocumented: the shapes handled
here are the ones recorded from a washer and a tumble dryer.

Network data (SSID, IP, MAC, DNS, ...) is part of the appliance tree. It is removed before the tree is
kept: a removed list element leaves a stub with nothing but its id, so that later updates of it can be
told apart from updates that really do not fit the tree.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

CLIENT_ID = "com.miele.app.consumer"
SCOPE = "openid mcs bpdata"
REDIRECT_URI = "miele://oauth2-code/"
# Login endpoints and the REST host come from a public document of Miele; nothing is sent elsewhere.
TRUSTED_DOMAINS = ("miele.com", "miele-iot.com")

SECTIONS = ("controls", "operations", "settings", "statistics", "service")

_DROPPED = "_dropped"
# A network control of which only the user requests are kept (power on lives there).
_REQUESTS_ONLY = "_requests_only"
_NETWORK_CONTROLS = {"COM_SETTINGS", "BLUETOOTH", "WIFI"}
# IP address, security, SSID, DNS 1/2, gateway, netmask.
_NETWORK_IDS = {183, 280, 302, 521, 522, 523, 524}
# Language, time format, delayed start mode, airway indicator: lists the dryer declares as free text.
_TEXT_LISTS = {191, 324, 395, 452}
_NETWORK_TEXT = re.compile(
    r"\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}\b", re.IGNORECASE
)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)


class PatchError(Exception):
    """An update does not fit the tree: the whole tree has to be read again."""


# ------------------------------------------------------------------------ login
def _trusted(host: str | None) -> bool:
    return bool(host) and any(host == d or host.endswith("." + d) for d in TRUSTED_DOMAINS)


def parse_locale(doc: Any) -> dict[str, str] | None:
    """Login endpoints and REST host from the answer of /V3/Locales."""
    if isinstance(doc, list):
        doc = doc[0] if doc else None
    if not isinstance(doc, dict):
        return None
    urls = {
        e.get("type"): e.get("uri")
        for e in (doc.get("ciam") or {}).get("endpoints") or []
        if isinstance(e, dict)
    }
    hosts = {
        d.get("type"): d.get("host")
        for d in (doc.get("mcsConfig") or {}).get("dnsNames") or []
        if isinstance(d, dict)
    }
    result = {"authorize_url": urls.get("authorize"), "token_url": urls.get("token")}
    for url in result.values():
        parsed = urlparse(url or "")
        if parsed.scheme != "https" or not _trusted(parsed.hostname):
            return None
    if not _trusted(hosts.get("rest")):
        return None
    return {**result, "rest_host": hosts["rest"]}


def authorize_url(base: str, state: str) -> str:
    query = urlencode(
        {
            "client_id": CLIENT_ID,
            "scope": SCOPE,
            "state": state,
            "response_type": "code",
            "redirect_uri": REDIRECT_URI,
        }
    )
    return f"{base}{'&' if urlparse(base).query else '?'}{query}"


def code_from_redirect(text: str, state: str) -> str | None:
    """The code of a pasted `miele://oauth2-code/?code=...` address that belongs to this login."""
    parsed = urlparse(text.strip())
    if parsed.scheme != "miele":
        return None
    query = parse_qs(parsed.query)
    if query.get("state") != [state]:
        return None
    return (query.get("code") or [None])[0]


# ----------------------------------------------------------------- event stream
class SseParser:
    """Splits a server-sent event stream into (event, data) pairs.

    Fed with chunks, not read line by line: the first event is one line of several hundred kB.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._event = "message"

    def feed(self, chunk: bytes) -> list[tuple[str, str]]:
        self._buffer += chunk
        if b"\n" not in chunk:
            return []
        *lines, rest = self._buffer.split(b"\n")
        self._buffer = bytearray(rest)
        events = []
        for raw in lines:
            line = raw.decode("utf-8", "replace").rstrip("\r")
            if line.startswith("event:"):
                self._event = line[6:].strip()
            elif line.startswith("data:"):
                events.append((self._event, line[5:].strip()))
            elif not line:
                self._event = "message"
        return events


# -------------------------------------------------------------------- redaction
def _is_network(item: dict[str, Any]) -> bool:
    if item.get("type") in _NETWORK_CONTROLS:
        return True
    if "dataFormat" not in item:
        return False
    data_format = str(item.get("dataFormat"))
    return (
        item.get("id") in _NETWORK_IDS
        or data_format.startswith("WIFI")
        # free text: addresses and names
        or (data_format == "STRINGUTF8" and item.get("id") not in _TEXT_LISTS)
    )


def sanitize(value: Any) -> Any:
    """A copy without network data."""
    if isinstance(value, dict):
        if value.get("type") == "COM_BASE":
            return {
                "id": value.get("id"),
                "type": "COM_BASE",
                "supportedUserRequests": sanitize(value.get("supportedUserRequests") or []),
                _REQUESTS_ONLY: True,
            }
        if _is_network(value):
            return {"id": value.get("id"), _DROPPED: True}
        return {k: sanitize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize(v) for v in value]
    if isinstance(value, str) and _NETWORK_TEXT.search(value):
        return None
    return value


def sanitize_tree(tree: Any) -> dict[str, Any]:
    if not isinstance(tree, dict):
        raise PatchError("the appliance tree is not an object")
    return {k: sanitize(v) for k, v in tree.items() if k in SECTIONS}


def scrub(value: Any, serials: dict[str, str]) -> Any:
    """For diagnostics: serial numbers and UUIDs replaced, in keys as well as in values."""
    if isinstance(value, dict):
        return {scrub(k, serials): scrub(v, serials) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, serials) for v in value]
    if isinstance(value, str):
        for serial, label in serials.items():
            value = value.replace(serial, label)
        return _UUID.sub("<uuid>", value)
    return value


# ---------------------------------------------------------------------- patches
_STEP = re.compile(r"""\.([A-Za-z_]\w*)|\[\?\(@\.id==(?:(-?\d+)|'([^']*)'|"([^"]*)")\)\]|\[(-|\d+)\]""")


def _steps(path: str) -> list[tuple[str, Any]]:
    """`$.a[?(@.id==1)].b[-]` (JSONPath) or `/a/b/-` (JSON pointer) as (kind, argument) steps."""
    if path.startswith("/"):
        return [("key", p.replace("~1", "/").replace("~0", "~")) for p in path[1:].split("/")]
    if not path.startswith("$"):
        raise PatchError(f"unknown path: {path}")
    steps: list[tuple[str, Any]] = []
    position = 1
    while position < len(path):
        match = _STEP.match(path, position)
        if not match:
            raise PatchError(f"unknown path: {path}")
        key, number_, single, double, index = match.groups()
        if key is not None:
            steps.append(("key", key))
        elif index is not None:
            steps.append(("key", index))
        else:
            # numbers in a tree of an appliance, text (the appliance id) in the appliance list
            ident = next(g for g in (number_, single, double) if g is not None)
            steps.append(("id", int(ident) if ident.lstrip("-").isdigit() else ident))
        position = match.end()
    if not steps:
        raise PatchError(f"unknown path: {path}")
    return steps


def _locate(node: Any, step: tuple[str, Any], path: str) -> Any:
    """The key or index `step` points at inside `node` (which must exist)."""
    kind, arg = step
    if kind == "id" and isinstance(node, list):
        for index, item in enumerate(node):
            if isinstance(item, dict) and item.get("id") == arg:
                return index
    elif kind == "key" and isinstance(node, list) and arg.isdigit() and int(arg) < len(node):
        return int(arg)
    elif kind == "key" and isinstance(node, dict) and arg in node:
        return arg
    raise PatchError(f"nothing at {path}")


def apply_operation(tree: dict[str, Any], operation: Any, roots: tuple[str, ...] = SECTIONS) -> None:
    if not isinstance(operation, dict):
        raise PatchError("an operation is not an object")
    op = operation.get("op")
    path = str(operation.get("path"))
    if op not in ("add", "replace", "remove"):
        raise PatchError(f"unknown operation: {op}")
    if op != "remove" and "value" not in operation:
        raise PatchError(f"no value for {path}")
    steps = _steps(path)
    if steps[0][1] not in roots:
        return  # a part of the tree that is not kept
    node: Any = tree
    for position, step in enumerate(steps):
        if isinstance(node, dict) and node.get(_REQUESTS_ONLY) and step != ("key", "supportedUserRequests"):
            return  # network data
        if position == len(steps) - 1:
            break
        key = _locate(node, step, path)
        child = node[key]
        if child is None and steps[position + 1] == ("key", "-") and op == "add":
            child = node[key] = []
        node = child
        if isinstance(node, dict) and node.get(_DROPPED):
            return  # network data
    kind, arg = steps[-1]
    if op == "add":
        value = sanitize(operation["value"])
        if isinstance(node, list) and arg == "-":
            node.append(value)
        elif isinstance(node, dict) and kind == "key":
            node[arg] = value
        else:
            raise PatchError(f"cannot add at {path}")
        return
    if op == "replace" and kind == "key" and isinstance(node, dict):
        node[arg] = sanitize(operation["value"])  # a field that was left out so far is fine
        return
    key = _locate(node, steps[-1], path)
    if op == "remove":
        del node[key]
    elif not (isinstance(node[key], dict) and node[key].get(_DROPPED)):
        node[key] = sanitize(operation["value"])


class ApplianceTree:
    """The tree of one appliance, kept up to date from its event stream."""

    def __init__(self) -> None:
        self.data: dict[str, Any] | None = None

    def handle(self, event: str, data: str) -> bool:
        """Apply one event. True when the tree changed."""
        if event == "EMPTY":  # heartbeat
            return False
        if event not in ("FULL", "UPDATE"):
            return False
        try:
            payload = json.loads(data)
        except ValueError as err:
            raise PatchError(f"{event} is not JSON") from err
        if event == "FULL":
            self.data = sanitize_tree(payload)
            return True
        if self.data is None or not isinstance(payload, list):
            raise PatchError("UPDATE without a tree")
        for operation in payload:
            apply_operation(self.data, operation)
        return True


# ----------------------------------------------------------------------- values
@dataclass
class Value:
    """One setting, program parameter, detail or counter."""

    id: int
    data_format: str | None
    name: str | None
    value: Any
    label: str | None = None  # the appliance's own wording of a value from a list
    adjustable: bool = False  # the server accepts a write right now
    visible: bool = False  # the appliance shows it in its own menus
    choices: list[tuple[Any, str | None]] = field(default_factory=list)
    minimum: float | None = None
    maximum: float | None = None
    step: float | None = None


@dataclass
class Program:
    id: int | None = None
    name: str | None = None
    phase: str | None = None
    progress: float | None = None
    status_id: int | None = None
    phase_id: int | None = None
    parameters: dict[int, Value] = field(default_factory=dict)
    details: dict[int, Value] = field(default_factory=dict)
    control_id: int | None = None  # None while the appliance offers no program control (switched off)
    requests: tuple[int, ...] = ()  # the user requests the appliance takes right now


@dataclass
class Operation:
    """A program that can be selected."""

    id: int
    name: str | None
    parameters: dict[int, Value] = field(default_factory=dict)


@dataclass
class ApplianceState:
    operations: dict[int, Operation] = field(default_factory=dict)
    settings: dict[int, Value] = field(default_factory=dict)
    statistics: dict[int, Value] = field(default_factory=dict)
    program: Program = field(default_factory=Program)
    faults: list[dict[str, Any]] | None = None
    notifications: list[dict[str, Any]] = field(default_factory=list)
    door: int | None = None  # attribute 107 of the device control
    device_status: int | None = None  # status of the device control
    requests: dict[int, tuple[int, ...]] = field(default_factory=dict)  # control id -> user requests


def _values(items: Any) -> dict[int, Value]:
    result: dict[int, Value] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or item.get(_DROPPED) or not isinstance(item.get("id"), int):
            continue
        value, label, limits, choices = item.get("value"), None, {}, []
        if isinstance(value, dict):
            limits = value
            possible = value.get("possibleValues")
            value = value.get("value")
            for choice in possible if isinstance(possible, list) else []:
                if not isinstance(choice, dict):
                    continue
                if choice.get("value") == value:
                    label = choice.get("name")
                if not choice.get("isDisabled"):
                    choices.append((choice.get("value"), choice.get("name")))
        result[item["id"]] = Value(
            item["id"],
            item.get("dataFormat"),
            item.get("name"),
            value,
            label,
            adjustable=item.get("isAdjustable") is True,
            visible=item.get("isVisible") is True,
            choices=choices,
            minimum=limits.get("minValue"),
            maximum=limits.get("maxValue"),
            step=limits.get("stepSize"),
        )
    return result


def _section(tree: dict[str, Any], name: str) -> Any:
    return (tree.get(name) or {}).get("data")


def parse_appliance(tree: dict[str, Any]) -> ApplianceState:
    statistics = _section(tree, "statistics") or {}
    state = ApplianceState(
        settings=_values(_section(tree, "settings")),
        statistics={
            **_values(statistics.get("cumulatedValues")),
            **_values(statistics.get("currentValues")),
        },
        faults=_faults(_section(tree, "service")),
        notifications=_notifications(_section(tree, "controls")),
        operations=_operations(_section(tree, "operations")),
    )
    for control in _section(tree, "controls") or []:
        if not isinstance(control, dict) or not isinstance(control.get("id"), int):
            continue
        state.requests[control["id"]] = _requests(control)
        if control.get("type") == "DEVICE":
            state.device_status = (control.get("status") or {}).get("id")
            state.door = _door(control)
        # The control that runs the programs has this type on the dryer too.
        if control.get("type") != "WASHING_DRUM" or state.program.control_id is not None:
            continue
        status = control.get("status") or {}
        operation = control.get("operation") or {}
        state.program = Program(
            id=operation.get("id") or None,
            name=operation.get("name"),
            phase=(status.get("currentPhase") or {}).get("name"),
            progress=status.get("overallProgressPercent"),
            status_id=status.get("id"),
            phase_id=(status.get("currentPhase") or {}).get("id") or None,
            parameters=_values(operation.get("parameters")),
            details={**_values(status.get("details")), **_values(operation.get("details"))},
            control_id=control.get("id"),
            requests=_requests(control),
        )
    return state


def _requests(control: dict[str, Any]) -> tuple[int, ...]:
    return tuple(
        r["id"]
        for r in control.get("supportedUserRequests") or []
        if isinstance(r, dict) and isinstance(r.get("id"), int)
    )


def _door(control: dict[str, Any]) -> int | None:
    phase = (control.get("status") or {}).get("currentPhase") or {}
    for item in phase.get("attributes") or []:
        if isinstance(item, dict) and item.get("id") == 107:
            value = item.get("value")
            value = value.get("value") if isinstance(value, dict) else value
            return value if isinstance(value, int) else None
    return None


def _operations(items: Any) -> dict[int, Operation]:
    """The programs the app would offer: no hidden settings programs."""
    result: dict[int, Operation] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), int):
            continue
        if not item.get("isVisible") or not item.get("isSelectable"):
            continue
        if not {"STANDARD", "MAINTENANCE"} & set(item.get("groups") or ()):
            continue
        if (item.get("permissions") or {}).get("remote") is False:
            continue
        result[item["id"]] = Operation(item["id"], item.get("name"), _values(item.get("parameters")))
    return result


# ------------------------------------------------------------- program control
REQUEST_START, REQUEST_STOP, REQUEST_PAUSE, REQUEST_ABORT = 20, 21, 22, 23
START_MODE, START_AT, FINISH_AT = 395, 307, 136
# The values of parameter 395 offered here (the SmartStart ones are left to the app).
START_MODES = {
    "off": "NONE",
    "start_at": "STARTCONFIG_ABSOLUTE_START",
    "finish_at": "STARTCONFIG_ABSOLUTE_END",
}
PROGRAM_PATH = "/operation/id"


def parameter_path(ident: int) -> str:
    return f"$.operation.parameters[?(@.id=={ident})].value.value"


def request_path(ident: int) -> str:
    return f"$.supportedUserRequests[?(@.id=={ident})].execute"


def armed(program: Program) -> bool:
    """Remote start is armed on the appliance: without it program and option writes are refused."""
    return program.control_id is not None and REQUEST_START in program.requests


def program_options(operations: dict[int, Operation], language: str | None = None) -> dict[str, int]:
    """{text shown in the select: program id}."""
    options: dict[str, int] = {}
    for ident, operation in operations.items():
        name = (catalog_name("program", ident, language) or operation.name or str(ident)).strip()
        options[name if name not in options else f"{name} ({ident})"] = ident
    return options


def _unix(item: Value) -> bool:
    # As in the app: some appliances count Unix seconds, others seconds from local midnight.
    return (item.maximum or 0) > 1_000_000


def start_time(item: Value, zone: tzinfo) -> time | None:
    if not isinstance(item.value, int):
        return None
    if _unix(item):
        return datetime.fromtimestamp(item.value, zone).time().replace(second=0)
    return time(item.value // 3600 % 24, item.value % 3600 // 60)


def start_seconds(item: Value, chosen: time, zone: tzinfo) -> int | None:
    """What to write for the next `chosen` o'clock; None if the appliance does not allow it.

    `minimum` is the appliance's "now", `maximum` about a day later.
    """
    if item.minimum is None or item.maximum is None:
        return None
    step = int(item.step or 60)
    if _unix(item):
        now = datetime.fromtimestamp(item.minimum, zone)
        wanted = now.replace(hour=chosen.hour, minute=chosen.minute, second=0, microsecond=0)
        if wanted < now:
            wanted += timedelta(days=1)
        seconds = int(wanted.timestamp())
    else:
        seconds = chosen.hour * 3600 + chosen.minute * 60
        while seconds < item.minimum:
            seconds += 86400
    seconds = -(-seconds // step) * step
    return seconds if item.minimum <= seconds <= item.maximum else None


# The laundry blocks (115xx and 199xx) of the app's notification ids: id -> (name, English text, Russian text). Ids
# and names come from the app's own enum, the texts are ours. Seen live: 19900 (the dryer after its door was opened).
# Messages of the appliance: id -> stable key. The texts are in names/<language>.json.
NOTIFICATIONS = {
    11500: "operation_canceling",
    11501: "operation_canceling_cooling_down",
    11502: "hygiene",
    11503: "intensive_flow_filter",
    11504: "remove_cap",
    11505: "check_dosage",
    11506: "check_hot_water_intake",
    11507: "twindos_1_empty",
    11508: "twindos_2_empty",
    11509: "fill_condensate_container",
    11510: "empty_condensate_container",
    11511: "fluff_filter",
    11518: "check_door_contacts",
    11519: "rinse_hold",
    11520: "open_door_and_add_laundry",
    11521: "appliance_paused_add_laundry",
    11522: "close_door_and_continue_program",
    11523: "maintenance_filter",
    11524: "twindos_1_2_empty",
    11525: "check_water_intake",
    11526: "remaintime_ai_adapted",
    11527: "remaintime_load_adapted",
    11528: "programm_start_repeat",
    11529: "remove_load",
    11530: "open_door_and_close",
    11531: "twindos_1_2_check",
    11532: "twindos_1_check",
    11533: "twindos_2_check",
    11534: "twindos_cartridge_cannot_be_changed",
    11535: "twindos_care_recognized",
    11536: "twindos_cartridge_not_recognized",
    11537: "twindos_refill_container_setup",
    11538: "twindos_refill_container_modify",
    11539: "twindos_ultraphase_detected",
    11540: "cs_door_locked",
    11541: "twindos_refill_container_full",
    11542: "interruption_by_power_failure",
    11543: "interruption_by_switching_off",
    11544: "info_no_reprogramming_name",
    11545: "info_no_reprogramming_favorites",
    11546: "info_no_reprogramming_mobile_start",
    11547: "info_no_reprogramming_additional_programs",
    11548: "info_no_reprogramming_wash_2_dry",
    11549: "query_ultraphase_detected",
    11550: "query_refillcontainer_recognised",
    11551: "info_no_spin_cycle_performed",
    11552: "twindos_care_recognized_container_1",
    11553: "twindos_care_recognized_container_2",
    11554: "twindos_cartridge_not_recognized_container_1",
    11555: "twindos_cartridge_not_recognized_container_2",
    11556: "twindos_combination_not_possible_ultraphase_1_slot_1",
    11557: "twindos_combination_not_possible_ultraphase_1_slot_2",
    11558: "twindos_combination_not_possible_ultraphase_2_slot_1",
    11559: "twindos_combination_not_possible_ultraphase_2_slot_2",
    11560: "twindos_refill_container_full_container_1",
    11561: "twindos_refill_container_full_container_2",
    11562: "twindos_refill_container_setup_container_1",
    11563: "twindos_refill_container_setup_container_2",
    11564: "twindos_ultraphase_detected_container_1",
    11565: "twindos_ultraphase_detected_container_2",
    19900: "clean_fluff",
    19901: "exchange_filter",
    19902: "process_water_tank_full",
    19903: "fresh_water_tank_empty",
    19904: "descale",
    19905: "error_descale_required",
    19907: "remoist_water",
    19908: "remoist_water_door",
    19909: "remoist_maxcount",
    19910: "twindos_container_calibration_preparation",
    19911: "twindos_container_calibration_success",
    19912: "twindos_container_calibration_failure",
    19913: "reselection_not_possible",
    19914: "twindos_1_almost_empty",
    19915: "twindos_2_almost_empty",
    19916: "twindos_almost_empty",
    19917: "twindos_1_2_almost_empty",
    19918: "cartridge_detected",
    19947: "delayed_start_cancelled",
    19948: "hygiene_info",
    19949: "empty_detection_defect",
    19950: "low_spin_speed",
    19951: "dry_the_drum",
    19952: "refill_container_1_recognised",
    19953: "refill_container_2_recognised",
    19954: "ultraphase_1_detected",
    19955: "door_not_locked",
    19956: "initial_setup_aborted",
    19957: "reselection_not_possible_remote_start",
    19958: "twindos_check_compartment",
}

# The catalogue of names the integration brings itself: section -> code or id -> text.
CATALOG = {
    language: json.loads((Path(__file__).parent / "names" / f"{language}.json").read_text(encoding="utf-8"))
    for language in ("en", "ru")
}


def catalog_name(section: str, key: Any, language: str | None) -> str | None:
    """The name of a code in `language`; None if there is no catalogue for it or the code is new."""
    return CATALOG.get(language or "", {}).get(section, {}).get(str(key))


def message_text(notification: dict[str, Any], language: str) -> str:
    """What to tell a person: our text for a known id, else what Miele calls it."""
    ident = notification["id"]
    if ident in NOTIFICATIONS:
        return catalog_name("notification", ident, "ru" if language.startswith("ru") else "en")
    return notification.get("description") or notification.get("name") or f"#{ident}"


def _notifications(controls: Any) -> list[dict[str, Any]]:
    """What the appliance asks for or tells right now, from every control."""
    result: dict[int, dict[str, Any]] = {}
    for control in controls if isinstance(controls, list) else []:
        items = control.get("notifications") if isinstance(control, dict) else None
        for item in items if isinstance(items, list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), int):
                result[item["id"]] = {
                    "id": item["id"],
                    "key": NOTIFICATIONS.get(item["id"]),
                    "name": item.get("name"),
                    "description": item.get("description"),
                    "type": item.get("type"),
                }
    return list(result.values())


def _faults(service: Any) -> list[dict[str, Any]] | None:
    items = ((service or {}).get("errors") or {}).get("items")
    if not isinstance(items, list):
        return None
    return [i for i in items if isinstance(i, dict)]


# Program options that are simply on or off (parameter id -> stable key).
EXTRAS = {
    143: "quick", 146: "eco", 147: "extra_quiet", 152: "pre_wash", 153: "rinse_hold",
    154: "rinsing_plus", 155: "single_wash", 156: "soak", 362: "dry_care_40", 364: "gentle_plus",
    365: "hygiene_plus", 496: "pre_iron", 497: "single_dry", 499: "stains",
}


# Settings that may be written, by the kind of entity. An allow list: the server also marks service and
# factory values as adjustable (mains voltage, damper type, buzzer test), and switching remote control off
# from here could not be undone from here. Names of the ids: `ParameterId` of the app.
SWITCH_SETTINGS = (187, 315, 316, 447, 520, 548, 550, 564, 566, 618, 682, 698, 730, 731, 1050)
NUMBER_SETTINGS = (99, 188, 289, 350, 454, 456, 458, 461, 480, 481, 544, 545, 546, 619)
SELECT_SETTINGS = (16, 191, 324, 446, 452, 460, 466, 622, 674, 708)


def writable(item: Value | None) -> bool:
    return item is not None and item.adjustable and item.visible


def setting_options(item: Value, language: str | None = None) -> dict[str, Any]:
    """{text shown in a select: value to write}."""
    options: dict[str, Any] = {}
    for value, name in item.choices:
        name = catalog_name("value", value, language) or name
        if name is None:
            if item.data_format == "MINUTES_AS_HH_MM":
                name = f"{value} {catalog_name('unit', 'min', language) or 'min'}"
            elif item.data_format == "MILLIWATT_AS_WATT":
                name = f"{value // 1000} {catalog_name('unit', 'W', language) or 'W'}"
            elif item.data_format == "RPM":
                unit = catalog_name("unit", "rpm", language) or "rpm"
                name = f"{value} {unit}" if value else catalog_name("unit", "no_spin", language) or "0"
            elif item.data_format == "CELSIUS_AS_CELSIUS":
                name = f"{value} \u00b0C" if value else catalog_name("unit", "cold", language) or "0"
            else:
                name = str(value)
        name = name.strip()
        options[name if name not in options else f"{name} ({value})"] = value
    return options


def number(values: dict[int, Value], ident: int, divisor: int = 1) -> float | None:
    item = values.get(ident)
    if item is None or isinstance(item.value, bool) or not isinstance(item.value, (int, float)):
        return None
    return item.value / divisor if divisor != 1 else item.value


def running_consumption(state: ApplianceState) -> dict[str, float | None]:
    """What the running program has used so far (details 126 in Wh and 127 in ml)."""
    return {
        "energy_kwh": number(state.program.details, 126, 1000),
        "water_l": number(state.program.details, 127, 1000),
    }


def cycle_statistics(state: ApplianceState) -> dict[str, list[float]]:
    """{metric: [lifetime total, last cycle]} from statistics 1/3 (energy) and 2/4 (water)."""
    result = {}
    for metric, total, last in (("energy_kwh", 1, 3), ("water_l", 2, 4)):
        pair = [number(state.statistics, total, 1000), number(state.statistics, last, 1000)]
        if None not in pair:
            result[metric] = pair
    return result


def consumption_total(doc: Any, ident: int) -> float | None:
    """The sum over all years of one figure of ConsumptionStatistics."""
    years = doc.get("years") if isinstance(doc, dict) else None
    found = [
        entry["value"]
        for year in (years if isinstance(years, list) else [])
        if isinstance(year, dict)
        for entry in (year.get("overall") or {}).get("consumption") or []
        if isinstance(entry, dict) and entry.get("id") == ident
        and isinstance(entry.get("value"), (int, float))
    ]
    return sum(found) if found else None


# ------------------------------------------------------------- appliance list
# `ident.applianceType` -> the type codes of Miele's 3rd party API, which the integration keeps using.
APPLIANCE_TYPES = {
    "WASHING_MACHINE": 1,
    "TUMBLE_DRYER": 2,
    "WASHING_MACHINE_SEMI_PROFESSIONAL": 3,
    "TUMBLE_DRYER_SEMI_PROFESSIONAL": 4,
    "DISHWASHER": 7,
    "DISHWASHER_SEMI_PROFESSIONAL": 8,
    "WASHER_DRYER": 24,
}
# Of an entry of the list only these are kept: the rest repeats the appliance stream.
_LIST_KEYS = ("id", "ident", "state")


@dataclass
class Listed:
    """One appliance as the appliance list describes it."""

    appliance_id: str
    serial: str
    type_raw: int | None = None
    type_name: str | None = None
    name: str | None = None
    tech_type: str | None = None
    material: str | None = None
    overall: str | None = None  # OFF, ON, FAILURE, NOT_CONNECTED, ...
    remote_control: bool | None = None


def _listed(item: Any) -> Listed | None:
    if not isinstance(item, dict) or not item.get("id"):
        return None
    ident = item.get("ident") or {}
    if not ident.get("serialNo"):
        return None
    state = item.get("state") or {}
    remote = (state.get("remoteOperationStatus") or {}).get("isRemoteControlActivated")
    return Listed(
        appliance_id=str(item["id"]),
        serial=ident["serialNo"],
        type_raw=APPLIANCE_TYPES.get(ident.get("applianceType")),
        type_name=ident.get("localizedType"),
        name=ident.get("applianceName") or None,
        tech_type=ident.get("techType"),
        material=ident.get("materialNo"),
        overall=state.get("overall"),
        remote_control=remote if isinstance(remote, bool) else None,
    )


class ApplianceList:
    """The appliance list, kept up to date from its event stream (updates not seen on real data)."""

    def __init__(self) -> None:
        self.data: dict[str, Any] | None = None

    def _keep(self, items: Any) -> None:
        self.data = {
            "wifi": [
                {k: v for k, v in item.items() if k in _LIST_KEYS}
                for item in items
                if isinstance(item, dict)
            ]
        }

    def handle(self, event: str, data: str) -> bool:
        """Apply one event. True when the list may have changed."""
        if event not in ("FULL", "UPDATE"):
            return False
        try:
            payload = json.loads(data)
        except ValueError as err:
            raise PatchError(f"{event} is not JSON") from err
        if event == "FULL":
            items = payload.get("wifi") if isinstance(payload, dict) else None
            if not isinstance(items, list):
                raise PatchError("no appliances in the list")
            self._keep(sanitize(items))
            return True
        if self.data is None or not isinstance(payload, list):
            raise PatchError("UPDATE without a list")
        changed = False
        for operation in payload:
            steps = _steps(str(operation.get("path")) if isinstance(operation, dict) else "")
            if len(steps) > 2 and steps[2][1] not in _LIST_KEYS:
                continue
            apply_operation(self.data, operation, ("wifi",))
            changed = True
        if changed:
            self._keep(self.data["wifi"])
        return changed

    def appliances(self) -> dict[str, Listed]:
        """By serial number."""
        found = (_listed(item) for item in (self.data or {}).get("wifi", []))
        return {item.serial: item for item in found if item}


# ------------------------------------------------ state in the codes of the 3rd party API
# Status of the program control -> status code. 1004 ("completed") depends on the phase, see below.
_PROGRAM_STATUS = {1001: 4, 1002: 5, 1003: 6, 1006: 9}
STATUS_PREPARATION, STATUS_COMPLETED = 1000, 1004
COOLING_PHASES = frozenset({11008, 11027, 11038, 11046, 11055})
ANTI_CREASE_PHASES = frozenset({11011, 11029})
_DOOR_OPEN = 136314881
_DOOR_SHUT = frozenset({136314882, 136314883, 136314884, 136314885})  # closed, (un)locking, locked
_DEVICE_ERROR = 8

# `program_key` / `phase_key` as the 3rd party API's English names made them; dashboards and cards use
# them. Only the ids whose key differs from the app's English name (`names/en.json`) are listed.
PROGRAM_KEYS = {
    10031: "quickpowerwash",
    10032: "quickpowerdry",
    10038: "shirts",
    10047: "bed_linens",
    10048: "darks_denim",
    10050: "downs_duvets",
    10059: "pre_ironing",
}
PHASE_KEYS = {
    11005: "rinse",
    11012: "finish",
    11029: "finish_anti_crease",
    11047: "flexload_active",
    11055: "comfort_cooling_finish",
}


def _key(table: dict[int, str], section: str, ident: int | None, name: str | None) -> str | None:
    if ident in table:
        return table[ident]
    text = catalog_name(section, ident, "en") or name or ""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or None


def _status(state: ApplianceState, overall: str | None) -> int | None:
    if overall in ("NOT_CONNECTED", "DISCONNECTED"):
        return 255
    if overall == "FAILURE" or state.device_status == _DEVICE_ERROR:
        return 8
    program = state.program
    if program.control_id is None:
        # Without a program control only the list tells "off" from "on".
        return 1 if overall in (None, "OFF") else 2
    if program.status_id == STATUS_COMPLETED:
        # The dryer says "completed" from the start of cooling, while the program is still in use.
        return 5 if program.phase_id in COOLING_PHASES | ANTI_CREASE_PHASES else 7
    if program.status_id == STATUS_PREPARATION:
        return 3 if program.id else 2
    return _PROGRAM_STATUS.get(program.status_id)


def _start_in(state: ApplianceState, now: datetime) -> int | None:
    """Minutes until the delayed start."""
    item = state.program.parameters.get(START_AT)
    if item is None or not isinstance(item.value, int):
        return None
    if _unix(item):
        seconds = item.value - now.timestamp()
    else:
        seconds = item.value - (now.hour * 3600 + now.minute * 60 + now.second)
        if seconds < 0:
            seconds += 86400
    return max(int(-(-seconds // 60)), 0) or None


def public_state(
    state: ApplianceState, listed: Listed | None, language: str | None, now: datetime
) -> dict[str, Any]:
    """The fields of `model.DeviceState`. `language` is that of the own names, `now` local time."""
    program = state.program
    status = _status(state, listed.overall if listed else None)
    program_id, phase_id = program.id, program.phase_id
    name = program.name.strip() if program.name else None
    phase = program.phase.strip() if program.phase else None
    remaining = number(program.details, 339)
    remaining = None if remaining is None else int(-(-remaining // 60))
    if program.status_id == STATUS_COMPLETED:
        remaining = 0
    temperature = number(program.parameters, 323)
    drying = program.parameters.get(118)
    energy, water = number(program.details, 128), number(program.details, 129)
    remote = listed.remote_control if listed else None
    if remote is None and 267 in state.settings:
        value = state.settings[267].value
        remote = value if isinstance(value, bool) else None
    return {
        "status_raw": status,
        "program_id": program_id,
        "program": (catalog_name("program", program_id, language) or name or f"Program {program_id}")
        if program_id else None,
        "program_key": _key(PROGRAM_KEYS, "program", program_id, name) if program_id else None,
        "phase_raw": phase_id,
        "phase": (catalog_name("phase", phase_id, language) or phase) if phase_id else None,
        "phase_key": _key(PHASE_KEYS, "phase", phase_id, phase) if phase_id else None,
        "remaining_min": remaining,
        "start_in_min": _start_in(state, now) if status == 4 else None,
        "door_open": True if state.door == _DOOR_OPEN else False if state.door in _DOOR_SHUT else None,
        "failure": status == 8,
        "info": bool(state.notifications),
        "full_remote_control": remote,
        "mobile_start": armed(program),
        "spin_speed": number(program.parameters, 294),
        "drying_step": (catalog_name("value", drying.value, language) or drying.label
                        or catalog_name("value", drying.value, "en"))
        if drying and isinstance(drying.value, str) else None,
        "target_temp": temperature or None,  # 0 is "cold"
        "energy_forecast": energy,
        "water_forecast": water,
    }
