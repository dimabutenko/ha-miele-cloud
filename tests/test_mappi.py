"""Plain-assert tests for mappi_model.py (run: python -I tests/test_mappi.py). All data is made up."""

import copy
import importlib.util
import json
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

path = Path(__file__).resolve().parents[1] / "custom_components" / "miele_cloud" / "mappi_model.py"
spec = importlib.util.spec_from_file_location("miele_mappi_model", path)
m = importlib.util.module_from_spec(spec)
sys.modules["miele_mappi_model"] = m  # dataclasses needs the module registered
spec.loader.exec_module(m)

IP, SSID, MAC = "192.0.2.17", "made-up-network", "02:00:00:aa:bb:cc"


def item(ident, data_format, value, name=None):
    return {"id": ident, "dataFormat": data_format, "name": name, "value": value}


TREE = {
    "controls": {"data": [
        {"id": 95, "type": "WIFI", "status": {"currentPhase": {"attributes": [item(640, "STRINGUTF8", MAC)]}}},
        {"id": 98, "type": "WASHING_DRUM",
         "status": {"currentPhase": {"id": 1, "name": "Washing"}, "overallProgressPercent": 10.0,
                    "details": [item(339, "SECONDS_AS_HH_MM", 600)]},
         "operation": {"id": 7, "name": "Cottons", "details": [item(126, "WATTHOURS_AS_KILOWATTHOURS_1", 5)],
                       "parameters": [item(292, "SOILINGDEGREE", {"value": "NORMAL"})]},
         "supportedUserRequests": []},
    ]},
    "settings": {"data": [
        item(302, "STRINGUTF8", {"value": SSID}),
        item(183, "STRINGUTF8", {"value": IP}),
        item(280, "WIFISECURITY", {"value": "WPA2"}),
        item(480, "PERCENT", {"value": 80}, "Level"),
    ]},
    "statistics": {"data": {"cumulatedValues": [item(19, "NUMERICAL", 12)], "currentValues": [item(1, "X", 3)]}},
    "userProfiles": {"path": "somewhere"},
}


def full():
    tree = m.ApplianceTree()
    assert tree.handle("FULL", json.dumps(TREE))
    return tree


def update(tree, *operations):
    return tree.handle("UPDATE", json.dumps(list(operations)))


def replace(path, value):
    return {"op": "replace", "path": path, "value": value}


def no_network(data):
    text = json.dumps(data)
    assert not any(secret in text for secret in (IP, SSID, MAC, "WPA2")), text


def fails(call):
    try:
        call()
    except m.PatchError:
        return True
    return False


def test_sse():
    parser = m.SseParser()
    assert parser.feed(b"event:FU") == []
    assert parser.feed(b"LL\r\ndata:{\"a\"") == []
    assert parser.feed(b":1}\r\n\r\nevent:EMPTY\ndata:{}\n\n") == [("FULL", '{"a":1}'), ("EMPTY", "{}")]
    big = b"x" * 300_000
    assert parser.feed(b"data:" + big) == []
    assert parser.feed(b"\n") == [("message", big.decode())]


def test_full_drops_network_data():
    tree = full()
    no_network(tree.data)
    assert "userProfiles" not in tree.data
    state = m.parse_appliance(tree.data)
    assert list(state.settings) == [480] and state.settings[480].value == 80
    assert state.statistics[19].value == 12 and state.statistics[1].value == 3
    assert state.program.name == "Cottons" and state.program.phase == "Washing"
    assert state.program.parameters[292].value == "NORMAL"
    assert state.program.details[339].value == 600 and state.program.details[126].value == 5


def test_updates():
    tree = full()
    drum = "$.controls.data[?(@.id==98)]"
    assert update(
        tree,
        replace(drum + ".status.overallProgressPercent", 55.0),
        replace(drum + ".operation.parameters[?(@.id==292)].value.value", "HEAVY"),
        {"op": "add", "path": drum + ".operation.parameters[-]", "value": item(147, "BOOLONOFF", {"value": True})},
        {"op": "add", "path": drum + ".supportedUserRequests[-]", "value": {"id": 23}},
        {"op": "add", "path": "/controls/data/-", "value": {"id": 2, "type": "SETTINGS"}},
        replace("$.statistics.data.cumulatedValues[?(@.id==19)].value", 13),
    )
    state = m.parse_appliance(tree.data)
    assert state.program.progress == 55.0 and state.statistics[19].value == 13
    assert state.program.parameters[292].value == "HEAVY" and state.program.parameters[147].value is True
    assert update(tree, {"op": "remove", "path": "$.controls.data[?(@.id==2)]"},
                  {"op": "remove", "path": drum + ".supportedUserRequests[?(@.id==23)]"})
    assert [c["id"] for c in tree.data["controls"]["data"]] == [95, 98]
    assert not tree.handle("EMPTY", "{}")


