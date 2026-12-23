"""Hermetic tests for hostbroker.plugins.bluetooth: a fake busctl stands in for BlueZ."""

from __future__ import annotations

import json
import os
import sys
from unittest import mock

from test_hostbroker import Base, call  # noqa: F401 (puts the repo on sys.path)

from hostbroker.loader import build  # noqa: E402
from hostbroker.plugins import bluetooth  # noqa: E402

FAKE = '''#!{python}
import json, sys
state = json.load(open({state!r}))
args = sys.argv[1:]
open({log!r}, "a").write(" ".join(args[args.index("org.bluez") + 1:]) + "\\n")
SINK, SOURCE = "0000110b-0000-1000-8000-00805f9b34fb", "0000110a-0000-1000-8000-00805f9b34fb"
if args[-1] == "GetManagedObjects":
    out = {{}}
    for d in state["devices"]:
        if d.get("back") and not d["connected"]:
            d["back"] -= 1
            d["connected"] = d["back"] == 0
        path = "/org/bluez/" + d.get("hci", "hci0") + "/dev_" + d["address"].replace(":", "_")
        out[path] = {{"org.bluez.Device1": {{
            "Address": {{"data": d["address"]}}, "Alias": {{"data": d["name"]}}, "Paired": {{"data": d.get("paired", True)}},
            "Connected": {{"data": d["connected"]}}, "Icon": {{"data": d.get("icon", "audio-headset")}},
            "UUIDs": {{"data": [SOURCE if d.get("phone") else SINK]}}}}}}
        if d["connected"]:
            out[path + "/fd0"] = {{"org.bluez.MediaTransport1": {{"State": {{"data": d.get("state", "idle")}}}}}}
    print(json.dumps({{"type": "a{{oa{{sa{{sv}}}}}}", "data": [out]}}))
else:
    d = next(d for d in state["devices"] if args[-3].endswith(d.get("hci", "hci0") + "/dev_" + d["address"].replace(":", "_")))
    if d.get("off"):
        sys.exit("Call failed: br-connection-page-timeout")
    if not d.get("stuck"):
        d["connected"] = args[-1] == "Connect"
json.dump(state, open({state!r}, "w"))
'''


class BluetoothTests(Base):
    def setUp(self):
        super().setUp()
        self.state, self.log = self.tmp / "bt.json", self.tmp / "bt.log"
        tool = self.tmp / "bin" / "busctl"
        tool.parent.mkdir(exist_ok=True)
        tool.write_text(FAKE.format(python=sys.executable, state=str(self.state), log=str(self.log)))
        tool.chmod(0o700)
        for patch in (mock.patch.dict(os.environ, {"PATH": f"{tool.parent}:{os.environ['PATH']}"}),
                      mock.patch.multiple(bluetooth, WATCH_S=0.4, POLL_S=0.01)):
            patch.start()
            self.addCleanup(patch.stop)

    def bt(self, action: str, device: str = "", *, speaker: dict | None = None, extra: list | None = None,
           config: str = "") -> str:
        self.state.write_text(json.dumps({"devices": [
            {"name": "Speaker", "address": "00:00:00:00:00:01", "connected": True, **(speaker or {})},
            {"name": "Buds", "address": "00:00:00:00:00:02", "connected": False},
            {"name": "Buds", "address": "00:00:00:00:00:03", "connected": False},
            {"name": "My phone", "address": "00:00:00:00:00:04", "connected": True, "phone": True},
            {"name": "Seen once", "address": "00:00:00:00:00:05", "connected": False, "paired": False}, *(extra or [])]}))
        self.log.write_text("")
        return call(build(self.config(f"[plugins.bluetooth]\n{config}", plugins=("bluetooth",))),
                    "bluetooth_audio", action=action, device=device)

    def asked(self) -> list[str]:
        return [line for line in self.log.read_text().splitlines() if "GetManagedObjects" not in line]

    def test_list_is_live_and_only_audio(self):
        self.assertEqual(self.bt("list", speaker={"state": "active"}).splitlines(),
                         ["- Speaker: connected, playing", "- Buds (00:02): not connected", "- Buds (00:03): not connected"])
        self.assertNotIn("Speaker", self.bt("list", config='exclude = ["speaker"]'))
        self.assertEqual(self.asked(), [])

    def test_disconnect(self):
        for device in ("speaker", "Speak"):
            self.assertIn("Speaker is disconnected", self.bt("disconnect", device))
            self.assertEqual(self.asked(), ["/org/bluez/hci0/dev_00_00_00_00_00_01 org.bluez.Device1 Disconnect"])
        self.assertIn("own speakers", self.bt("disconnect", "speaker", speaker={"state": "active"}))

    def test_disconnect_says_what_happened(self):
        self.assertIn("came back", self.bt("disconnect", "speaker", speaker={"back": 3}))
        self.assertIn("still looks connected", self.bt("disconnect", "speaker", speaker={"stuck": True}))
        self.assertIn("nothing to disconnect", self.bt("disconnect", "speaker", speaker={"connected": False}))

    def test_never_guesses(self):
        # a laptop or a phone may accept sound too: it is still not a speaker
        laptop = [{"name": "Laptop", "address": "00:00:00:00:00:06", "connected": True, "icon": "computer"}]
        for args, answer in ((("disconnect", "buds"), "matches several"), (("disconnect", "my phone"), "no paired audio"),
                             (("connect", ""), "say which device"), (("disconnect", ""), "say which device"), (("pair", "buds"), "action must be one of")):
            self.assertIn(answer, self.bt(*args))
            self.assertEqual(self.asked(), [])
        self.assertIn("no paired audio", self.bt("disconnect", "laptop", extra=laptop))
        self.assertEqual(self.asked(), [])

    def test_paired_on_two_adapters(self):
        twin = [{"name": "Speaker", "address": "00:00:00:00:00:01", "connected": True, "hci": "hci1"}]
        self.assertIn("Speaker is disconnected", self.bt("disconnect", "speaker", speaker={"connected": False}, extra=twin))
        self.assertEqual(self.asked(), ["/org/bluez/hci1/dev_00_00_00_00_00_01 org.bluez.Device1 Disconnect"])

    def test_connect(self):
        self.assertIn("Buds (00:03) is connected", self.bt("connect", "buds (00:03)"))
        self.assertIn("already connected", self.bt("connect", "speaker"))
        self.assertIn("off, out of reach, or used", self.bt("connect", "speaker", speaker={"connected": False, "off": True}))


if __name__ == "__main__":
    import unittest
    unittest.main()
