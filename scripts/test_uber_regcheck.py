import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import uber_feed as feed


class RegCheckTest(unittest.TestCase):
    @patch("uber_feed.urllib.request.urlopen")
    def test_budget_and_fallback(self, request):
        def number(n):
            return io.BytesIO(str(n).encode())

        def result(model):
            return io.BytesIO(('<x xmlns="urn:example"><vehicleJson>{"CarMake":{"CurrentTextValue":"TVS"},'
                               '"CarModel":{"CurrentTextValue":"' + model + '"}}</vehicleJson></x>').encode())

        request.side_effect = [number(0), number(3), result("King"), number(2), TimeoutError(),
                               number(1), result("")]
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "regcheck.json").write_text('{"username":"test"}')

            def ride(mid, country="india", text="License Plate:\nMH00AB1234"):
                row = {"country": country, "vehicle": "auto"}
                feed.label_new_uber(row, mid, text, home)
                return row.get("make_model") or row["vehicle"]

            self.assertEqual(ride(None), "auto")
            self.assertEqual(ride("foreign", "canada"), "auto")
            self.assertEqual(ride("invalid", text="License Plate: MH00"), "auto")
            request.assert_not_called()
            self.assertEqual(ride("empty balance"), "auto")
            self.assertEqual(ride("first"), "tvs king")
            self.assertEqual(ride("first"), "tvs king")
            self.assertEqual(ride("timeout"), "auto")
            self.assertEqual(ride("timeout"), "auto")
            self.assertEqual(ride("missing model"), "auto")
            self.assertEqual(ride("fourth"), "auto")
            self.assertEqual(request.call_count, 7)


if __name__ == "__main__":
    unittest.main()