def test_updates_of_network_data_are_ignored():
    tree = full()
    before = copy.deepcopy(tree.data)
    update(
        tree,
        replace("$.controls.data[?(@.id==95)].status.currentPhase.attributes[?(@.id==640)].value", MAC),
        replace("$.settings.data[?(@.id==302)].value.value", SSID),
        replace("$.settings.data[?(@.id==183)]", item(183, "STRINGUTF8", {"value": IP})),
        replace("$.userProfiles.etag", "x"),
    )
    assert tree.data == before
    update(tree, {"op": "add", "path": "/controls/data/-", "value": {"id": 9, "type": "BLUETOOTH", "mac": MAC}},
           replace("$.controls.data[?(@.id==98)].status.note", f"connected to {IP}"))
    no_network(tree.data)


def test_updates_that_do_not_fit():
    assert fails(lambda: update(m.ApplianceTree(), replace("$.settings.data", [])))
    for path in ("$.controls.data[?(@.id==404)].status.id", "$.settings.nothing.here", "$..x", "x"):
        assert fails(lambda: update(full(), replace(path, 1))), path
    assert fails(lambda: update(full(), {"op": "move", "path": "$.settings.data"}))
    assert fails(lambda: full().handle("UPDATE", "{"))


def test_login():
    doc = [{
        "ciam": {"endpoints": [
            {"type": "authorize", "uri": "https://api.miele.com/x/authorize"},
            {"type": "token", "uri": "https://api.miele.com/x/token"},
        ]},
        "mcsConfig": {"dnsNames": [{"type": "rest", "host": "rest-eu.domestic.miele-iot.com"}]},
    }]
    locale = m.parse_locale(doc)
    assert locale["rest_host"] == "rest-eu.domestic.miele-iot.com"
    for bad in ("https://miele.com.example.org/token", "http://api.miele.com/token", "https://notmiele.com/t", None):
        other = copy.deepcopy(doc)
        other[0]["ciam"]["endpoints"][1]["uri"] = bad
        assert m.parse_locale(other) is None, bad
    assert m.parse_locale([]) is None
    url = m.authorize_url(locale["authorize_url"], "abc")
    assert url.startswith("https://api.miele.com/x/authorize?client_id=com.miele.app.consumer&")
    assert "state=abc" in url and "scope=openid+mcs+bpdata" in url
    assert m.code_from_redirect(" miele://oauth2-code/?code=c1&state=abc ", "abc") == "c1"
    assert m.code_from_redirect("miele://oauth2-code/?code=c1&state=other", "abc") is None
    assert m.code_from_redirect("https://example.org/?code=c1&state=abc", "abc") is None


UUID = "12345678-1234-1234-1234-123456789012"


def listing(overall="ON", remote=True):
    return {"nonWifi": [], "wifi": [{
        "id": UUID,
        "ident": {"serialNo": "000111", "applianceType": "TUMBLE_DRYER", "techType": "T1", "applianceName": "",
                  "localizedType": "Dryer", "materialNo": "m"},
        "state": {"overall": overall, "remoteOperationStatus": {"isRemoteControlActivated": remote}},
        "controls": [{"id": 95, "secret": MAC}],
    }]}


def test_appliance_list():
    tree = m.ApplianceList()
    assert tree.handle("FULL", json.dumps(listing()))
    no_network(tree.data)
    found = tree.appliances()["000111"]
    assert (found.appliance_id, found.type_raw, found.name, found.overall) == (UUID, 2, None, "ON")
    assert found.remote_control is True
    own = f"$.wifi[?(@.id=='{UUID}')]"
    assert update(tree, replace(own + ".state.overall", "OFF"))
    assert tree.appliances()["000111"].overall == "OFF"
    assert not update(tree, replace(own + ".controls[?(@.id==95)].secret", IP))
    assert update(tree, {"op": "add", "path": "/wifi/-",
                         "value": {"id": "b", "ident": {"serialNo": "2"}, "controls": [MAC]}})
    assert set(tree.appliances()) == {"000111", "2"}
    no_network(tree.data)
    assert fails(lambda: update(tree, replace("$.wifi[?(@.id=='nobody')].state.overall", "ON")))
    assert not tree.handle("EMPTY", "{}")


