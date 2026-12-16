"""E06: the common quality inputs Q through the twin, Muninn, Vor and Tyr, compared by final usability and reason code.

Three steps; every case prints one ``[GATE] PASS|FAIL|BLOCKED <caseId> <label>`` line.

1. ``tests``: each product's own tests, run as black boxes in its own checkout, at the fixed UTC time T its harness
   injects. The twin's quality contract tests (Q01-Q12, T1), Muninn's Q-wire and sample-metadata tests (M1), Vor's
   refusal, Q-wire and stream tests (V1-01) and Tyr's TY-01 script. A product's Q01 must pass before its later
   cases count.
2. ``fixed-t``: the same Q inputs through Vor's own reader (``SampleCache`` and ``Vor.read``) at T, encoded as the
   Sparkplug B metrics Muninn sends (Q-wire v1 for missing readings), over Vor's committed Bifrost-published registry.
   The Q table is Tyr's ``fixtures/ty01/q-cases.json`` (read as data). For each input the gate checks Vor's actual
   reason against plan V1-01, and checks that Vor, Tyr (its fixture, which its own test holds it to) and the twin (the
   plan's state, which its own test holds it to) agree on usability.
3. ``live``: HiveMQ CE, Muninn ``feed --session`` (device mode, plus a node-mode Muninn for M1-03), Vor over MCP
   stdio, and the twin application (GET /api/drift), all reading one OPC UA source. Phase A uses the Bifrost OPC UA sim
   (scan period one hour, so a source timestamp changes only when the gate writes): Q01, Q03, Q04, Q05, the three
   non-finite values and a stale sample. The sim cannot serve a value-less reading (Milo refuses a null write), so
   phase B uses a gate-owned OPC UA server with the same instance layout for the explicit missing readings (M1-02) and
   the Bad + missing overlap. Wall clock time, not T: Vor's server and the twin have no clock override.

    python scripts/e06_quality_gate.py --bifrost ../bifrost --muninn ../muninn --twin ../resequence-twin-lab \
        --tyr ../tyr [--tyr-python PY] [--steps tests,fixed-t,live] [--negative-control NAME] [--reports reports]

Needs built jars (``<bifrost>/{gates,sim}/target``, ``<muninn>/target/muninn.jar``,
``<twin>/control/target/resequence-twin-control-*.jar``), Maven and Java 21 (twin and Muninn tests), Docker, and the
``gate`` extra. Exit 0 only when every case ran and held; 1 when a case failed; 2 when a prerequisite is missing
(BLOCKED). Each run writes ``<reports>/<run-id>/summary.json`` and ``versions.json``.

``--negative-control`` makes one case meet a defect, so the gate must fail (exit 1) at that case: ``previous-value``
has the phase B source keep serving the previous value with a fresh timestamp where it should serve a missing reading
(the defect W5 forbids), ``non-finite`` expects a usable answer for NaN, and ``overlap`` expects bad-quality for Bad
with no value.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import hashlib
import json
import math
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests"), str(ROOT / "src")]

from make_fixtures import Gates, Publisher, vor_read_source  # noqa: E402
from helpers import BINDING, TOPIC, copy_registry, metric, payload  # noqa: E402
from vor import sparkplug  # noqa: E402
from vor.server import Question, Vor  # noqa: E402
from vor.stream import SampleCache  # noqa: E402

GROUP, EDGE, NODE_EDGE = "Bifrost:Line1", "recipe-edge", "e06-node-edge"
DEVICE = "synthetic-site:line1:mixer1"
QUESTION = "mixer1-temp"
SIM_NS, SOURCE_NS = "urn:bifrost:opcua:sim", "urn:vor-e06:controllable-source"
INSTANCE, TEMP = "Line1/Mixer1", "Line1/Mixer1.Temp"
TEMP_STATUS, RECIPE_TEMP = "Sim/Line1/Mixer1.Temp.StatusCode", "Recipe/Temp"
SESSION_MS = 1000
MAX_AGE_MS = 5000
TARGET, TOLERANCE = 42.0, 0.5
BAD, UNCERTAIN = 0x80000000, 0x40000000
# T for Vor and Tyr: the instant Tyr's TY-01 table names, inside the validity of Vor's committed fixture head.
T_ISO = "2026-12-16T00:00:00+00:00"
NEGATIVE_CONTROLS = {"previous-value": "live.B.M1-02.missing", "non-finite": "live.A.Q10-NaN",
                     "overlap": "live.B.Q04-Q09.overlap"}
STEPS = ("tests", "fixed-t", "live")

# Twin state the plan gives each Q input (section 2), keyed like Tyr's case ids. IN_TOLERANCE and DRIFTED are the
# usable observations; every other state is refused.
TWIN_STATE = {
    "Q01": "IN_TOLERANCE", "Q02-upper": "IN_TOLERANCE", "Q02-lower": "IN_TOLERANCE", "Q03": "DRIFTED",
    "Q04-42.0": "INVALID_QUALITY", "Q04-42.6": "INVALID_QUALITY", "Q04-no-value": "INVALID_QUALITY",
    "Q05-42.0": "INVALID_QUALITY", "Q05-42.6": "INVALID_QUALITY", "Q06-5000": "IN_TOLERANCE", "Q06-5001": "STALE",
    "Q07": "FUTURE_TIMESTAMP", "Q08-status": "UNKNOWN", "Q08-time": "UNKNOWN", "Q09-exception": "UNREADABLE",
    "Q09-timeout": "UNREADABLE", "Q09-good-no-value": "UNREADABLE", "Q09-good-non-numeric": "UNREADABLE",
    "Q10-NaN": "INVALID_VALUE", "Q10-+Infinity": "INVALID_VALUE", "Q10--Infinity": "INVALID_VALUE",
}
TWIN_USABLE = {"IN_TOLERANCE", "DRIFTED"}
# Vor's reason for each Q input as the Muninn wire carries it (plan V1-01; Q-wire v1 for readings without a value).
VOR_REASON = {
    "Q01": None, "Q02-upper": None, "Q02-lower": None, "Q03": None, "Q06-5000": None,
    "Q04-42.0": "bad-quality", "Q04-42.6": "bad-quality", "Q04-no-value": "sample-unknown",
    "Q05-42.0": "uncertain-rejected", "Q05-42.6": "uncertain-rejected", "Q06-5001": "stale", "Q07": "future-sample",
    "Q08-status": "sample-unknown", "Q08-time": "sample-unknown", "Q09-exception": "sample-unknown",
    "Q09-timeout": "sample-unknown", "Q09-good-no-value": "sample-unknown", "Q09-good-non-numeric": "sample-unknown",
    "Q10-NaN": "invalid-value", "Q10-+Infinity": "invalid-value", "Q10--Infinity": "invalid-value",
}
# The twin's quality contract tests, by name prefix, and the plan case each one covers.
TWIN_TESTS = {f"Q{n:02d}": [f"Q{n:02d} "] for n in range(1, 13)}
TWIN_TESTS["Q11"].append("Q11b ")
TWIN_CLASSES = ("SetpointQualityContractTest", "MiloRecipeSetpointReaderTest", "SetpointDriftDetectorTest",
                "DriftMonitorTest", "DriftControllerTest")
MUNINN_CLASSES = ("QWireContractTest", "BrowserReasonTest", "SampleMetadataTest", "NdataValueLineTest",
                  "SparkplugCodecTest", "EdgeSessionTest")
VOR_TESTS = ("tests/test_refusal_table.py", "tests/test_q_wire.py", "tests/test_stream.py")
VOR_REQUIRED = ("test_invalid_value[nan-NaN]", "test_invalid_value[inf-+Infinity]",
                "test_invalid_value[-inf--Infinity]", "test_every_reason_has_a_case",
                "test_bad_and_missing_together_is_sample_unknown_not_bad_quality",
                "test_normal_then_missing_then_normal_for_one_key",
                "test_data_that_omits_the_key_keeps_its_timestamp_and_turns_stale_after_the_maximum_age")
TYR_REQUIRED = ("Preview.test_cases", "Conversion.test_non_finite_values_refused_at_conversion_with_reason",
                "Preview.test_t_is_the_evaluation_clock", "Preview.test_trigger_sequence_must_be_explicit",
                "Policy.test_unsupported_policy_zero_saves", "Policy.test_unsupported_policy_zero_submissions")


class Blocked(Exception):
    """A prerequisite is missing."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha(path: Path) -> str | None:
    return sha(path.read_bytes()) if path.is_file() else None


