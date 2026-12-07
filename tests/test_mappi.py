"""Plain-assert tests for mappi_model.py (run: python -I tests/test_mappi.py). All data is made up."""

import copy
import importlib.util
import json
import sys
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


def test_match_and_scrub():
    uuid = "12345678-1234-1234-1234-123456789012"
    listing = json.dumps({"wifi": [{"id": uuid, "ident": {"serialNo": "000111"}},
                                   {"id": "other", "ident": {"serialNo": "999"}}], "nonWifi": []})
    assert m.match_appliances(listing, {"000111", "222"}) == {"000111": uuid}
    assert m.match_appliances("{}", {"000111"}) == {}
    result = m.scrub({"/devices/000111/state": {"fab": "000111", "id": uuid, "n": 5}}, {"000111": "<serial 1>"})
    assert result == {"/devices/<serial 1>/state": {"fab": "<serial 1>", "id": "<uuid>", "n": 5}}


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
    kept, dropped = m.sanitize([{"id": 324, "dataFormat": "STRINGUTF8"}, {"id": 900, "dataFormat": "STRINGUTF8"}])
    assert "dataFormat" in kept and "dataFormat" not in dropped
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


if __name__ == "__main__":
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for test in tests:
        test()
    print(f"{len(tests)} tests passed")