def test_scrub():
    result = m.scrub({"/devices/000111/state": {"fab": "000111", "id": UUID, "n": 5}}, {"000111": "<serial 1>"})
    assert result == {"/devices/<serial 1>/state": {"fab": "<serial 1>", "id": "<uuid>", "n": 5}}


def test_network_control_keeps_only_the_requests():
    tree = copy.deepcopy(TREE)
    tree["controls"]["data"].append({"id": 5, "type": "COM_BASE", "status": {"ip": IP},
                                     "supportedUserRequests": [{"id": 1}]})
    appliance = m.ApplianceTree()
    appliance.handle("FULL", json.dumps(tree))
    own = "$.controls.data[?(@.id==5)]"
    update(appliance, replace(own + ".status", {"ip": IP}), replace(own + ".status.ip", IP),
           {"op": "add", "path": own + ".supportedUserRequests[-]", "value": {"id": 53}})
    no_network(appliance.data)
    assert m.parse_appliance(appliance.data).requests[5] == (1, 53)


NOW = datetime(2030, 1, 1, 13, 0, tzinfo=timezone.utc)


def program_state(status, phase=0, program=10047, remaining=600, control=True, overall="ON", door=136314882):
    controls = [{"id": 1, "type": "DEVICE", "status": {"id": 1, "currentPhase": {"id": 0, "attributes": [
        {"id": 107, "value": {"type": "PARAMETER_VALUE", "value": door}}]}}}]
    if control:
        controls.append({
            "id": 98, "type": "WASHING_DRUM", "status": {"id": status, "currentPhase": {"id": phase, "name": " "}},
            "operation": {"id": program, "name": "Own name", "details": [item(339, "S", remaining)],
                          "parameters": [item(323, "C", {"value": 40}), item(294, "RPM", {"value": 1200}),
                                         item(118, "L", {"value": "DRYINGLEVEL_NORMAL"})]},
        })
    found = m.Listed("a", "s", overall=overall, remote_control=False)
    return m.public_state(m.parse_appliance({"controls": {"data": controls}}), found, "en", NOW)


def test_status_in_public_codes():
    codes = {1001: 4, 1002: 5, 1003: 6, 1006: 9}
    assert {k: program_state(k)["status_raw"] for k in codes} == codes
    assert program_state(1000)["status_raw"] == 3 and program_state(1000, program=0)["status_raw"] == 2
    assert program_state(4242)["status_raw"] is None
    # The dryer says "completed" while it still cools: that is not "end of programme".
    cooling = program_state(1004, 11055, remaining=300)
    assert cooling["status_raw"] == 5 and cooling["remaining_min"] == 0
    assert cooling["phase_key"] == "comfort_cooling_finish"
    assert program_state(1004, 11029)["status_raw"] == 5 and program_state(1004, 11012)["status_raw"] == 7
    assert program_state(1004)["status_raw"] == 7
    assert program_state(0, control=False)["status_raw"] == 2
    assert program_state(0, control=False, overall="OFF")["status_raw"] == 1
    assert program_state(1002, overall="OFF")["status_raw"] == 5  # the program control wins over the list
    assert program_state(1002, overall="NOT_CONNECTED")["status_raw"] == 255
    failed = program_state(1002, overall="FAILURE")
    assert failed["status_raw"] == 8 and failed["failure"] is True


def test_state_values():
    s = program_state(1002, 11018, remaining=978)
    assert (s["program"], s["program_key"], s["program_id"]) == ("Bed linen", "bed_linens", 10047)
    assert (s["phase"], s["phase_key"], s["phase_raw"]) == ("Drying", "drying", 11018)
    assert s["remaining_min"] == 17 and s["target_temp"] == 40 and s["spin_speed"] == 1200
    assert s["drying_step"] == "Cupboard Dry" and s["door_open"] is False and s["full_remote_control"] is False
    assert program_state(1000, door=136314881)["door_open"] is True
    new = program_state(1002, program=99999)
    assert new["program"] == "Own name" and new["program_key"] == "own_name" and new["phase"] is None


def test_delayed_start_state():
    parameters = {307: m.Value(307, None, None, 15 * 3600, minimum=0, maximum=130000)}
    state = m.ApplianceState(program=m.Program(status_id=1001, control_id=98, parameters=parameters))
    assert m.public_state(state, None, "en", NOW)["start_in_min"] == 120


