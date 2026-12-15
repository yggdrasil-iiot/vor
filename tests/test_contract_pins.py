"""Byte copies of contracts owned by other repositories (docs/contracts/upstream/pins.json).

Vor's quality judgement will read Muninn's explicit-missing transmission, which the Q-wire contract defines in
Muninn's repository. Vor keeps a copy; this test checks that every copy still hashes to its pin. CI also fetches
the producer's file at the pinned commit and compares it with the pin.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PINS = json.loads((ROOT / "docs/contracts/upstream/pins.json").read_text(encoding="utf-8"))


def test_pins_list_at_least_one_contract():
    assert PINS["contracts"], "pins.json lists no contract"


def test_every_copy_matches_its_pin():
    for c in PINS["contracts"]:
        copy = ROOT / c["copy"]
        assert copy.is_file(), f"missing copy {c['copy']}"
        assert re.fullmatch(r"[0-9a-f]{40}", c["commit"]), f"commit of {c['name']} is not a full SHA"
        assert hashlib.sha256(copy.read_bytes()).hexdigest() == c["sha256"], f"copy of {c['name']} differs from its pin"
