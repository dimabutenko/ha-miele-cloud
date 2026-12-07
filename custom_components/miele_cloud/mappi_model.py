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
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

CLIENT_ID = "com.miele.app.consumer"
SCOPE = "openid mcs bpdata"
REDIRECT_URI = "miele://oauth2-code/"
# Login endpoints and the REST host come from a public document of Miele; nothing is sent elsewhere.
TRUSTED_DOMAINS = ("miele.com", "miele-iot.com")

SECTIONS = ("controls", "operations", "settings", "statistics", "service")

_DROPPED = "_dropped"
_NETWORK_CONTROLS = {"COM_BASE", "COM_SETTINGS", "BLUETOOTH", "WIFI"}
# IP address, security, SSID, DNS 1/2, gateway, netmask.
_NETWORK_IDS = {183, 280, 302, 521, 522, 523, 524}
# Language, time format, airway indicator: lists the dryer declares as free text.
_TEXT_LISTS = {191, 324, 452}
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
_STEP = re.compile(r"\.([A-Za-z_]\w*)|\[\?\(@\.id==['\"]?(-?\d+)['\"]?\)\]|\[(-|\d+)\]")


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
        key, ident, index = match.groups()
        if key is not None:
            steps.append(("key", key))
        elif ident is not None:
            steps.append(("id", int(ident)))
        else:
            steps.append(("key", index))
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


def apply_operation(tree: dict[str, Any], operation: Any) -> None:
    if not isinstance(operation, dict):
        raise PatchError("an operation is not an object")
    op = operation.get("op")
    path = str(operation.get("path"))
    if op not in ("add", "replace", "remove"):
        raise PatchError(f"unknown operation: {op}")
    if op != "remove" and "value" not in operation:
        raise PatchError(f"no value for {path}")
    steps = _steps(path)
    if steps[0][1] not in SECTIONS:
        return  # a part of the tree that is not kept
    node: Any = tree
    for position, step in enumerate(steps[:-1]):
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
    parameters: dict[int, Value] = field(default_factory=dict)
    details: dict[int, Value] = field(default_factory=dict)


@dataclass
class ApplianceState:
    settings: dict[int, Value] = field(default_factory=dict)
    statistics: dict[int, Value] = field(default_factory=dict)
    program: Program = field(default_factory=Program)
    faults: list[dict[str, Any]] | None = None
    notifications: list[dict[str, Any]] = field(default_factory=list)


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
    )
    for control in _section(tree, "controls") or []:
        # The control that runs the programs has this type on the dryer too.
        if not isinstance(control, dict) or control.get("type") != "WASHING_DRUM":
            continue
        status = control.get("status") or {}
        operation = control.get("operation") or {}
        state.program = Program(
            id=operation.get("id") or None,
            name=operation.get("name"),
            phase=(status.get("currentPhase") or {}).get("name"),
            progress=status.get("overallProgressPercent"),
            parameters=_values(operation.get("parameters")),
            details={**_values(status.get("details")), **_values(operation.get("details"))},
        )
        break
    return state