def test_values_for_entities():
    choices = [{"value": "SOILINGDEGREE_NORMAL", "name": "Normal"}]
    tree = copy.deepcopy(TREE)
    drum = tree["controls"]["data"][1]
    drum["operation"]["parameters"] = [item(292, "SOILINGDEGREE", {"value": "SOILINGDEGREE_NORMAL", "possibleValues": choices})]
    drum["operation"]["details"] = [item(126, "WH", 463), item(127, "ML", 38317)]
    tree["statistics"]["data"] = {"currentValues": [item(1, "WH", 4512), item(3, "WH", 384), item(2, "ML", 464265)]}
    tree["service"] = {"data": {"errors": {"items": [{"code": 1, "numberOfOccurences": 0}]}}}
    state = m.parse_appliance(tree)
    assert state.program.parameters[292].label == "Normal"
    assert m.running_consumption(state) == {"energy_kwh": 0.463, "water_l": 38.317}
    assert m.cycle_statistics(state) == {"energy_kwh": [4.512, 0.384]}  # water: no last-cycle figure
    assert state.faults == [{"code": 1, "numberOfOccurences": 0}]
    doc = {"years": [{"overall": {"consumption": [{"id": 19905, "value": 46}]}},
                     {"overall": {"consumption": [{"id": 19905, "value": 4}]}}]}
    assert m.consumption_total(doc, 19905) == 50
    assert m.consumption_total(doc, 19906) is None and m.consumption_total({}, 19905) is None


def test_notifications():
    tree = full()
    assert m.parse_appliance(tree.data).notifications == []
    path = "$.controls.data[?(@.id==98)].notifications"
    update(tree, {"op": "add", "path": "$.controls.data[?(@.id==98)].notifications", "value": None})
    update(tree, {"op": "add", "path": path + "[-]", "value": {"id": 11511, "name": "Filter", "type": "INFO"}})
    update(tree, {"op": "add", "path": path + "[-]", "value": {"id": 999}})
    found = m.parse_appliance(tree.data).notifications
    assert [(n["id"], n["key"]) for n in found] == [(11511, "fluff_filter"), (999, None)]
    assert m.message_text(found[0], "ru") != m.message_text(found[0], "en") != "Filter"
    assert m.message_text(found[1], "ru") == "#999"
    assert m.message_text({"id": 19900}, "ru").startswith("Очистите фильтр")
    update(tree, {"op": "remove", "path": path + "[?(@.id==11511)]"})
    assert [n["id"] for n in m.parse_appliance(tree.data).notifications] == [999]


def test_writable_settings():
    values = m._values(
        [
            {"id": 187, "isAdjustable": True, "isVisible": True, "value": {"value": True}},
            {"id": 288, "isAdjustable": False, "isVisible": True, "value": {"value": True}},
            {"id": 99, "isAdjustable": True, "isVisible": True, "value": {"value": 5, "minValue": 1, "maxValue": 10, "stepSize": 1}},
            {
                "id": 446,
                "dataFormat": "MINUTES_AS_HH_MM",
                "isAdjustable": True,
                "isVisible": True,
                "value": {"value": 60, "possibleValues": [{"value": 30}, {"value": 60}, {"value": 90, "isDisabled": True}]},
            },
        ]
    )
    assert m.writable(values[187]) and not m.writable(values[288]) and not m.writable(None)
    assert (values[99].minimum, values[99].maximum, values[99].step) == (1, 10, 1)
    assert m.setting_options(values[446]) == {"30 min": 30, "60 min": 60}
    kept, mode, dropped = m.sanitize([{"id": i, "dataFormat": "STRINGUTF8"} for i in (324, 395, 900)])
    assert "dataFormat" in kept and "dataFormat" in mode and "dataFormat" not in dropped
    # service and factory values stay out, whatever the server says about them
    allowed = {*m.SWITCH_SETTINGS, *m.NUMBER_SETTINGS, *m.SELECT_SETTINGS}
    assert not allowed & {216, 217, 267, 268, 275, 489, 626, 627, 639, 699, 710, 786}


def test_catalog():
    en, ru = m.CATALOG["en"], m.CATALOG["ru"]
    assert {s: set(v) for s, v in en.items()} == {s: set(v) for s, v in ru.items()}
    assert all(text.strip() for names in (en, ru) for section in names.values() for text in section.values())
    assert {str(i) for i in m.NOTIFICATIONS} == set(en["notification"])
    assert {str(i) for i in m.EXTRAS} == set(en["extra"])
    assert m.catalog_name("program", 10047, "en") == "Bed linen"
    assert m.catalog_name("program", 10047, "pl") is None and m.catalog_name("program", None, "ru") is None


