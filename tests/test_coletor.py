import importlib.util
import json
import os
import tempfile
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "tools", "coletar_bateria.py")
_spec = importlib.util.spec_from_file_location("coletar_bateria", _PATH)
C = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(C)


class ColetorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, rel, text):
        p = os.path.join(self.tmp.name, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as fh:
            fh.write(text)
        return p

    def test_wpctl_volume(self):
        self.assertEqual(C.parse_wpctl_volume("Volume: 0.40\n"), (40, False))
        self.assertEqual(C.parse_wpctl_volume("Volume: 1.00 [MUTED]\n"), (100, True))
        self.assertEqual(C.parse_wpctl_volume(""), (None, None))

    def test_changes_report_new_gone_and_changed(self):
        old = {"a": 1, "b": 2, "c": None}
        new = {"a": 1, "b": 3, "d": 4, "c": None}
        self.assertEqual(C.changes(old, new), [("b", 2, 3), ("d", None, 4)])
        self.assertEqual(C.changes({"x": 5}, {}), [("x", 5, None)])

    def test_config_is_flattened_without_noisy_keys(self):
        p = self.write("config.json", json.dumps({
            "last_update_check": 123.4, "sync_seen": 9,
            "audio": {"gains": [1, 2], "preset": "Música"},
            "devices": {"G305": {"dpi": 1600}}}))
        self.assertEqual(C.read_config(p), {"ajuste/audio/gains": "[1, 2]", "ajuste/audio/preset": "Música",
                                            "ajuste/devices/G305/dpi": 1600})
        self.assertEqual(C.read_config(os.path.join(self.tmp.name, "nada.json")), {})

    def test_alsa_only_headset_cards(self):
        self.write("card2/id", "HEADSET\n")
        self.write("card2/pcm0p/sub0/status", "state: RUNNING\n")
        self.write("card2/pcm0c/sub0/status", "closed\n")
        self.write("card0/id", "PCH\n")
        self.write("card0/pcm0p/sub0/status", "state: RUNNING\n")
        self.assertEqual(C.read_alsa(self.tmp.name), {"som.HEADSET.tocando": True, "som.HEADSET.gravando": False})

    def test_kernel_only_device_batteries(self):
        self.write("hidpp_battery_2/scope", "Device\n")
        self.write("hidpp_battery_2/model_name", "G305\n")
        self.write("hidpp_battery_2/capacity_level", "Normal\n")
        self.write("BAT0/scope", "System\n")
        self.write("BAT0/capacity", "80\n")
        self.assertEqual(C.read_kernel(self.tmp.name), {"kernel.G305.capacity_level": "Normal"})

    def test_collect_writes_snapshot_then_only_changes(self):
        log_path = os.path.join(self.tmp.name, "coleta.jsonl")
        log = C.Log(log_path)
        values = iter([{"pct": 55, "vol": 40}, {"pct": 55, "vol": 40}, {"pct": 50, "vol": 40}])
        clock = iter([0.0, 60.0, 120.0])
        steps = [0]

        def stop():
            steps[0] += 1
            return steps[0] > 3
        C.collect(log, lambda now: next(values), clock=lambda: next(clock), sleep=lambda s: None, stop=stop)
        recs = [json.loads(line) for line in open(log_path)]
        self.assertEqual([r["ev"] for r in recs], ["inicio", "foto", "mudou"])
        self.assertEqual((recs[2]["k"], recs[2]["antes"], recs[2]["depois"]), ("pct", 55, 50))
        lines = []
        C.summary(log_path, out=lines.append, only="pct")
        self.assertIn("pct: 55 -> 50", lines[-1])
        self.assertIn("foto: pct=55", lines[1])

    def test_battery_fields(self):
        b = dict(percent=40, level=None, status="Ligado", voltage=3900)
        self.assertEqual(C.battery_fields("x", b), {"x.pct": 40, "x.estado": "Ligado", "x.mV": 3900})


if __name__ == "__main__":
    unittest.main()