# The laundry blocks (115xx and 199xx) of the app's notification ids: id -> (name, English text, Russian text). Ids
# and names come from the app's own enum, the texts are ours. Seen live: 19900 (the dryer after its door was opened).
NOTIFICATIONS = {
    11500: ("operation_canceling", "The program is being cancelled",
            "Программа отменяется"),
    11501: ("operation_canceling_cooling_down", "Cancelling: cooling down",
            "Отмена программы: идёт охлаждение"),
    11502: ("hygiene", "Run the hygiene or cleaning program",
            "Запустите гигиеническую (очистительную) программу"),
    11503: ("intensive_flow_filter", "Clean the IntensiveFlow filter",
            "Очистите фильтр IntensiveFlow"),
    11504: ("remove_cap", "Remove the empty cap",
            "Выньте пустую капсулу"),
    11505: ("check_dosage", "Check the dosing",
            "Проверьте дозировку"),
    11506: ("check_hot_water_intake", "Check the hot water supply",
            "Проверьте подачу горячей воды"),
    11507: ("twindos_1_empty", "Refill TwinDos 1",
            "Долейте средство в TwinDos 1"),
    11508: ("twindos_2_empty", "Refill TwinDos 2",
            "Долейте средство в TwinDos 2"),
    11509: ("fill_condensate_container", "Fill the condensate container",
            "Наполните контейнер для конденсата"),
    11510: ("empty_condensate_container", "Empty the condensate container",
            "Вылейте конденсат из контейнера"),
    11511: ("fluff_filter", "Clean the fluff filter and the plinth filter",
            "Очистите фильтр от ворса и цокольный фильтр"),
    11518: ("check_door_contacts", "Check the door contacts",
            "Проверьте контакты двери"),
    11519: ("rinse_hold", "Rinse hold: the laundry stays in water",
            "Стоп с водой: бельё осталось в воде"),
    11520: ("open_door_and_add_laundry", "Open the door and add laundry",
            "Откройте дверь и доложите бельё"),
    11521: ("appliance_paused_add_laundry", "Paused to add laundry",
            "Пауза: можно доложить бельё"),
    11522: ("close_door_and_continue_program", "Close the door and continue the program",
            "Закройте дверь и продолжите программу"),
    11523: ("maintenance_filter", "Maintain the filter",
            "Обслужите фильтр"),
    11524: ("twindos_1_2_empty", "Refill TwinDos 1 and 2",
            "Долейте средство в TwinDos 1 и 2"),
    11525: ("check_water_intake", "Check the water supply",
            "Проверьте подачу воды"),
    11526: ("remaintime_ai_adapted", "The remaining time was adjusted",
            "Оставшееся время скорректировано"),
    11527: ("remaintime_load_adapted", "The remaining time was adjusted to the load",
            "Оставшееся время скорректировано по загрузке"),
    11528: ("programm_start_repeat", "Start the program again",
            "Запустите программу заново"),
    11529: ("remove_load", "Take the laundry out",
            "Выньте бельё"),
    11530: ("open_door_and_close", "Open and close the door",
            "Откройте и закройте дверь"),
    11531: ("twindos_1_2_check", "Check TwinDos 1 and 2: possibly empty",
            "Проверьте TwinDos 1 и 2: возможно, пусты"),
    11532: ("twindos_1_check", "Check TwinDos 1: possibly empty",
            "Проверьте TwinDos 1: возможно, пуст"),
    11533: ("twindos_2_check", "Check TwinDos 2: possibly empty",
            "Проверьте TwinDos 2: возможно, пуст"),
    11534: ("twindos_cartridge_cannot_be_changed", "The TwinDos cartridge cannot be changed now",
            "Сейчас нельзя заменить картридж TwinDos"),
    11535: ("twindos_care_recognized", "TwinDos care cartridge detected",
            "Обнаружен чистящий картридж TwinDos"),
    11536: ("twindos_cartridge_not_recognized", "The TwinDos cartridge is not recognised",
            "Картридж TwinDos не распознан"),
    11537: ("twindos_refill_container_setup", "Set up the TwinDos refill container",
            "Настройте многоразовый контейнер TwinDos"),
    11538: ("twindos_refill_container_modify", "Check the TwinDos refill container settings",
            "Проверьте настройки многоразового контейнера TwinDos"),
    11539: ("twindos_ultraphase_detected", "UltraPhase detergent detected",
            "Обнаружено средство UltraPhase"),
    11540: ("cs_door_locked", "The door is locked",
            "Дверь заблокирована"),
    11541: ("twindos_refill_container_full", "The TwinDos refill container was filled",
            "Многоразовый контейнер TwinDos заполнен"),
    11542: ("interruption_by_power_failure", "The program was interrupted by a power failure",
            "Программа прервана из-за отключения питания"),
    11543: ("interruption_by_switching_off", "The program was interrupted by switching off",
            "Программа прервана выключением прибора"),
    11544: ("info_no_reprogramming_name", "The program can no longer be changed",
            "Программу уже нельзя изменить"),
    11545: ("info_no_reprogramming_favorites", "A favourite cannot be changed now",
            "Избранную программу сейчас нельзя изменить"),
    11546: ("info_no_reprogramming_mobile_start", "Remote start: the program cannot be changed",
            "Удалённый запуск: программу нельзя изменить"),
    11547: ("info_no_reprogramming_additional_programs", "An additional program cannot be changed now",
            "Дополнительную программу сейчас нельзя изменить"),
    11548: ("info_no_reprogramming_wash_2_dry", "Wash2Dry: the program cannot be changed",
            "Wash2Dry: программу нельзя изменить"),
    11549: ("query_ultraphase_detected", "UltraPhase detected: confirm on the appliance",
            "Обнаружено UltraPhase: подтвердите на приборе"),
    11550: ("query_refillcontainer_recognised", "Refill container detected: confirm on the appliance",
            "Обнаружен многоразовый контейнер: подтвердите на приборе"),
    11551: ("info_no_spin_cycle_performed", "No spin cycle was performed",
            "Отжим не выполнен"),
    11552: ("twindos_care_recognized_container_1", "TwinDos 1: care cartridge detected",
            "TwinDos 1: обнаружен чистящий картридж"),
    11553: ("twindos_care_recognized_container_2", "TwinDos 2: care cartridge detected",
            "TwinDos 2: обнаружен чистящий картридж"),
    11554: ("twindos_cartridge_not_recognized_container_1", "TwinDos 1: cartridge not recognised",
            "TwinDos 1: картридж не распознан"),
    11555: ("twindos_cartridge_not_recognized_container_2", "TwinDos 2: cartridge not recognised",
            "TwinDos 2: картридж не распознан"),
    11556: ("twindos_combination_not_possible_ultraphase_1_slot_1", "UltraPhase 1 does not fit slot 1 in this combination",
            "Недопустимое сочетание: UltraPhase 1 в отсеке 1"),
    11557: ("twindos_combination_not_possible_ultraphase_1_slot_2", "UltraPhase 1 does not fit slot 2 in this combination",
            "Недопустимое сочетание: UltraPhase 1 в отсеке 2"),
    11558: ("twindos_combination_not_possible_ultraphase_2_slot_1", "UltraPhase 2 does not fit slot 1 in this combination",
            "Недопустимое сочетание: UltraPhase 2 в отсеке 1"),
    11559: ("twindos_combination_not_possible_ultraphase_2_slot_2", "UltraPhase 2 does not fit slot 2 in this combination",
            "Недопустимое сочетание: UltraPhase 2 в отсеке 2"),
    11560: ("twindos_refill_container_full_container_1", "TwinDos 1: refill container was filled",
            "TwinDos 1: многоразовый контейнер заполнен"),
    11561: ("twindos_refill_container_full_container_2", "TwinDos 2: refill container was filled",
            "TwinDos 2: многоразовый контейнер заполнен"),
    11562: ("twindos_refill_container_setup_container_1", "TwinDos 1: set up the refill container",
            "TwinDos 1: настройте многоразовый контейнер"),
    11563: ("twindos_refill_container_setup_container_2", "TwinDos 2: set up the refill container",
            "TwinDos 2: настройте многоразовый контейнер"),
    11564: ("twindos_ultraphase_detected_container_1", "TwinDos 1: UltraPhase detected",
            "TwinDos 1: обнаружено UltraPhase"),
    11565: ("twindos_ultraphase_detected_container_2", "TwinDos 2: UltraPhase detected",
            "TwinDos 2: обнаружено UltraPhase"),
    19900: ("clean_fluff", "Clean the fluff filter and the plinth filter",
            "Очистите фильтр от ворса и цокольный фильтр"),
    19901: ("exchange_filter", "Replace the filter",
            "Замените фильтр"),
    19902: ("process_water_tank_full", "Empty the water container",
            "Опорожните контейнер для воды"),
    19903: ("fresh_water_tank_empty", "Fill the fresh water container",
            "Наполните контейнер свежей водой"),
    19904: ("descale", "Descale the appliance",
            "Удалите накипь"),
    19905: ("error_descale_required", "Descaling is required",
            "Необходимо удалить накипь"),
    19907: ("remoist_water", "Add water for remoistening",
            "Добавьте воду для увлажнения"),
    19908: ("remoist_water_door", "Add water for remoistening and close the door",
            "Добавьте воду для увлажнения и закройте дверь"),
    19909: ("remoist_maxcount", "Remoistening limit reached",
            "Достигнут предел увлажнения"),
    19910: ("twindos_container_calibration_preparation", "TwinDos: prepare the container calibration",
            "TwinDos: подготовьте калибровку контейнера"),
    19911: ("twindos_container_calibration_success", "TwinDos: calibration succeeded",
            "TwinDos: калибровка выполнена"),
    19912: ("twindos_container_calibration_failure", "TwinDos: calibration failed",
            "TwinDos: калибровка не удалась"),
    19913: ("reselection_not_possible", "The selection can no longer be changed",
            "Выбор уже нельзя изменить"),
    19914: ("twindos_1_almost_empty", "TwinDos 1 is almost empty",
            "В TwinDos 1 заканчивается средство"),
    19915: ("twindos_2_almost_empty", "TwinDos 2 is almost empty",
            "В TwinDos 2 заканчивается средство"),
    19916: ("twindos_almost_empty", "TwinDos is almost empty",
            "В TwinDos заканчивается средство"),
    19917: ("twindos_1_2_almost_empty", "TwinDos 1 and 2 are almost empty",
            "В TwinDos 1 и 2 заканчивается средство"),
    19918: ("cartridge_detected", "A cartridge was detected",
            "Обнаружен картридж"),
    19947: ("delayed_start_cancelled", "The delayed start was cancelled",
            "Отложенный запуск отменён"),
    19948: ("hygiene_info", "Run the hygiene or cleaning program",
            "Запустите гигиеническую (очистительную) программу"),
    19949: ("empty_detection_defect", "The empty detection is faulty",
            "Неисправен датчик опустошения"),
    19950: ("low_spin_speed", "The spin speed was reduced",
            "Скорость отжима была снижена"),
    19951: ("dry_the_drum", "Dry the drum",
            "Просушите барабан"),
    19952: ("refill_container_1_recognised", "TwinDos 1: confirm the refill container",
            "TwinDos 1: подтвердите многоразовый контейнер"),
    19953: ("refill_container_2_recognised", "TwinDos 2: confirm the refill container",
            "TwinDos 2: подтвердите многоразовый контейнер"),
    19954: ("ultraphase_1_detected", "TwinDos 1: confirm UltraPhase",
            "TwinDos 1: подтвердите UltraPhase"),
    19955: ("door_not_locked", "The door is not locked",
            "Дверь не заблокирована"),
    19956: ("initial_setup_aborted", "The initial setup was cancelled",
            "Первичная настройка прервана"),
    19957: ("reselection_not_possible_remote_start", "Remote start: the selection cannot be changed",
            "Удалённый запуск: выбор нельзя изменить"),
    19958: ("twindos_check_compartment", "Check the TwinDos compartment",
            "Проверьте отсек TwinDos"),
}


def message_text(notification: dict[str, Any], language: str) -> str:
    """What to tell a person: our text for a known id, else what Miele calls it."""
    ident = notification["id"]
    if ident in NOTIFICATIONS:
        return NOTIFICATIONS[ident][2 if language.startswith("ru") else 1]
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
                    "key": NOTIFICATIONS.get(item["id"], (None,))[0],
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


def setting_options(item: Value) -> dict[str, Any]:
    """{text shown in a select: value to write}."""
    options: dict[str, Any] = {}
    for value, name in item.choices:
        if name is None:
            if item.data_format == "MINUTES_AS_HH_MM":
                name = f"{value} min"
            elif item.data_format == "MILLIWATT_AS_WATT":
                name = f"{value // 1000} W"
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


def match_appliances(listing: str, serials: set[str]) -> dict[str, str]:
    """{serial: appliance id} from the FULL event of /Appliances, for the appliances we know."""
    try:
        payload = json.loads(listing)
        items = payload["wifi"]
    except (ValueError, KeyError, TypeError):
        return {}
    result = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        serial = (item.get("ident") or {}).get("serialNo")
        if serial in serials and item.get("id"):
            result[serial] = str(item["id"])
    return result