def test_program_control():
    tree = copy.deepcopy(TREE)
    drum = tree["controls"]["data"][1]
    drum["supportedUserRequests"] = [{"id": 220}, {"id": 20}]

    def program(ident, groups, visible=True):
        return {"id": ident, "name": f"P{ident}", "groups": groups, "isVisible": visible, "isSelectable": True,
                "parameters": [item(323, "CELSIUS_AS_CELSIUS", {"value": 40})]}

    tree["operations"] = {"data": [
        program(10047, ["STANDARD"]), program(10061, ["MAINTENANCE"]),
        program(203, ["SETTINGS"], False), program(1000, ["SETTINGS"]),
    ]}
    state = m.parse_appliance(tree)
    assert state.program.control_id == 98 and state.program.requests == (220, 20) and m.armed(state.program)
    assert list(state.operations) == [10047, 10061] and 323 in state.operations[10047].parameters
    assert m.program_options(state.operations, "en")["Bed linen"] == 10047
    drum["supportedUserRequests"] = [{"id": 220}]
    assert not m.armed(m.parse_appliance(tree).program)
    assert m.parameter_path(118) == "$.operation.parameters[?(@.id==118)].value.value"
    assert m.request_path(20) == "$.supportedUserRequests[?(@.id==20)].execute"

    spin = m.Value(294, "RPM", None, 0, choices=[(0, None), (1600, None)])
    assert m.setting_options(spin, "en") == {"No spin": 0, "1600 rpm": 1600}
    heat = m.Value(323, "CELSIUS_AS_CELSIUS", None, 40, choices=[(0, None), (40, None)])
    assert list(m.setting_options(heat, "ru")) == ["Холодная", "40 °C"]


def test_delayed_start():
    zone = timezone(timedelta(hours=1))
    now = int(datetime(2030, 1, 1, 13, 0, tzinfo=zone).timestamp())

    def unix(ident=307, value=now):
        return m.Value(ident, None, None, value, minimum=value, maximum=now + 86400, step=60)

    assert m.start_seconds(unix(), time(18, 30), zone) == now + 19800
    assert m.start_seconds(unix(), time(13, 0), zone) == now
    assert m.start_seconds(unix(), time(12, 59), zone) == now + 86340  # tomorrow
    assert m.start_time(unix(value=now + 19800), zone) == time(18, 30)
    assert m.start_seconds(unix(136, now + 7200), time(14, 0), zone) is None  # finishes too early, so tomorrow: too late

    # seconds from local midnight, five minute steps
    day = m.Value(307, None, None, 44400, minimum=44400, maximum=130500, step=300)
    assert m.start_seconds(day, time(18, 30), zone) == 66600
    assert m.start_seconds(day, time(18, 32), zone) == 66900
    assert m.start_seconds(day, time(8, 0), zone) == 115200  # tomorrow
    assert m.start_time(m.Value(307, None, None, 115200), zone) == time(8, 0)


def test_option_names():
    root = path.parent
    for language in ("en", "ru"):
        entity = json.loads((root / "translations" / f"{language}.json").read_text(encoding="utf-8"))["entity"]
        for ident, name in m.CATALOG[language]["extra"].items():
            assert entity["switch"][f"app_option_{ident}"]["name"] == name
        for ident, name in m.CATALOG[language]["extra_washer"].items():
            assert entity["switch"][f"app_option_{ident}_washer"]["name"] == name
        source = (root / "app_entities.py").read_text(encoding="utf-8")
        listed = source.split("SETTING_NAMES = frozenset({")[1].split("})")[0]
        named = {int(i) for i in listed.replace("\n", " ").split(",") if i.strip()}
        assert named == {int(k[12:]) for k in entity["sensor"] if k.startswith("app_setting_")}


def test_program_and_phase_ids_are_the_same_in_every_language():
    """An id is announced as unknown only when the English dictionary has no name for it."""
    for section in ("program", "phase"):
        assert set(m.CATALOG["en"][section]) == set(m.CATALOG["ru"][section])
    assert m.catalog_name("phase", 11001, "en") == "Pre-wash"
    assert m.catalog_name("phase", 1, "en") is None


if __name__ == "__main__":
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for test in tests:
        test()
    print(f"{len(tests)} tests passed")