def canonical(doc) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str).encode()


def strict_loads(text: str):
    """json.loads that refuses NaN and Infinity tokens, which standard JSON does not have."""
    def refuse(token):
        raise ValueError(f"non-standard JSON number {token}")
    return json.loads(text, parse_constant=refuse)


def numbers(doc) -> list:
    if isinstance(doc, bool):
        return []
    if isinstance(doc, (int, float)):
        return [doc]
    if isinstance(doc, dict):
        return [n for v in doc.values() for n in numbers(v)]
    if isinstance(doc, list):
        return [n for v in doc for n in numbers(v)]
    return []


def same(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    return a == b


def port_open(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def run(*cmd, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, encoding="utf-8",
                          errors="replace", **kw)


def outcome(out: dict) -> str:
    v = out["verdict"]
    return "usable" if v["usable"] else v["reason"]


def v0_quality(status: int | None) -> int | None:
    """Muninn's v0 Quality projection of a raw StatusCode: Bad or reserved 0, Uncertain_LastUsableValue 500, else
    192 (q-wire.md, "Current wire")."""
    if status is None:
        return None
    if (status >> 30) & 3 >= 2:
        return 0
    return 500 if (status & 0xFFFF0000) == 0x40900000 else 192


# --- results -------------------------------------------------------------------------------------------------------

class Gate:
    def __init__(self, negative_control: str | None):
        self.negative_control = negative_control
        self.results: list[dict] = []
        self._last = time.monotonic()

    def record(self, case: str, result: str, label: str, *, expected=None, actual=None, inputs=None,
               skip_reason: str | None = None) -> bool:
        now = time.monotonic()
        self.results.append({"caseId": case, "label": label, "result": result, "expected": expected,
                             "actual": actual, "skipReason": skip_reason,
                             "inputSha256": sha(canonical(inputs)) if inputs is not None else None,
                             "inputs": inputs, "durationMs": int((now - self._last) * 1000)})
        self._last = now
        print(f"[GATE] {result} {case} {label}" + (f" ({skip_reason})" if skip_reason else ""), flush=True)
        return result == "PASS"

    def check(self, case: str, ok: bool, label: str, **kw) -> bool:
        return self.record(case, "PASS" if ok else "FAIL", label, **kw)

    def blocked(self, case: str, why: str, label: str = "") -> None:
        self.record(case, "BLOCKED", label or "not run", skip_reason=why)

    def passed(self, case: str) -> bool:
        return any(r["caseId"] == case and r["result"] == "PASS" for r in self.results)

    def exit_code(self) -> int:
        results = {r["result"] for r in self.results}
        if not self.results:
            return 2
        if "FAIL" in results:
            return 1
        return 2 if "BLOCKED" in results else 0


# --- step 1: each product's own tests ------------------------------------------------------------------------------

def mvn() -> str:
    found = shutil.which("mvn") or shutil.which("mvn.cmd")
    if not found:
        raise Blocked("mvn not found on PATH")
    return found


def surefire(directory: Path, classes: tuple[str, ...]) -> list[dict]:
    rows = []
    for c in classes:
        for f in glob.glob(str(directory / f"TEST-*.{c}.xml")):
            for tc in ET.parse(f).getroot().iter("testcase"):
                status = "pass"
                if tc.find("failure") is not None or tc.find("error") is not None:
                    status = "fail"
                elif tc.find("skipped") is not None:
                    status = "skipped"
                rows.append({"class": c, "name": tc.get("name", ""), "status": status})
    return rows


def maven_tests(gate: Gate, case: str, module: Path, classes: tuple[str, ...]) -> list[dict] | None:
    reports = module / "target" / "surefire-reports"
    shutil.rmtree(reports, ignore_errors=True)
    r = run(mvn(), "-B", "-ntp", "-q", "test", f"-Dtest={','.join(classes)}", "-Dsurefire.failIfNoSpecifiedTests=false",
            cwd=module)
    rows = surefire(reports, classes)
    if not rows:
        gate.record(case, "BLOCKED" if r.returncode == 0 else "FAIL", "no test report was written",
                    skip_reason=None if r.returncode else "0 tests reported", actual=r.stdout[-2000:] + r.stderr[-2000:])
        return None
    missing = [c for c in classes if not any(x["class"] == c for x in rows)]
    bad = [x for x in rows if x["status"] != "pass"]
    gate.check(case, r.returncode == 0 and not missing and not bad,
               f"{len(rows)} tests in {len(classes)} classes, {len(bad)} not passed, classes without a report {missing}",
               expected={"classes": list(classes), "notPassed": 0}, actual={"tests": len(rows), "notPassed": bad,
                                                                          "missingClasses": missing})
    return rows


def step_tests(gate: Gate, a) -> None:
    print("[GATE] ===== step tests: each product's own tests at its fixed T =====", flush=True)
    # Twin T1: Q01-Q12. Its test fixes T = 1_797_336_000_000 ms and injects the clock into the detector.
    rows = maven_tests(gate, "twin.T1.suite", a.twin / "control", TWIN_CLASSES)
    if rows is None:
        for q in TWIN_TESTS:
            gate.blocked(f"twin.{q}", "the twin's tests did not report")
    else:
        contract = [x for x in rows if x["class"] == "SetpointQualityContractTest"]
        for q, prefixes in TWIN_TESTS.items():
            mine = [x for x in contract if any(x["name"].startswith(p) for p in prefixes)]
            if q != "Q01" and not gate.passed("twin.Q01"):
                gate.blocked(f"twin.{q}", "twin Q01 did not pass first")
                continue
            gate.check(f"twin.{q}", bool(mine) and all(x["status"] == "pass" for x in mine),
                       f"{len(mine)} twin test(s) {[x['name'] for x in mine]}",
                       expected="present and passed", actual=mine)

    # Muninn M1: Q-wire producer contract, status and timestamps, node and device data.
    if maven_tests(gate, "muninn.M1.tests", a.muninn, MUNINN_CLASSES) is None:
        pass

    # Vor V1-01: refusal table (test_invalid_value, test_every_reason_has_a_case), Q-wire consumer, stream.
    junit = a.work / "vor-junit.xml"
    r = run(sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={junit}", *VOR_TESTS, cwd=ROOT)
    if not junit.is_file():
        gate.record("vor.V1-01.tests", "FAIL", "pytest wrote no report", actual=r.stdout[-2000:])
    else:
        cases = [{"name": tc.get("name"), "status": "fail" if (tc.find("failure") is not None or tc.find("error") is not None)
                  else ("skipped" if tc.find("skipped") is not None else "pass")}
                 for tc in ET.parse(junit).getroot().iter("testcase")]
        names = {c["name"] for c in cases if c["status"] == "pass"}
        missing = [n for n in VOR_REQUIRED if n not in names]
        bad = [c for c in cases if c["status"] != "pass"]
        gate.check("vor.V1-01.tests", r.returncode == 0 and cases and not bad and not missing,
                   f"{len(cases)} Vor tests, {len(bad)} not passed, required tests missing {missing}",
                   expected={"required": list(VOR_REQUIRED), "notPassed": 0},
                   actual={"tests": len(cases), "notPassed": bad, "missingRequired": missing})

    # Tyr TY-01, run by Tyr's own interpreter in Tyr's checkout.
    r = run(a.tyr_python, "scripts/test_ty01_quality.py", "-v", cwd=a.tyr)
    lines = re.findall(r"^(test_\w+) \(__main__\.(\w+)\.\1\)(?:\n.*?)? \.\.\. (\w+)$", r.stderr, re.M)
    done = {f"{cls}.{name}": status for name, cls, status in lines}
    ran = re.search(r"^Ran (\d+) tests?", r.stderr, re.M)
    missing = [n for n in TYR_REQUIRED if done.get(n) != "ok"]
    gate.check("tyr.TY-01.tests", r.returncode == 0 and bool(ran) and int(ran.group(1)) == len(done) > 0
               and all(s == "ok" for s in done.values()) and not missing,
               f"Tyr ran {ran.group(1) if ran else 0} TY-01 tests, {sum(s == 'ok' for s in done.values())} ok, "
               f"required tests not ok {missing}",
               expected={"required": list(TYR_REQUIRED), "allOk": True}, actual={"tests": done, "tail": r.stderr[-600:]})


# --- step 2: Vor's reader at T over the shared Q table ---------------------------------------------------------------

def q_table(tyr: Path) -> dict:
    path = tyr / "fixtures" / "ty01" / "q-cases.json"
    if not path.is_file():
        raise Blocked(f"missing Tyr's TY-01 table {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def q_metric(q: dict, t_ms: int, origin: int) -> bytes:
    """One Q input as the Temp metric Muninn would send: Q-wire v1 for a read failure or a reading with no value."""
    at = lambda x: t_ms + (x - origin)  # noqa: E731
    if "read" in q:
        reason = "read-timeout" if q["read"] == "timeout" else "read-failed"
        return metric("Temp", None, timestamp=None, status=None, server=None, quality=None, is_null=True,
                      missing_reason=reason)
    value, status = q["value"], q["status"]
    if isinstance(value, dict):
        value = {"NaN": math.nan, "+Infinity": math.inf, "-Infinity": -math.inf}[value["nonFinite"]]
    ts = None if q["t"] is None else at(q["t"])
    if value is None:
        return metric("Temp", None, timestamp=ts, status=status, server=t_ms, quality=v0_quality(status),
                      is_null=True, missing_reason="value-absent")
    return metric("Temp", value, timestamp=ts, status=status, server=t_ms, quality=v0_quality(status),
                  datatype=12 if isinstance(value, str) else 10)


def vor_at(work: Path, t_ms: int, *payloads: bytes) -> list[dict]:
    """A fresh Vor over its committed registry, fed NBIRTH then each DDATA; one read at T after each DDATA."""
    mappings = copy_registry("active", work)
    cache = SampleCache(clock_ms=lambda: t_ms)
    vor = Vor(mappings.parent, ROOT / "tests" / "fixtures" / "trusted-keys.jsonl", work / "state",
              {QUESTION: Question(QUESTION, "line1", BINDING, "Mixer1 temperature")}, cache)
    cache.on_message(f"spBv1.0/{GROUP}/NBIRTH/{EDGE}", payload(0))
    outs = []
    for seq, body in enumerate(payloads, start=1):
        cache.on_message(TOPIC, payload(seq, body) if body else payload(seq))
        out = vor.read(QUESTION, t_ms)
        json.dumps(out, allow_nan=False)  # raises if a non-standard number reached the answer
        outs.append(out)
    return outs


def agree(gate: Gate, c: dict, out: dict) -> None:
    """TY-01 and the twin: one usability across Vor (actual, at T), Tyr (its table, which its own test holds its
    preview to), the Vor column of Tyr's table, and the twin (the plan's state, which its own test holds it to)."""
    cid, got = c["id"], outcome(out)
    vor_usable = out["verdict"]["usable"]
    tyr_usable, tyr_vor = c["tyr"]["usable"], c["vor"]
    twin_usable = TWIN_STATE[cid] in TWIN_USABLE
    row = {"vor": {"usable": vor_usable, "reason": None if vor_usable else got},
           "tyr": {"usable": tyr_usable, "codes": c["tyr"]["codes"]},
           "tyrFixtureVor": tyr_vor, "twin": {"state": TWIN_STATE[cid], "usable": twin_usable}}
    gate.check(f"xprod.{cid}", vor_usable == tyr_usable == twin_usable == tyr_vor["usable"],
               f"usable: Vor {vor_usable}, Tyr {tyr_usable}, twin {TWIN_STATE[cid]} ({twin_usable}); Tyr's copy of "
               f"Vor's reason {tyr_vor['reason']}, Vor now {None if vor_usable else got}",
               expected="one usability across products", actual=row, inputs=c["input"])


def step_fixed_t(gate: Gate, a) -> None:
    print(f"[GATE] ===== step fixed-t: the Q table through Vor's reader at T = {T_ISO} =====", flush=True)
    table = q_table(a.tyr)
    t_ms = int(datetime.fromisoformat(T_ISO).timestamp() * 1000)
    if table.get("T") != "2026-12-16T00:00:00+00:00" or table.get("coordinateOfT") != 100000:
        raise Blocked(f"Tyr's table names T {table.get('T')} at {table.get('coordinateOfT')}, not {T_ISO} at 100000")
    origin = table["coordinateOfT"]
    q01 = next(c for c in table["cases"] if c["id"] == "Q01")
    first = metric("Temp", TARGET, timestamp=t_ms - 1000, status=0, server=t_ms, quality=192)
    exceptions = 0
    for c in table["cases"]:
        cid = c["id"]
        case = f"fixed-t.{cid}"
        work = Path(tempfile.mkdtemp(prefix=f"e06-{re.sub(r'[^A-Za-z0-9]', '', cid)}-", dir=a.work))
        if cid == "Q01":
            try:
                (out,) = vor_at(work, t_ms, q_metric(q01["input"], t_ms, origin))
            except Exception as e:  # noqa: BLE001 - an exception is a result here, counted below
                exceptions += 1
                gate.check(case, False, f"Vor raised {type(e).__name__}: {e}", inputs=c["input"])
                continue
            sample = (out.get("answer") or {}).get("sample", {})
            gate.check(case, outcome(out) == "usable" and sample.get("value") == TARGET and sample.get("ageMs") == 1000,
                       f"Q01 at T: Vor {outcome(out)}, value {sample.get('value')}, age {sample.get('ageMs')} ms "
                       "(expected usable 42.0 at 1000 ms)", expected="usable", actual=out["verdict"], inputs=c["input"])
            agree(gate, c, out)
            continue
        if not gate.passed("fixed-t.Q01"):
            gate.blocked(case, "Q01 did not pass first at T")
            continue
        try:
            before, out = vor_at(work, t_ms, first, q_metric(c["input"], t_ms, origin))
        except Exception as e:  # noqa: BLE001
            exceptions += 1
            gate.check(case, False, f"Vor raised {type(e).__name__}: {e}", inputs=c["input"])
            continue
        want = VOR_REASON[cid]
        got = outcome(out)
        ok = outcome(before) == "usable" and got == (want or "usable")
        detail = ""
        evidence = out["verdict"].get("evidence", {})
        if want:
            ok &= out["answer"] is None and out["verdict"]["usable"] is False
        if cid in ("Q04-42.0", "Q04-42.6", "Q04-no-value"):
            ok &= evidence.get("ua_statuscode") == "0x80000000"
            detail = f", raw status {evidence.get('ua_statuscode')}"
        if cid == "Q04-no-value":
            ok &= evidence.get("missingReason") == "value-absent"
        if cid.startswith("Q10"):
            kind = cid[len("Q10-"):]
            ok &= evidence.get("valueKind") == kind
            detail = f", valueKind {evidence.get('valueKind')}"
        if cid == "Q06-5001":
            ok &= evidence.get("ageMs") == 5001
        if cid == "Q06-5000":
            ok &= (out.get("answer") or {}).get("sample", {}).get("ageMs") == 5000
        gate.check(case, ok, f"after Q01 usable, Vor {got} (plan V1-01 expects {want or 'usable'}{detail})",
                   expected=want or "usable", actual=out["verdict"], inputs=c["input"])
        agree(gate, c, out)
    # Q01 first through the cases of Q10 that the plan names, and explicit missing in sequence (M1-02 at T).
    work = Path(tempfile.mkdtemp(prefix="e06-m102-", dir=a.work))
    try:
        missing = metric("Temp", None, timestamp=t_ms - 900, status=0, server=t_ms, quality=192, is_null=True,
                         missing_reason="read-failed")
        again = metric("Temp", TARGET, timestamp=t_ms - 800, status=0, server=t_ms, quality=192)
        outs = vor_at(work, t_ms, first, missing, again)
        seq = [outcome(o) for o in outs]
        leaked = TARGET in numbers(outs[1])
        gate.check("fixed-t.M1-02.sequence", seq == ["usable", "sample-unknown", "usable"] and not leaked,
                   f"normal -> missing -> normal at T: {seq}; previous value in the refusal: {leaked}",
                   expected=["usable", "sample-unknown", "usable"], actual=seq)
        work = Path(tempfile.mkdtemp(prefix="e06-omit-", dir=a.work))
        omitted = vor_at(work, t_ms + 4000, first, b"")  # a DDATA without the key: Q01's sample keeps its time
        work = Path(tempfile.mkdtemp(prefix="e06-omit2-", dir=a.work))
        aged = vor_at(work, t_ms + 4001, first, b"")
        gate.check("fixed-t.M1-02.omitted-key",
                   outcome(omitted[1]) == "usable" and omitted[1]["answer"]["sample"]["ageMs"] == 5000
                   and outcome(aged[1]) == "stale" and aged[1]["verdict"]["evidence"]["ageMs"] == 5001,
                   f"an empty DDATA keeps the previous timestamp: {outcome(omitted[1])} at 5000 ms, "
                   f"{outcome(aged[1])} at 5001 ms", expected=["usable", "stale"],
                   actual=[outcome(omitted[1]), outcome(aged[1])])
    except Exception as e:  # noqa: BLE001
        exceptions += 1
        gate.check("fixed-t.M1-02.sequence", False, f"Vor raised {type(e).__name__}: {e}")
    gate.check("fixed-t.exceptions", exceptions == 0, f"{exceptions} unhandled exceptions in Vor's reader at T",
               expected=0, actual=exceptions)


# --- step 3: the live path ------------------------------------------------------------------------------------------

def log_has(path: Path, text: str) -> bool:
    return path.exists() and text in path.read_text(encoding="utf-8", errors="replace")


def wait_for(what: str, predicate, timeout: float, step: float = 0.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(step)
    raise Blocked(f"timed out after {timeout:.0f}s waiting for {what}")


class Stack:
    """The live processes and the broker container; stop() ends everything this gate started, pass or fail."""

    def __init__(self, a):
        self.a, self.work, self.procs, self.container = a, a.work, {}, None
        self.mqtt = f"tcp://localhost:{a.mqtt_port}"
        self.gates_jar = a.bifrost / "gates" / "target" / "bifrost-gates.jar"
        self.sim_jar = a.bifrost / "sim" / "target" / "bifrost-sim.jar"
        self.muninn_jar = a.muninn / "target" / "muninn.jar"
        self.recipe = a.muninn / "scripts" / "fixtures" / "Line1-Mixer-1.0.0.json"
        twins = sorted((a.twin / "control" / "target").glob("resequence-twin-control-*.jar"))
        self.twin_jar = twins[0] if twins else a.twin / "control" / "target" / "resequence-twin-control.jar"
        self.source = vor_read_source(a.bifrost)
        for f in (self.gates_jar, self.sim_jar, self.muninn_jar, self.recipe, self.twin_jar, self.source):
            if not f.exists():
                raise Blocked(f"missing {f} (build Bifrost, Muninn and the twin first)")
        for name, port in (("MQTT", a.mqtt_port), ("sim", a.sim_port), ("source", a.source_port),
                           ("twin", a.twin_port), ("node twin", a.twin_port + 1)):
            if port_open(port):
                raise Blocked(f"{name} port {port} is in use; pass another with the matching --*-port option")
        if shutil.which("docker") is None:
            raise Blocked("docker not found on PATH")

    def start(self, name: str, *cmd, env=None) -> Path:
        log = self.work / f"{name}.log"
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.procs[name] = subprocess.Popen([str(c) for c in cmd], stdout=log.open("w"), stderr=subprocess.STDOUT,
                                            cwd=self.work, env={**os.environ, **(env or {})}, **group)
        return log

    def alive(self, name: str) -> bool:
        p = self.procs.get(name)
        return p is not None and p.poll() is None

    def kill(self, name: str) -> None:
        p = self.procs.pop(name, None)
        if p is None:
            return
        if os.name == "nt":
            run("taskkill", "/F", "/T", "/PID", p.pid)
        else:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        p.wait(timeout=30)

    def broker(self) -> None:
        name = f"vor-e06-hivemq-{self.a.mqtt_port}"
        run("docker", "rm", "-f", name)  # only this gate's own container name
        r = run("docker", "run", "-d", "--rm", "--name", name, "-p", f"127.0.0.1:{self.a.mqtt_port}:1883",
                "-e", "HIVEMQ_ALLOW_ALL_CLIENTS=true", self.a.hivemq_image)
        if r.returncode != 0:
            raise Blocked(f"broker did not start: {r.stderr.strip()}")
        self.container = name

        def started() -> bool:
            r = run("docker", "logs", name)
            return "Started HiveMQ" in r.stdout + r.stderr
        wait_for("HiveMQ to start", started, 120, 1)

    def sim(self) -> None:
        log = self.start("sim", "java", f"-Dbifrost.sim.scanMs={self.a.sim_scan_ms}", "-jar", self.sim_jar,
                         env={"SIM_BIND_PORT": str(self.a.sim_port)})
        wait_for("the OPC UA sim", lambda: log_has(log, "OPC-UA sim listening"), 60)

    def recipe_registry(self) -> Path:
        """The Line1-Mixer recipe published signed (a fresh key, its trust anchor and a publish grant)."""
        src, reg = self.work / "srcrepo", self.work / "recipe-registry"
        src.mkdir()
        shutil.copyfile(self.recipe, src / self.recipe.name)
        for cmd in (["init", "-q"], ["add", "."], ["commit", "-qm", "seed"]):
            r = run("git", "-c", "user.email=gate@local", "-c", "user.name=gate", "-C", src, *cmd)
            if r.returncode != 0:
                raise Blocked(f"git {cmd[0]}: {r.stderr}")
        keys = self.work / "recipe-keys"
        r = run("java", "-jar", self.gates_jar, "identity", "keygen", "alice", "--out", keys)
        if r.returncode != 0:
            raise Blocked(f"identity keygen failed: {r.stdout}{r.stderr}")
        (reg / "identity").mkdir(parents=True)
        (reg / "identity" / "authorized-keys.jsonl").write_text(r.stdout.splitlines()[0] + "\n", newline="\n")
        grant = {"id": "publish-recipe", "principal": "alice", "action": "publish", "target": "recipe-publication",
                 "kind": "recipe-setpoints", "ref": "Line1-Mixer"}
        (reg / "identity" / "activation-policy.json").write_text(
            json.dumps({"version": "1", "default": "deny", "rules": [grant]}), newline="\n")
        r = run("java", "-jar", self.gates_jar, "provenance", "publish", reg, src, self.recipe.name, "Line1-Mixer",
                "1.0.0", "--by", "alice", "--by-key", keys / "alice.key")
        if r.returncode != 0:
            raise Blocked(f"provenance publish failed: {r.stdout}{r.stderr}")
        return reg

    def feed(self, name: str, recipes: Path, endpoint: str, ns_uri: str, edge: str, mappings: Path | None) -> Path:
        hierarchy = ("--hierarchy", mappings, "line1", "mixer1") if mappings else ()
        log = self.start(name, "java", "-jar", self.muninn_jar, "feed", recipes, "Line1-Mixer", "1.0.0", endpoint,
                         ns_uri, INSTANCE, self.mqtt, GROUP, edge, *hierarchy, "--session", SESSION_MS)
        wait_for(f"the {name} session", lambda: log_has(log, "session up"), 60)
        if not log_has(log, "Line1-Mixer@1.0.0 attested by alice"):
            raise Blocked(f"{name} did not report the signed recipe ({log})")
        return log

    def rebirth(self, edge: str) -> None:
        r = run("java", "-jar", self.muninn_jar, "host", self.mqtt, "rebirth", GROUP, edge)
        if r.returncode != 0:
            raise Blocked(f"rebirth request failed: {r.stdout}{r.stderr}")

    def twin(self, name: str, endpoint: str, port: int) -> Path:
        d = self.work / name
        d.mkdir()
        canon = d / "recipe-setpoints.yaml"
        canon.write_text(f"endpoint: {endpoint}\nsetpoints:\n  mixer1.temp:\n    nodeId: \"ns=2;s={TEMP}\"\n"
                         f"    desired: {TARGET}\n    tolerance: {TOLERANCE}\n", newline="\n")
        log = self.start(name, "java", "-Dpbs.drift.recipe.enabled=true", f"-Dpbs.drift.recipe.canonical-path={canon}",
                         "-Dpbs.drift.quality.timestamp-basis=source", f"-Dpbs.drift.quality.max-age-ms={MAX_AGE_MS}",
                         "-Dpbs.drift.quality.future-tolerance-ms=0", "-Dpbs.drift.quality.uncertain-policy=reject",
                         "-Dpbs.twin.enabled=false", f"-Dserver.port={port}", "-Dlogging.level.root=INFO",
                         "-jar", self.twin_jar)
        wait_for(f"the twin ({name})", lambda: log_has(log, "Started "), 120)
        return log

    def stop(self) -> None:
        for name in list(self.procs):
            self.kill(name)
        if self.container:
            run("docker", "stop", self.container)
            self.container = None


class Probe:
    """Subscribes to every Sparkplug topic and decodes Muninn's messages with Vor's own decoder (vor.sparkplug)."""

    def __init__(self, port: int):
        import paho.mqtt.client as mqtt
        self.port, self.lock, self.seen = port, threading.Lock(), []
        self.ready = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="vor-e06-probe", clean_session=True)
        self.client.on_connect = lambda c, *_: c.subscribe("spBv1.0/#", qos=1)
        self.client.on_subscribe = lambda *_: self.ready.set()
        self.client.on_message = self._on_message

    def _on_message(self, _c, _u, msg) -> None:
        parts = msg.topic.split("/")
        try:
            p = sparkplug.decode(msg.payload)
        except sparkplug.DecodeError:
            p = None
        with self.lock:
            self.seen.append({"at": time.monotonic(), "kind": parts[2] if len(parts) > 2 else None,
                              "edge": parts[3] if len(parts) > 3 else None,
                              "device": parts[4] if len(parts) > 4 else None, "payload": p})

    def temps(self, edge: str, since: float, kinds=("DDATA", "NDATA", "DBIRTH")) -> list:
        with self.lock:
            return [(s["at"], s["kind"], s["device"], m) for s in self.seen if s["edge"] == edge and s["at"] >= since
                    and s["kind"] in kinds and s["payload"] for m in s["payload"].metrics if m.name == "Temp"]

    def missing_counts(self) -> dict:
        counts: dict = {}
        with self.lock:
            for s in self.seen:
                for m in (s["payload"].metrics if s["payload"] else []):
                    if m.name == "Temp" and m.is_null:
                        r = m.properties.get("missing_reason")
                        counts[f"{s['edge']}:{r}"] = counts.get(f"{s['edge']}:{r}", 0) + 1
        return counts

    def __enter__(self):
        self.client.connect("localhost", self.port)
        self.client.loop_start()
        if not self.ready.wait(15):
            raise Blocked("the topic probe did not subscribe")
        return self

    def __exit__(self, *_):
        self.client.loop_stop()
        self.client.disconnect()


class ControllableSource:
    """A gate-owned OPC UA server with the sim's Mixer1 instance layout (four HasComponent variables under
    ns=2;s=Line1/Mixer1), whose Temp DataValue the gate sets whole: value, raw status and timestamps, including no
    value at all. It runs its own event loop in a thread."""

    def __init__(self, port: int):
        self.port, self.loop, self.thread, self.server, self.temp = port, None, None, None, None
        self.ready = threading.Event()

    async def _main(self):
        from asyncua import Server, ua
        self.server = Server()
        await self.server.init()
        self.server.set_endpoint(f"opc.tcp://127.0.0.1:{self.port}")
        self.server.set_security_policy([ua.SecurityPolicyType.NoSecurity])
        idx = await self.server.register_namespace(SOURCE_NS)
        mixer = await self.server.nodes.objects.add_object(ua.NodeId(INSTANCE, idx), ua.QualifiedName("Mixer1", idx))
        await mixer.add_variable(ua.NodeId(f"{INSTANCE}.Rpm", idx), ua.QualifiedName("Rpm", idx), 0.0,
                                 varianttype=ua.VariantType.Double)
        self.temp = await mixer.add_variable(ua.NodeId(TEMP, idx), ua.QualifiedName("Temp", idx), TARGET,
                                             varianttype=ua.VariantType.Double)
        await mixer.add_variable(ua.NodeId(f"{INSTANCE}.Running", idx), ua.QualifiedName("Running", idx), True,
                                 varianttype=ua.VariantType.Boolean)
        await mixer.add_variable(ua.NodeId(f"{INSTANCE}.Secret", idx), ua.QualifiedName("Secret", idx), 0.0,
                                 varianttype=ua.VariantType.Double)
        self.idx = idx
        async with self.server:
            self.ready.set()
            while True:
                await asyncio.sleep(3600)

    def start(self) -> None:
        def body():
            self.loop = asyncio.new_event_loop()
            try:
                self.loop.run_until_complete(self._main())
            except asyncio.CancelledError:
                pass
        self.thread = threading.Thread(target=body, daemon=True)
        self.thread.start()
        if not self.ready.wait(30):
            raise Blocked("the controllable OPC UA source did not start")

    def set(self, value, status: int) -> int:
        """Serve Temp as `value` (None: no value) with `status` and fresh timestamps; returns the source time in ms."""
        from asyncua import ua
        now = datetime.now(timezone.utc)
        variant = ua.Variant(None, ua.VariantType.Null) if value is None else ua.Variant(value, ua.VariantType.Double)
        dv = ua.DataValue(Value=variant, StatusCode=ua.StatusCode(status), SourceTimestamp=now, ServerTimestamp=now)

        async def put():
            # Straight into the address space: asyncua's own write path refuses a Good DataValue without a value
            # (a type mismatch) and empties a Bad one, and this source must serve exactly what the gate sets.
            attribute = self.server.iserver.aspace._nodes[self.temp.nodeid].attributes[ua.AttributeIds.Value]
            attribute.value, attribute.value_callback = dv, None
        asyncio.run_coroutine_threadsafe(put(), self.loop).result(10)
        return int(now.timestamp() * 1000)

    def stop(self) -> None:
        if self.loop:
            for task in asyncio.all_tasks(self.loop):
                self.loop.call_soon_threadsafe(task.cancel)
            self.thread.join(15)


class SimWriter:
    """An OPC UA client on the Bifrost sim: writes Recipe/Temp (copied to Mixer1.Temp) and Mixer1.Temp's status
    control, and reads Mixer1.Temp directly."""

    def __init__(self, endpoint: str):
        from asyncua import Client
        self.client = Client(endpoint)

    async def __aenter__(self):
        from asyncua import ua
        await self.client.connect()
        ns = await self.client.get_namespace_index(SIM_NS)
        self.temp = self.client.get_node(ua.NodeId(TEMP, ns))
        self.recipe = self.client.get_node(ua.NodeId(RECIPE_TEMP, ns))
        self.status = self.client.get_node(ua.NodeId(TEMP_STATUS, ns))
        return self

    async def __aexit__(self, *_):
        await self.client.disconnect()

    async def set(self, value: float, status: int) -> tuple:
        """Write the value, then the status (which re-stamps the member); return the direct read
        (value, raw status, source time in ms)."""
        from asyncua import ua
        await self.recipe.write_value(ua.DataValue(ua.Variant(value, ua.VariantType.Double)))
        await self.status.write_value(ua.DataValue(ua.Variant(status, ua.VariantType.UInt32)))
        dv = await self.temp.read_data_value(raise_on_bad_status=False)
        return dv.Value.Value, dv.StatusCode.value, int(dv.SourceTimestamp.replace(tzinfo=timezone.utc).timestamp() * 1000)


class Twin:
    def __init__(self, port: int):
        self.url = f"http://127.0.0.1:{port}/api/drift"

    def node(self) -> dict | None:
        try:
            with urllib.request.urlopen(self.url, timeout=5) as r:
                text = r.read().decode()
        except OSError:
            return None
        try:
            doc = strict_loads(text)
        except ValueError as e:
            return {"state": "non-standard-json", "detail": str(e), "complete": None}
        status = doc.get("setpointStatus") or {}
        nodes = status.get("nodes") or []
        return dict(nodes[0], complete=status.get("complete")) if nodes else None


class VorMcp:
    def __init__(self, session):
        self.session, self.calls, self.errors = session, 0, []

    async def read(self) -> tuple[dict, str]:
        self.calls += 1
        r = await self.session.call_tool("read_governed", {"question_id": QUESTION})
        text = r.content[0].text
        if r.isError:
            self.errors.append(text[:500])
        try:
            return strict_loads(text), text
        except ValueError as e:
            self.errors.append(f"non-standard JSON: {e}")
            return {"answer": None, "verdict": {"usable": None, "reason": "non-standard-json"}}, text


class Live:
    """One step of the live path: inject, then poll Vor, the twin and the probe together until each shows the
    expected result or the step's deadline (before the injected sample ages past the maximum age) passes."""

    def __init__(self, gate: Gate, vor: VorMcp, probe: Probe, a):
        self.gate, self.vor, self.probe, self.a = gate, vor, probe, a

    async def until(self, want_vor: str, want_twin: str | None, twin: Twin | None, deadline: float,
                    poll: float = 0.2, wire=None, src: int | None = None):
        """`src`: the injected source time; the twin's node must be the reading of that injection, not an earlier
        one that happens to have the same state."""
        out = text = node = None
        while time.monotonic() < deadline:
            out, text = await self.vor.read()
            node = twin.node() if twin else None
            twin_ok = want_twin is None or (node and node["state"] == want_twin
                                            and (src is None or node.get("sourceTimestamp") == src))
            if outcome(out) == want_vor and twin_ok and (wire is None or wire()):
                break
            await asyncio.sleep(poll)
        return out, text, node


async def live_phase_a(gate: Gate, live: Live, stack: Stack, a) -> None:
    print("[GATE] ===== live phase A: the Bifrost OPC UA sim =====", flush=True)
    twin = Twin(a.twin_port)
    async with SimWriter(f"opc.tcp://localhost:{a.sim_port}") as sim:
        async def step(case: str, value, status: int, want_vor: str, want_twin: str, *, label: str, extra=None,
                       negative: bool = False):
            if case != "live.A.Q01" and not gate.passed("live.A.Q01"):
                gate.blocked(case, "live Q01 did not pass first")
                return None
            injected = time.monotonic()
            v, st, src = await sim.set(value, status)
            expect_vor = "usable" if negative else want_vor
            def on_wire(edge):
                return [m for _, _, _, m in live.probe.temps(edge, injected) if m.timestamp == src]
            out, text, node = await live.until(expect_vor, want_twin, twin, injected + (MAX_AGE_MS - 700) / 1000,
                                               wire=lambda: bool(on_wire(EDGE)) and bool(on_wire(NODE_EDGE)), src=src)
            device, node_level = on_wire(EDGE), on_wire(NODE_EDGE)
            got = outcome(out)
            ok = got == expect_vor and node is not None and node["state"] == want_twin and node.get("sourceTimestamp") == src
            ok &= same(v, value) and st == status
            # M1-01, M1-03: the raw status and source time reach the Sparkplug metric unchanged, on both units.
            wire_ok = bool(device) and bool(node_level) and all(
                m.properties.get("ua_statuscode") == status and m.properties.get("Quality") == v0_quality(status)
                and same(m.value, value) and not m.is_null for m in device + node_level)
            ok &= wire_ok
            if got == "usable":
                sample = out["answer"]["sample"]
                ok &= same(sample["value"], value) and sample["sourceTimestamp"] == src and sample["ua_statuscode"] == status
            else:
                ok &= out["answer"] is None and out["verdict"]["usable"] is False
            if extra:
                ok &= extra(out, node)
            gate.check(case, ok, f"{label}: direct ({v}, 0x{st:08X}); Vor {got}; twin {node and node['state']}; "
                       f"Muninn device {len(device)} and node {len(node_level)} metric(s) with that status and source "
                       f"time (expected Vor {expect_vor}, twin {want_twin})",
                       expected={"vor": expect_vor, "twin": want_twin, "status": f"0x{status:08X}"},
                       actual={"vor": out["verdict"], "twin": node, "deviceMetrics": len(device),
                               "nodeMetrics": len(node_level), "wireOk": wire_ok, "sourceTimestamp": src},
                       inputs={"value": repr(value), "status": status})
            return out, text, node, device, node_level

        await step("live.A.Q01", TARGET, 0, "usable", "IN_TOLERANCE", label="Q01 Good 42.0",
                   extra=lambda o, n: n["complete"] is True)
        await step("live.A.Q03", 42.6, 0, "usable", "DRIFTED", label="Q03 Good 42.6")
        await step("live.A.Q04", TARGET, BAD, "bad-quality", "INVALID_QUALITY", label="Q04 Bad 42.0 (M1-01)",
                   extra=lambda o, n: o["verdict"]["evidence"]["ua_statuscode"] == "0x80000000"
                   and n["quality"] == "BAD" and n["statusCode"] == BAD and TARGET not in numbers(o))
        await step("live.A.Q05", TARGET, UNCERTAIN, "uncertain-rejected", "INVALID_QUALITY",
                   label="Q05 Uncertain 42.0 (M1-01)",
                   extra=lambda o, n: o["verdict"]["evidence"]["ua_statuscode"] == "0x40000000"
                   and n["quality"] == "UNCERTAIN")
        # M1-03: the device unit's DBIRTH names the bound device and declares Temp as Double.
        with live.probe.lock:
            births = [s for s in live.probe.seen if s["edge"] == EDGE and s["kind"] == "DBIRTH"]
            node_births = [s for s in live.probe.seen if s["edge"] == NODE_EDGE and s["kind"] in ("DBIRTH", "DDATA")]
            ndata = [s for s in live.probe.seen if s["edge"] == NODE_EDGE and s["kind"] == "NDATA"]
        temp_types = {m.datatype for s in births for m in s["payload"].metrics if m.name == "Temp"}
        gate.check("live.A.M1-03.units", bool(births) and all(s["device"] == DEVICE for s in births)
                   and temp_types == {sparkplug.DOUBLE} and bool(ndata) and not node_births,
                   f"device unit: {len(births)} DBIRTH on {sorted({s['device'] for s in births})}, Temp type "
                   f"{sorted(temp_types)}; node unit: {len(ndata)} NDATA, {len(node_births)} device messages",
                   expected={"device": DEVICE, "type": sparkplug.DOUBLE},
                   actual={"dbirth": len(births), "ndata": len(ndata), "types": sorted(temp_types)})

        for kind, value in (("NaN", math.nan), ("+Infinity", math.inf), ("-Infinity", -math.inf)):
            case = f"live.A.Q10-{kind}"
            ok_first = await step(f"{case}.Q01-first", TARGET, 0, "usable", "IN_TOLERANCE",
                                  label=f"Q01 before {kind}")
            if ok_first is None or not gate.passed(f"{case}.Q01-first"):
                gate.blocked(case, "Q01 did not pass right before")
                continue
            neg = a.negative_control == "non-finite" and kind == "NaN"

            def strict(o, n, kind=kind):
                ev = o["verdict"]["evidence"]
                return o["answer"] is None and ev.get("valueKind") == kind and n["observed"] is None
            await step(case, value, 0, "invalid-value", "INVALID_VALUE",
                       label=f"Q10 {kind} through MCP (answer null, usable false, invalid-value; strict JSON)",
                       extra=strict, negative=neg)

        # Q06 live: the sim re-stamps only on writes here, so Muninn keeps sending Q01's source time. Vor must turn
        # stale once the sample is older than 5000 ms, and the twin STALE, with no new value stamped with a new time.
        injected = time.monotonic()
        v, st, src = await sim.set(TARGET, 0)
        out, _, node = await live.until("usable", "IN_TOLERANCE", twin, injected + 4.0)
        first = outcome(out)
        out, _, node = await live.until("stale", "STALE", twin, injected + 12.0)
        device = [m for _, _, _, m in live.probe.temps(EDGE, injected)]
        ev = out["verdict"].get("evidence", {})
        gate.check("live.A.Q06.stale", first == "usable" and outcome(out) == "stale" and ev.get("ageMs", 0) > MAX_AGE_MS
                   and ev.get("sourceTimestamp") == src and node and node["state"] == "STALE"
                   and bool(device) and all(m.timestamp == src for m in device),
                   f"usable, then Vor {outcome(out)} at age {ev.get('ageMs')} ms and twin {node and node['state']}; "
                   f"{len(device)} Muninn metrics all kept source time {src}",
                   expected={"vor": "stale", "twin": "STALE"}, actual={"vor": out["verdict"], "twin": node})


async def live_phase_b(gate: Gate, live: Live, stack: Stack, source: ControllableSource, a) -> None:
    print("[GATE] ===== live phase B: the controllable OPC UA source (readings with no value) =====", flush=True)
    twin = Twin(a.twin_port + 1)

    async def step(case: str, value, status: int, want_vor: str, want_twin: str, label: str, extra=None):
        if case != "live.B.Q01" and not gate.passed("live.B.Q01"):
            gate.blocked(case, "live Q01 on the controllable source did not pass first")
            return None
        injected = time.monotonic()
        src = source.set(value, status)
        def on_wire():
            return [m for _, _, _, m in live.probe.temps(EDGE, injected) if m.timestamp == src]
        out, text, node = await live.until(want_vor, want_twin, twin, injected + (MAX_AGE_MS - 700) / 1000,
                                           wire=lambda: bool(on_wire()), src=src)
        device = on_wire()
        got = outcome(out)
        ok = (got == want_vor and node is not None and node["state"] == want_twin
              and node.get("sourceTimestamp") == src and bool(device))
        if got == "usable":
            ok &= out["answer"]["sample"]["sourceTimestamp"] == src
        if extra:
            ok &= extra(out, node, device)
        gate.check(case, ok, f"{label}: Vor {got}; twin {node and node['state']}; {len(device)} Muninn metric(s) "
                   f"(expected Vor {want_vor}, twin {want_twin})",
                   expected={"vor": want_vor, "twin": want_twin},
                   actual={"vor": out["verdict"], "twin": node, "wire": [
                       {"is_null": m.is_null, "props": m.properties} for m in device[:3]]},
                   inputs={"value": repr(value), "status": status})
        return out, node, device

    async def no_previous_value(case: str, value_before: float, missing_status: int, seconds: float = 3.0):
        """After Vor first refuses the missing reading: every read for `seconds` refuses and carries no value."""
        reads = usable = leaked = 0
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            out, _ = await live.vor.read()
            reads += 1
            usable += out["verdict"]["usable"]
            leaked += value_before in numbers(out.get("answer"))
            await asyncio.sleep(0.2)
        gate.check(case, reads >= 10 and usable == 0 and leaked == 0,
                   f"{reads} reads after the missing reading: {usable} usable, {leaked} with the previous value",
                   expected={"usable": 0, "previousValue": 0}, actual={"reads": reads, "usable": usable,
                                                                       "previousValue": leaked})

    await step("live.B.Q01", TARGET, 0, "usable", "IN_TOLERANCE", "Q01 Good 42.0 on the controllable source",
               extra=lambda o, n, d: o["answer"]["sample"]["value"] == TARGET)
    # M1-02: normal -> missing (Good, no value) -> normal. The negative control serves the previous value with a new
    # timestamp instead, which is the defect W5 forbids.
    if a.negative_control == "previous-value":
        r = await step("live.B.M1-02.missing", TARGET, 0, "sample-unknown", "UNREADABLE",
                       "M1-02 missing reading replaced by the previous value with a new time (negative control)")
    else:
        r = await step("live.B.M1-02.missing", None, 0, "sample-unknown", "UNREADABLE",
                       "M1-02 Good with no value: explicit missing reading value-absent",
                       extra=lambda o, n, d: all(m.is_null and m.properties.get("missing_reason") == "value-absent"
                                                 for m in d)
                       and o["verdict"]["evidence"].get("missingReason") == "value-absent")
    if r is not None and gate.passed("live.B.M1-02.missing"):
        await no_previous_value("live.B.M1-02.no-previous-value", TARGET, 0)
    else:
        gate.blocked("live.B.M1-02.no-previous-value", "the missing reading was not refused")
    await step("live.B.M1-02.recover", TARGET, 0, "usable", "IN_TOLERANCE", "M1-02 normal again",
               extra=lambda o, n, d: o["answer"]["sample"]["value"] == TARGET)
    # E06: Bad and missing together. The twin says INVALID_QUALITY and Vor sample-unknown; both keep the raw Bad.
    want = "bad-quality" if a.negative_control == "overlap" else "sample-unknown"
    r = await step("live.B.Q04-Q09.overlap", None, BAD, want, "INVALID_QUALITY",
                   "Q04/Q09 Bad 0x80000000 with no value",
                   extra=lambda o, n, d: all(m.is_null and m.properties.get("ua_statuscode") == BAD
                                             and m.properties.get("missing_reason") == "value-absent" for m in d)
                   and o["verdict"]["evidence"].get("ua_statuscode") == "0x80000000" and n["quality"] == "BAD"
                   and n["statusCode"] == BAD)
    if r is not None and gate.passed("live.B.Q04-Q09.overlap"):
        await no_previous_value("live.B.Q04-Q09.no-previous-value", TARGET, BAD)
    else:
        gate.blocked("live.B.Q04-Q09.no-previous-value", "the overlap was not refused as expected")
    await step("live.B.recover", TARGET, 0, "usable", "IN_TOLERANCE", "normal after the overlap")
    counts = live.probe.missing_counts()
    gate.check("live.B.M1-02.missing-counts", counts.get(f"{EDGE}:value-absent", 0) > 0,
               f"missing readings on the wire by edge and reason: {counts}", expected="value-absent > 0", actual=counts)


async def drive_live(gate: Gate, stack: Stack, cfg: Path, probe: Probe, recipes: Path, mappings: Path, a) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "vor.server"],
                                   env={**os.environ, "VOR_CONFIG": str(cfg)})
    errlog = (a.work / "vor-server.log").open("w")
    try:
        async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            vor = VorMcp(session)
            live = Live(gate, vor, probe, a)
            await asyncio.sleep(3)  # Vor's MQTT subscription is not observable from here

            # Phase A: Muninn (device and node units) and the twin on the Bifrost sim.
            sim_url = f"opc.tcp://localhost:{a.sim_port}"
            stack.feed("muninn-a", recipes, sim_url, SIM_NS, EDGE, mappings)
            stack.feed("muninn-a-node", recipes, sim_url, SIM_NS, NODE_EDGE, None)
            stack.twin("twin-a", sim_url, a.twin_port)
            out, _ = await vor.read()
            if outcome(out) == "no-sample":
                stack.rebirth(EDGE)
            await live_phase_a(gate, live, stack, a)
            alive_a = {n: stack.alive(n) for n in ("muninn-a", "muninn-a-node", "twin-a")}
            for n in ("muninn-a", "muninn-a-node", "twin-a"):
                stack.kill(n)
            await asyncio.sleep(2)  # the killed Muninn's will (NDEATH) reaches Vor before the next birth

            # Phase B: the same Muninn and twin on the controllable source.
            source = ControllableSource(a.source_port)
            source.start()
            try:
                source.set(TARGET, 0)
                src_url = f"opc.tcp://127.0.0.1:{a.source_port}"
                stack.feed("muninn-b", recipes, src_url, SOURCE_NS, EDGE, mappings)
                stack.twin("twin-b", src_url, a.twin_port + 1)
                await live_phase_b(gate, live, stack, source, a)
                alive_b = {n: stack.alive(n) for n in ("muninn-b", "twin-b")}
            finally:
                for n in ("muninn-b", "twin-b"):
                    stack.kill(n)
                source.stop()
    finally:
        errlog.close()

    # Zero unhandled exceptions: every MCP call answered without a tool error, Vor's stderr has no traceback, and the
    # Muninn and twin processes stayed up with no uncaught exception or failed scheduled task in their logs.
    traces = {}
    for log in sorted(a.work.glob("*.log")):
        text = log.read_text(encoding="utf-8", errors="replace")
        hits = len(re.findall(r"Traceback \(most recent call last\)|Exception in thread|"
                              r"Unexpected error occurred in scheduled task|session ended after", text))
        if hits:
            traces[log.name] = hits
    alive = {**alive_a, **alive_b}
    gate.check("live.exceptions", vor.calls > 0 and not vor.errors and not traces and all(alive.values()),
               f"{vor.calls} MCP calls, {len(vor.errors)} tool errors; logs with uncaught exceptions {traces}; "
               f"processes up until stopped {alive}",
               expected={"toolErrors": 0, "logs": {}, "alive": True},
               actual={"calls": vor.calls, "toolErrors": vor.errors, "logs": traces, "alive": alive})


def step_live(gate: Gate, a) -> None:
    print("[GATE] ===== step live: sim/source -> Muninn -> MQTT -> Vor (MCP), and the twin =====", flush=True)
    stack = Stack(a)
    a.stack = stack
    stack.broker()
    stack.sim()
    recipes = stack.recipe_registry()
    pub = Publisher(Gates(stack.gates_jar), stack.source, a.work)
    registry = pub.registry(a.work / "registry")
    (a.work / "trusted-keys.jsonl").write_text(pub.authorized)
    cfg = a.work / "vor.json"
    cfg.write_text(json.dumps({"registry": "registry", "trustedKeys": "trusted-keys.jsonl", "stateDir": "state",
                               "mqtt": stack.mqtt, "questions": {QUESTION: {
                                   "stream": "line1", "binding": BINDING,
                                   "description": "Mixer1 process temperature in Cel"}}}), encoding="utf-8")
    with Probe(a.mqtt_port) as probe:
        asyncio.run(drive_live(gate, stack, cfg, probe, recipes, registry / "mappings", a))


# --- run ------------------------------------------------------------------------------------------------------------

LIVE_CASES = (["live.A.Q01", "live.A.Q03", "live.A.Q04", "live.A.Q05", "live.A.M1-03.units"]
              + [c for k in ("NaN", "+Infinity", "-Infinity") for c in (f"live.A.Q10-{k}.Q01-first", f"live.A.Q10-{k}")]
              + ["live.A.Q06.stale", "live.B.Q01", "live.B.M1-02.missing", "live.B.M1-02.no-previous-value",
                 "live.B.M1-02.recover", "live.B.Q04-Q09.overlap", "live.B.Q04-Q09.no-previous-value",
                 "live.B.recover", "live.B.M1-02.missing-counts", "live.exceptions"])
TEST_CASES = (["twin.T1.suite"] + [f"twin.{q}" for q in TWIN_TESTS]
              + ["muninn.M1.tests", "vor.V1-01.tests", "tyr.TY-01.tests"])


def git_head(path: Path) -> str | None:
    r = run("git", "-C", path, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def versions(a) -> dict:
    out = {"vor": git_head(ROOT), "bifrost": git_head(a.bifrost), "muninn": git_head(a.muninn),
           "twin": git_head(a.twin), "tyr": git_head(a.tyr), "python": platform.python_version(),
           "platform": platform.platform(), "hivemqImage": a.hivemq_image}
    r = run("docker", "image", "inspect", a.hivemq_image, "--format", "{{index .RepoDigests 0}}")
    out["hivemqDigest"] = r.stdout.strip() if r.returncode == 0 else None
    r = run("java", "-version")
    out["java"] = (r.stderr or r.stdout).splitlines()[0] if (r.stderr or r.stdout) else None
    for name, path in (("bifrostGatesJar", a.bifrost / "gates/target/bifrost-gates.jar"),
                       ("bifrostSimJar", a.bifrost / "sim/target/bifrost-sim.jar"),
                       ("muninnJar", a.muninn / "target/muninn.jar"),
                       ("tyrQCases", a.tyr / "fixtures/ty01/q-cases.json")):
        out[name] = file_sha(path)
    twins = sorted((a.twin / "control" / "target").glob("resequence-twin-control-*.jar"))
    out["twinJar"] = file_sha(twins[0]) if twins else None
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bifrost", type=Path, default=ROOT.parent / "bifrost")
    ap.add_argument("--muninn", type=Path, default=ROOT.parent / "muninn")
    ap.add_argument("--twin", type=Path, default=ROOT.parent / "resequence-twin-lab")
    ap.add_argument("--tyr", type=Path, default=ROOT.parent / "tyr")
    ap.add_argument("--tyr-python", default=sys.executable, help="the interpreter with Tyr's requirements")
    ap.add_argument("--steps", default=",".join(STEPS))
    ap.add_argument("--negative-control", choices=sorted(NEGATIVE_CONTROLS))
    ap.add_argument("--reports", type=Path, default=ROOT / "reports")
    ap.add_argument("--mqtt-port", type=int, default=1884)
    ap.add_argument("--sim-port", type=int, default=48460)
    ap.add_argument("--source-port", type=int, default=48461)
    ap.add_argument("--twin-port", type=int, default=18181, help="phase A twin; phase B uses the next port")
    ap.add_argument("--sim-scan-ms", type=int, default=3_600_000)
    ap.add_argument("--hivemq-image", default="hivemq/hivemq-ce@sha256:bac6d4d1d815bffe4bc9a7fca8d06ea12b32d34f84ef2f1851ff4548560ee67b")
    a = ap.parse_args()
    for name in ("bifrost", "muninn", "twin", "tyr"):
        setattr(a, name, getattr(a, name).resolve())
    steps = [s.strip() for s in a.steps.split(",") if s.strip()]
    unknown = [s for s in steps if s not in STEPS]
    if unknown:
        ap.error(f"unknown steps {unknown}; choose from {STEPS}")

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"-e06-{a.negative_control or 'gate'}"
    report_dir = a.reports / run_id
    a.work = Path(tempfile.mkdtemp(prefix="vor-e06-"))
    a.stack = None
    gate = Gate(a.negative_control)
    print(f"[GATE] run {run_id}, work dir {a.work}, steps {steps}", flush=True)
    for name in ("bifrost", "muninn", "twin", "tyr"):
        if not getattr(a, name).is_dir():
            print(f"[GATE] BLOCKED prerequisites: no {name} checkout at {getattr(a, name)}", flush=True)
            for c in TEST_CASES + LIVE_CASES:
                gate.blocked(c, f"no {name} checkout")
            break
    else:
        for step, fn, cases in (("tests", step_tests, TEST_CASES), ("fixed-t", step_fixed_t, None),
                                ("live", step_live, LIVE_CASES)):
            if step not in steps:
                gate.blocked(f"step.{step}", "step not selected")
                continue
            before = len(gate.results)
            try:
                fn(gate, a)
            except Blocked as e:
                print(f"[GATE] BLOCKED step {step}: {e}", flush=True)
                done = {r["caseId"] for r in gate.results}
                for c in (cases or [f"step.{step}"]):
                    if c not in done:
                        gate.blocked(c, str(e))
            except Exception as e:  # noqa: BLE001 - reported as a failed step, never as a pass
                while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
                    e = e.exceptions[0]
                gate.record(f"step.{step}", "FAIL", f"{type(e).__name__}: {e}")
            finally:
                if step == "live" and a.stack:
                    a.stack.stop()
            if len(gate.results) == before:
                gate.record(f"step.{step}", "FAIL", "the step recorded no case")

    # Reports: no keys, no secrets. The run's private keys live in the work dir, which is deleted.
    report_dir.mkdir(parents=True, exist_ok=True)
    counts = {k: sum(r["result"] == k for r in gate.results) for k in ("PASS", "FAIL", "BLOCKED")}
    (report_dir / "summary.json").write_text(json.dumps(
        {"runId": run_id, "item": "E06", "negativeControl": a.negative_control, "steps": steps, "counts": counts,
         "T": T_ISO, "cases": gate.results}, indent=2, default=str), encoding="utf-8")
    (report_dir / "versions.json").write_text(json.dumps(versions(a), indent=2), encoding="utf-8")
    for log in sorted(a.work.glob("*.log")):
        shutil.copyfile(log, report_dir / log.name)
    shutil.rmtree(a.work, ignore_errors=True)
    code = gate.exit_code()
    if a.negative_control:
        intended = NEGATIVE_CONTROLS[a.negative_control]
        failed = [r["caseId"] for r in gate.results if r["result"] == "FAIL"]
        verdict = f"failed at {intended} as intended" if failed == [intended] else f"NOT as intended ({intended})"
        print(f"[GATE] NEGATIVE CONTROL {a.negative_control}: {verdict}; failed cases {failed}", flush=True)
    print(f"[GATE] {'PASS' if code == 0 else ('FAIL' if code == 1 else 'BLOCKED')}: {counts}; report {report_dir}",
          flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
