"""Gates (i) refusal and (ii) side-by-side, plus V1-02 and V2-01/02, against live components and no mocks.

Stands up HiveMQ CE (docker compose), the Bifrost OPC UA sim, a mapping registry published with Bifrost's CLI and
fresh keys, Muninn ``feed --session --hierarchy``, and Vor over MCP stdio driven by a real MCP client. An OPC UA client
reads the sim directly and writes its status-control node.

    python scripts/vor_gate.py [--bifrost ../bifrost] [--muninn ../muninn] [--all-signed]
                               [--negative-control [bad-quality|unit|vor-publish]] [--reports reports]

Needs ``<bifrost>/{gates,sim}/target/*.jar`` and ``<muninn>/target/muninn.jar``, Docker, Java 17+, and the ``gate``
extra (``pip install -e ".[gate]"``). Every case prints one PASS, FAIL or BLOCKED line with its case id. Exit 0 only
when every case ran and held; 1 when a case failed; 2 when a prerequisite is missing (BLOCKED). Each run writes
``<reports>/<run-id>/summary.json`` (one entry per case) and ``versions.json`` (the commits and artifacts it used).

``--negative-control`` makes one case expect the wrong outcome, so the gate must fail (exit 1) at that case:
``bad-quality`` (the default) expects a usable answer under Bad quality, ``unit`` expects a usable answer from a
unit-unknown mapping, and ``vor-publish`` has the gate publish one message through Vor's own broker connection.

By default the recipe Muninn feeds is published unsigned and Muninn is told to allow only that, by name.
``--all-signed`` publishes the recipe signed instead (a fresh key, its trust anchor and a publish grant) and runs Muninn
with no allow flag, so every input Muninn reads must carry a valid attestation.

V2-02: Vor joins after Muninn's birth, so it first answers ``no-sample``; one rebirth, requested by the gate as a
separate host, must make it usable within three publish periods. Vor reaches the broker only through a TCP relay the
gate owns, which counts the MQTT packets Vor sends: it must send no PUBLISH. A probe subscribed to every topic checks
that the only messages on the broker are Muninn's births, data and deaths and the gate's own rebirth commands.

V2-01: the probe decodes every Muninn message, and each NBIRTH (seq 0) must be followed by the device's DBIRTH (seq 1)
and DDATA in sequence; Vor's usable answer must come from that device's DDATA.

V1-02: with the sim's value and Good status unchanged, Vor must refuse when, one at a time, Muninn publishes the value
under another ISA-95 location (location-mismatch), a byte of the signed mapping changes (provenance-mismatch), and the
mapping is re-signed with the unit set to unknown (unit-unknown). Bifrost's CLI refuses to publish a unit-unknown
measurement (semantic.unit), so, as in tests/test_refusal_table.py, the gate edits the released files, re-hashes the
chain and signs the next head version with the registry's own keys. After each case the registry is restored.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests"), str(ROOT / "src")]

from make_fixtures import Gates, Publisher, vor_read_source  # noqa: E402
from helpers import Keys, edit_json, republish, sign_head, statement_of  # noqa: E402

ENDPOINT, NS_URI = "opc.tcp://localhost:48400", "urn:bifrost:opcua:sim"
TEMP_NODE, TEMP_STATUS = "Line1/Mixer1.Temp", "Sim/Line1/Mixer1.Temp.StatusCode"
MQTT, GROUP, EDGE = "tcp://localhost:1883", "Bifrost:Line1", "recipe-edge"
QUESTION, BINDING = "mixer1-temp", "vor-binding-mixer1-temp"
EQUIPMENT, DEVICE = "mixer1", "synthetic-site:line1:mixer1"  # the bound location
MOVED_EQUIPMENT, MOVED_DEVICE = "mixer2", "synthetic-site:line1:mixer2"  # another location in the same hierarchy
BAD = 0x80020000  # BadInternalError
SESSION_MS = 1000  # Muninn's publish period
REBIRTH_WITHIN_MS = 3 * SESSION_MS
UNKNOWN_UNIT = {"status": "unknown"}

# Every case the gate runs, in order. A run passes only when each one ran and held.
CASES = (
    "V2.input-attestation", "V2.mcp-tools",
    "V2-02.no-sample", "V2-02.rebirth-usable", "V2-01.device-birth",
    "gate-ii.good", "gate-ii.bad",
    "V1-02.location", "V1-02.mapping", "V1-02.unit", "V1-02.restored",
    "gate-i.1-baseline", "gate-i.2-bad-quality", "gate-i.3-recovery", "gate-i.4-head-expired",
    "gate-i.5-meaning-retired",
    "V2-02.vor-publish-count", "V2-02.broker-traffic",
)
EXPECTED_ASSERTIONS = len(CASES)
# Each negative control and the case it must fail.
NEGATIVE_CONTROLS = {"bad-quality": "gate-ii.bad", "unit": "V1-02.unit", "vor-publish": "V2-02.vor-publish-count"}


class GateFailure(Exception):
    pass


class Blocked(GateFailure):
    """A prerequisite is missing: no case can say anything, so none passes."""


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_sha(path: Path) -> str | None:
    return sha(path.read_bytes()) if path.is_file() else None


def tree_sha(path: Path) -> str | None:
    """One SHA-256 over every file under `path`: relative path and content hash, sorted."""
    if not path.is_dir():
        return None
    lines = sorted(f"{p.relative_to(path).as_posix()} {sha(p.read_bytes())}" for p in path.rglob("*") if p.is_file())
    return sha("\n".join(lines).encode())


class Gate:
    def __init__(self, negative_control):
        # False/None: none; True: the caller's own (injection_gate.py); a NEGATIVE_CONTROLS key: this gate's.
        self.negative_control = negative_control
        self.assertions = 0
        self.previous: str | None = None
        self.results: list[dict] = []
        self._last = time.monotonic()

    def check(self, label: str, ok: bool, detail, case: str | None = None, expected=None, actual=None,
              inputs: dict | None = None) -> None:
        now = time.monotonic()
        self.assertions += 1
        result = "PASS" if ok else "FAIL"
        self.results.append({"caseId": case, "label": label, "result": result, "expected": expected,
                             "actual": actual, "skipReason": None, "durationMs": int((now - self._last) * 1000),
                             "inputs": inputs or {}})
        self._last = now
        print(f"[GATE] {result} {case + ' ' if case else ''}{label}", flush=True)
        if not ok:
            raise GateFailure(f"{case or label}: {json.dumps(detail, default=str)[:2000]}")

    def not_run(self, reason: str) -> None:
        """Every planned case that did not run is BLOCKED, with the reason: never a silent skip."""
        done = {r["caseId"] for r in self.results}
        for case in CASES:
            if case not in done:
                self.results.append({"caseId": case, "label": None, "result": "BLOCKED", "expected": None,
                                     "actual": None, "skipReason": reason, "durationMs": 0, "inputs": {}})
                print(f"[GATE] BLOCKED {case} ({reason})", flush=True)

    def outcome(self, out: dict) -> str:
        v = out["verdict"]
        return "usable" if v["usable"] else v["reason"]

    def transition(self, label: str, out: dict, expected: str, case: str | None = None) -> None:
        """One step of the refusal lifecycle: the expected outcome, and a different one from the step before."""
        got = self.outcome(out)
        self.check(f"{label}: {got} (expected {expected}, previous {self.previous})",
                   got == expected and got != self.previous, out, case=case, expected=expected, actual=got)
        self.previous = got


def log_has(path: Path, text: str) -> bool:
    return path.exists() and text in path.read_text(encoding="utf-8", errors="replace")


def wait_for(what: str, predicate, timeout: float, step: float = 0.5) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(step)
    raise GateFailure(f"timed out after {timeout:.0f}s waiting for {what}")


def run(*cmd: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), capture_output=True, text=True, **kw)


def port_open(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


class Stack:
    """The live components; every process and the broker are stopped on exit, pass or fail."""

    def __init__(self, bifrost: Path, muninn: Path, work: Path, all_signed: bool = False):
        self.work, self.procs, self.all_signed, self.rebirths = work, [], all_signed, 0
        self.muninn_proc: subprocess.Popen | None = None
        self.gates_jar = bifrost / "gates" / "target" / "bifrost-gates.jar"
        self.sim_jar = bifrost / "sim" / "target" / "bifrost-sim.jar"
        self.muninn_jar = muninn / "target" / "muninn.jar"
        self.recipe = muninn / "scripts" / "fixtures" / "Line1-Mixer-1.0.0.json"
        self.source = vor_read_source(bifrost)
        for f in (self.gates_jar, self.sim_jar, self.muninn_jar, self.recipe, self.source):
            if not f.exists():
                raise Blocked(f"missing {f} (build Bifrost and Muninn first)")
        self.compose = ROOT / "docker-compose.yml"

    def start(self, name: str, *cmd: str) -> Path:
        log = self.work / f"{name}.log"
        # Own process group, so stop() can end the whole tree: `java` is often a launcher that starts the real JVM.
        group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.procs.append(subprocess.Popen(list(cmd), stdout=log.open("w"), stderr=subprocess.STDOUT, **group))
        return log

    def broker(self) -> None:
        if shutil.which("docker") is None:
            raise Blocked("docker not found on PATH")
        run("docker", "rm", "-f", "vor-hivemq-ce")
        # Another broker on 1883 is not this gate's to remove: the run is blocked instead.
        if port_open(1883):
            raise Blocked("port 1883 is already in use by another broker")
        r = run("docker", "compose", "-f", str(self.compose), "up", "-d", "hivemq-ce")
        if r.returncode != 0:
            raise Blocked(f"broker did not start: {r.stderr}")
        def started() -> bool:
            r = run("docker", "logs", "vor-hivemq-ce")
            return "Started HiveMQ" in r.stdout + r.stderr

        try:
            wait_for("HiveMQ to start", started, 90, 1)
        except GateFailure as e:
            raise Blocked(str(e))

    def sim(self) -> None:
        if port_open(48400):
            raise Blocked("port 48400 is already in use (a sim from an earlier run?)")
        log = self.start("sim", "java", "-jar", str(self.sim_jar))
        try:
            wait_for("the OPC UA sim", lambda: log_has(log, "OPC-UA sim listening"), 60)
        except GateFailure as e:
            raise Blocked(str(e))

    def recipe_registry(self) -> Path:
        src, reg = self.work / "srcrepo", self.work / "recipe-registry"
        src.mkdir()
        shutil.copyfile(self.recipe, src / self.recipe.name)
        for cmd in (["init", "-q"], ["add", "."], ["commit", "-qm", "seed"]):
            r = run("git", "-c", "user.email=gate@local", "-c", "user.name=gate", "-C", str(src), *cmd)
            if r.returncode != 0:
                raise GateFailure(f"git {cmd[0]}: {r.stderr}")
        signer = []
        if self.all_signed:
            keys = self.work / "recipe-keys"
            r = run("java", "-jar", str(self.gates_jar), "identity", "keygen", "alice", "--out", str(keys))
            if r.returncode != 0:
                raise GateFailure(f"identity keygen failed: {r.stdout}{r.stderr}")
            (reg / "identity").mkdir(parents=True)
            # keygen prints the key's authorized-keys.jsonl line
            (reg / "identity" / "authorized-keys.jsonl").write_text(r.stdout.splitlines()[0] + "\n", newline="\n")
            grant = {"id": "publish-recipe", "principal": "alice", "action": "publish",
                     "target": "recipe-publication", "kind": "recipe-setpoints", "ref": "Line1-Mixer"}
            (reg / "identity" / "activation-policy.json").write_text(
                json.dumps({"version": "1", "default": "deny", "rules": [grant]}), newline="\n")
            signer = ["--by", "alice", "--by-key", str(keys / "alice.key")]
        r = run("java", "-jar", str(self.gates_jar), "provenance", "publish", str(reg), str(src), self.recipe.name,
                "Line1-Mixer", "1.0.0", *signer)
        if r.returncode != 0:
            raise GateFailure(f"provenance publish failed: {r.stdout}{r.stderr}")
        return reg

    def feed(self, recipes: Path, mappings: Path, equipment: str = EQUIPMENT, name: str = "muninn") -> Path:
        """Muninn's session for the OPC UA instance Line1/Mixer1, published as the hierarchy's `equipment`."""
        log = self.start(name, "java", "-jar", str(self.muninn_jar), "feed", str(recipes), "Line1-Mixer", "1.0.0",
                         ENDPOINT, NS_URI, "Line1/Mixer1", MQTT, GROUP, EDGE,
                         "--hierarchy", str(mappings), "line1", equipment, "--session", str(SESSION_MS),
                         # By default the recipe registry is published unsigned and the mapping release signed, so
                         # Muninn is told to require attestations and to allow only the unsigned recipe, by name.
                         # --all-signed signs the recipe too and passes no allow flag.
                         *(() if self.all_signed else ("--require-attestation", "--allow-unsigned-recipe")))
        self.muninn_proc = self.procs[-1]
        wait_for("the Muninn session", lambda: log_has(log, "session up"), 60)
        if not log_has(log, " attested; head version "):
            raise GateFailure(f"Muninn did not report the hierarchy's approval and head attestations ({log})")
        return log

    def rebirth(self) -> None:
        self.rebirths += 1
        r = run("java", "-jar", str(self.muninn_jar), "host", MQTT, "rebirth", GROUP, EDGE)
        if r.returncode != 0:
            raise GateFailure(f"rebirth request failed: {r.stdout}{r.stderr}")

    @staticmethod
    def _kill(p: subprocess.Popen) -> None:
        if os.name == "nt":
            run("taskkill", "/F", "/T", "/PID", str(p.pid))
        else:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        p.wait(timeout=30)

    def kill(self, p: subprocess.Popen) -> None:
        self._kill(p)
        self.procs.remove(p)

    def stop(self) -> None:
        for p in self.procs:
            self._kill(p)
        run("docker", "compose", "-f", str(self.compose), "stop", "hivemq-ce")


class Opc:
    """A plain OPC UA client on the sim: the direct read path and the status-control writer."""

    def __init__(self):
        from asyncua import Client
        self.client = Client(ENDPOINT)

    async def __aenter__(self):
        from asyncua import ua
        await self.client.connect()
        ns = await self.client.get_namespace_index(NS_URI)
        self.temp = self.client.get_node(ua.NodeId(TEMP_NODE, ns))
        self.status = self.client.get_node(ua.NodeId(TEMP_STATUS, ns))
        return self

    async def __aexit__(self, *_):
        await self.client.disconnect()

    async def read(self):
        return await self.temp.read_data_value(raise_on_bad_status=False)

    async def set_status(self, code: int) -> None:
        from asyncua import ua
        await self.status.write_value(ua.DataValue(ua.Variant(code, ua.VariantType.UInt32)))


class Probe:
    """Subscribes to every topic and sorts what it sees: Muninn's own messages, rebirth commands, anything else.
    Muninn's messages are also kept as (kind, device, seq) for the session check."""

    MUNINN = ("NBIRTH", "NDATA", "NDEATH", "DBIRTH", "DDATA", "DDEATH")

    def __init__(self):
        import paho.mqtt.client as mqtt
        self.muninn, self.ncmd, self.other = 0, 0, []
        self.events: list[tuple[str, str | None, object]] = []
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="vor-gate-probe", clean_session=True)
        self.client.on_connect = lambda c, *_: c.subscribe("#", qos=1)
        self.client.on_subscribe = lambda *_: self.ready.set()
        self.client.on_message = self._on_message

    def _on_message(self, _c, _u, msg) -> None:
        from vor.sparkplug import decode
        parts = msg.topic.split("/")
        if len(parts) >= 4 and parts[0] == "spBv1.0" and parts[1] == GROUP and parts[3] == EDGE:
            if parts[2] in self.MUNINN:
                self.muninn += 1
                try:
                    seq = decode(msg.payload).seq
                except Exception:  # noqa: BLE001 - kept as such, and the session check reports it
                    seq = "undecodable"
                with self.lock:
                    self.events.append((parts[2], parts[4] if len(parts) > 4 else None, seq))
                return
            if parts[2] == "NCMD":
                self.ncmd += 1
                return
        self.other.append(msg.topic)

    def snapshot(self) -> list:
        with self.lock:
            return list(self.events)

    def __enter__(self):
        self.client.connect("localhost", 1883)
        self.client.loop_start()
        if not self.ready.wait(15):
            raise Blocked("the topic probe did not subscribe")
        return self

    def __exit__(self, *_):
        self.client.loop_stop()
        self.client.disconnect()


def session_problems(events: list, device: str) -> tuple[int, list]:
    """V2-01 on the wire: each NBIRTH is seq 0, then the device's DBIRTH is seq 1, then its DDATA count on by one
    (255 wraps to 0). NDEATH ends a session. Returns the number of births and every message that breaks the rule."""
    births, problems, expect = 0, [], None
    for n, (kind, dev, seq) in enumerate(events):
        if kind == "NDEATH":
            expect = None
            continue
        if kind == "NBIRTH":
            births += 1
            if seq != 0:
                problems.append((n, kind, dev, seq, "NBIRTH seq is not 0"))
            expect = ("DBIRTH", 1)
            continue
        if expect is None:
            problems.append((n, kind, dev, seq, "outside a session"))
            continue
        if (kind, seq) != expect or dev != device:
            problems.append((n, kind, dev, seq, f"expected {expect[0]} seq {expect[1]} on {device}"))
        expect = ("DDATA", (expect[1] + 1) % 256)
    return births, problems


class Relay:
    """A TCP relay the gate owns between Vor and the broker. It counts the MQTT control packets on each side of Vor's
    connection, so what Vor sends to the broker is measured on the wire, not taken from Vor."""

    TYPES = {1: "CONNECT", 2: "CONNACK", 3: "PUBLISH", 4: "PUBACK", 5: "PUBREC", 6: "PUBREL", 7: "PUBCOMP",
             8: "SUBSCRIBE", 9: "SUBACK", 10: "UNSUBSCRIBE", 11: "UNSUBACK", 12: "PINGREQ", 13: "PINGRESP",
             14: "DISCONNECT", 15: "AUTH"}

    def __init__(self, upstream: int = 1883):
        self.upstream = upstream
        self.sent, self.received = Counter(), Counter()  # client -> broker, broker -> client
        self.connections = 0
        self.lock = threading.Lock()
        self.sockets: list[socket.socket] = []
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self) -> str:
        return f"tcp://127.0.0.1:{self.port}"

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.listener.accept()
                upstream = socket.create_connection(("127.0.0.1", self.upstream))
            except OSError:
                return
            with self.lock:
                self.connections += 1
                self.sockets += [client, upstream]
            threading.Thread(target=self._pump, args=(client, upstream, self.sent), daemon=True).start()
            threading.Thread(target=self._pump, args=(upstream, client, self.received), daemon=True).start()

    def _pump(self, src: socket.socket, dst: socket.socket, counts: Counter) -> None:
        buf = bytearray()
        try:
            while data := src.recv(65536):
                dst.sendall(data)
                buf += data
                with self.lock:
                    self._count(buf, counts)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

    @classmethod
    def _count(cls, buf: bytearray, counts: Counter) -> None:
        """Counts and drops every whole packet at the head of `buf` (fixed header: type, then a 1-4 byte length)."""
        while len(buf) >= 2:
            length, shift, i = 0, 0, 1
            while True:
                if i >= len(buf):
                    return
                b = buf[i]
                length |= (b & 0x7F) << shift
                i += 1
                if not b & 0x80:
                    break
                shift += 7
                if shift > 21:
                    counts["MALFORMED"] += 1
                    buf.clear()
                    return
            if len(buf) < i + length:
                return
            counts[cls.TYPES.get(buf[0] >> 4, "RESERVED")] += 1
            del buf[:i + length]

    def counts(self) -> dict:
        with self.lock:
            return {"connections": self.connections, "sent": dict(self.sent), "received": dict(self.received)}

    def close(self) -> None:
        self.listener.close()
        with self.lock:
            for s in self.sockets:
                try:
                    s.close()
                except OSError:
                    pass


class VorClient:
    def __init__(self, session):
        self.session = session

    async def read(self) -> dict:
        r = await self.session.call_tool("read_governed", {"question_id": QUESTION})
        return json.loads(r.content[0].text)

    async def until(self, gate: Gate, outcome: str, timeout: float, between=None, poll: float = 0.5) -> dict:
        """Poll read_governed until it gives `outcome`; `between` runs every few polls (e.g. a rebirth request)."""
        deadline, n, out = time.monotonic() + timeout, 0, None
        while time.monotonic() < deadline:
            out = await self.read()
            if gate.outcome(out) == outcome:
                return out
            n += 1
            if between and n % 6 == 1:
                between()
            await asyncio.sleep(poll)
        return out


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


def sample_value(out: dict):
    return ((out.get("answer") or {}).get("sample") or {}).get("value")


def topic_of(out: dict) -> str | None:
    return (((out.get("answer") or {}).get("sample") or {}).get("source") or {}).get("topic")


def evidence(out: dict) -> dict:
    return out["verdict"].get("evidence") or {}


def verdict_of(out: dict) -> dict:
    """What a summary keeps of an answer: the verdict, and the sample value, topic and head of a usable one."""
    kept = {"verdict": out["verdict"]}
    if out.get("answer"):
        kept["sample"] = {"value": sample_value(out), "topic": out["answer"]["sample"]["source"]["topic"]}
        kept["head"] = out["answer"]["head"]
    return kept


async def side_by_side(gate: Gate, vor: VorClient, opc: Opc) -> float:
    print("[GATE] ===== gate (ii): side by side =====", flush=True)
    direct = await opc.read()
    out = await vor.read()
    v1 = direct.Value.Value
    v2 = sample_value(out)
    gate.check(f"good: direct {v1} == Vor {v2}, Vor usable with pin, UCUM unit and policy",
               out["verdict"]["usable"] and v1 == v2 and out["answer"]["pin"]["digest_rule"] == "raw-bytes-sha256"
               and out["answer"]["unit"]["system"] == "UCUM" and "maxAgeMs" in out["answer"]["policy"], out,
               case="gate-ii.good", expected={"outcome": "usable", "value": v1}, actual=verdict_of(out))

    await opc.set_status(BAD)
    out = await vor.until(gate, "bad-quality", 15)
    direct = await opc.read()
    expected = "usable" if gate.negative_control == "bad-quality" else "bad-quality"
    gate.check(f"bad: direct still returns {direct.Value.Value} (status 0x{direct.StatusCode.value:08X}), "
               f"Vor {gate.outcome(out)} with no sample value (expected {expected})",
               direct.Value.Value == v1 and direct.StatusCode.value == BAD and gate.outcome(out) == expected
               and out["answer"] is None and v1 not in numbers(out), out,
               case="gate-ii.bad", expected=expected, actual=verdict_of(out))
    await opc.set_status(0)
    return v1


async def location_mapping_unit(gate: Gate, vor: VorClient, opc: Opc, stack: Stack, recipes: Path, mappings: Path,
                                pub: Publisher, v1: float) -> None:
    """V1-02: the sim keeps the same value and Good status while the location, the signed mapping and the unit change
    one at a time. Each must be refused for its own reason and evidence, never answered because the value is fine."""
    print("[GATE] ===== V1-02: same value, changed location, mapping and unit =====", flush=True)
    keys = Keys.from_bifrost(pub.keys, "proposer", "approver")
    head = json.loads((mappings / "heads" / "line1.json").read_bytes())
    root = mappings / "releases" / head["id"] / head["version"]
    mapping_file, semantics_file = root / "payload" / "mappings" / "0.json", root / "payload" / "semantics" / "0.json"
    mapping_source = f"mappings/releases/{head['id']}/{head['version']}/payload/mappings/0.json"

    async def baseline() -> tuple[bool, dict]:
        out = await vor.until(gate, "usable", 60)
        return gate.outcome(out) == "usable" and sample_value(out) == v1, out

    async def same_input() -> tuple[bool, str]:
        d = await opc.read()
        return d.Value.Value == v1 and d.StatusCode.value == 0, f"{d.Value.Value} 0x{d.StatusCode.value:08X}"

    def refused(out: dict, reason: str) -> bool:
        return gate.outcome(out) == reason and out["answer"] is None and v1 not in numbers(out)

    # Location: Muninn reads the same OPC UA node but publishes it as mixer2, a location the binding does not name.
    base_ok, base = await baseline()
    stack.kill(stack.muninn_proc)
    stack.feed(recipes, mappings, MOVED_EQUIPMENT, "muninn-moved")
    out = await vor.until(gate, "location-mismatch", 60)
    same, raw = await same_input()
    ev = evidence(out)
    gate.check(f"location: Muninn publishes {raw} as {MOVED_DEVICE}; Vor {gate.outcome(out)} with device "
               f"{ev.get('device')}, expected {ev.get('expected')} (baseline {gate.outcome(base)})",
               base_ok and same and refused(out, "location-mismatch") and ev.get("device") == MOVED_DEVICE
               and ev.get("expected") == DEVICE
               and str((ev.get("source") or {}).get("topic", "")).endswith(f"/{EDGE}/{MOVED_DEVICE}"), out,
               case="V1-02.location", expected={"reason": "location-mismatch", "device": MOVED_DEVICE,
                                                "expected": DEVICE, "direct": f"{v1} 0x00000000"},
               actual={"direct": raw, **verdict_of(out)})
    stack.kill(stack.muninn_proc)
    stack.feed(recipes, mappings, EQUIPMENT, "muninn-restored")

    # Signed mapping: one field of the released mapping file changes (a looser maxAgeMs) and nothing is re-signed.
    base_ok, base = await baseline()
    original = mapping_file.read_bytes()
    edit_json(mapping_file, lambda d: d["mappings"][0]["temporalPolicy"].__setitem__("maxAgeMs", 3_600_000))
    changed = mapping_file.read_bytes()
    out = await vor.read()
    same, raw = await same_input()
    ev = evidence(out)
    mapping_file.write_bytes(original)
    gate.check(f"mapping: {mapping_source} changed after signing, same input {raw}; Vor {gate.outcome(out)} "
               f"({ev.get('rule')}, expected {str(ev.get('expected'))[:12]}, computed {str(ev.get('computed'))[:12]})",
               base_ok and same and refused(out, "provenance-mismatch") and ev.get("rule") == "release-file"
               and ev.get("file") == mapping_source and ev.get("expected") == sha(original)
               and ev.get("computed") == sha(changed), out,
               case="V1-02.mapping", expected={"reason": "provenance-mismatch", "rule": "release-file",
                                               "file": mapping_source, "expected": sha(original),
                                               "computed": sha(changed)},
               actual={"direct": raw, **verdict_of(out)}, inputs={"signed": sha(original), "changed": sha(changed)})

    # Unit: semantic unit and outputUnit both unknown, the chain re-hashed and the next head version signed with the
    # registry's own keys. The signature verifies, so the refusal must be unit-unknown: a head-unverified or
    # provenance-mismatch here would be a broken re-signing, not the unit rule, and fails the case.
    base_ok, base = await baseline()
    version = statement_of(mappings, "line1")["predicate"]["headVersion"]
    saved = {p: p.read_bytes() for p in [*root.rglob("*"), mappings / "heads" / "line1.json"] if p.is_file()}
    edit_json(semantics_file, lambda d: d["members"][0].__setitem__("unit", UNKNOWN_UNIT))
    edit_json(mapping_file, lambda d: d["mappings"][0].__setitem__("outputUnit", UNKNOWN_UNIT))
    republish(mappings, "line1", keys, version=version + 1)
    resigned = statement_of(mappings, "line1")["predicate"]["headVersion"]
    unit_mapping, unit_semantics = mapping_file.read_bytes(), semantics_file.read_bytes()
    out = await vor.read()
    same, raw = await same_input()
    ev = evidence(out)
    for p, data in saved.items():
        p.write_bytes(data)
    sign_head(mappings, "line1", keys, version=version + 2)
    expected = "usable" if gate.negative_control == "unit" else "unit-unknown"
    ok = gate.outcome(out) == expected if expected == "usable" else (
        refused(out, "unit-unknown") and ev.get("unit") == UNKNOWN_UNIT
        and ev.get("source") == {"file": mapping_source, "sha256": sha(unit_mapping)})
    gate.check(f"unit: unit and outputUnit {json.dumps(UNKNOWN_UNIT)} re-signed as head version {resigned}, "
               f"same input {raw}; Vor {gate.outcome(out)} (expected {expected}) with unit {ev.get('unit')}",
               base_ok and same and resigned == version + 1 and ok, out,
               case="V1-02.unit", expected={"reason": expected, "unit": UNKNOWN_UNIT,
                                            "source": {"file": mapping_source, "sha256": sha(unit_mapping)}},
               actual={"direct": raw, **verdict_of(out)},
               inputs={"headVersion": resigned, "mapping": sha(unit_mapping), "semantics": sha(unit_semantics)})

    out = await vor.until(gate, "usable", 15)
    gate.check(f"restored: the original release under head version {version + 2} answers {gate.outcome(out)} "
               f"with {sample_value(out)}",
               gate.outcome(out) == "usable" and sample_value(out) == v1
               and out["answer"]["head"]["headVersion"] == version + 2, out,
               case="V1-02.restored", expected={"outcome": "usable", "value": v1, "headVersion": version + 2},
               actual=verdict_of(out))


async def refusal(gate: Gate, vor: VorClient, opc: Opc, stack: Stack, mappings: Path, pub: Publisher) -> None:
    print("[GATE] ===== gate (i): refusal lifecycle =====", flush=True)
    gate.transition("1 baseline", await vor.until(gate, "usable", 15), "usable", "gate-i.1-baseline")

    await opc.set_status(BAD)
    gate.transition("2 bad quality", await vor.until(gate, "bad-quality", 15), "bad-quality", "gate-i.2-bad-quality")

    await opc.set_status(0)
    gate.transition("3 recovery", await vor.until(gate, "usable", 15), "usable", "gate-i.3-recovery")

    # An expired head signed now by the gate with the registry's own synthetic keys: Bifrost's CLI refuses a lifetime
    # under one day, and Vor has no clock or check override, so the gate writes the bytes.
    attestation = mappings / "head-attestations" / "line1.dsse.json"
    original = attestation.read_bytes()
    version = statement_of(mappings, "line1")["predicate"]["headVersion"] + 1
    signed = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    sign_head(mappings, "line1", Keys.from_bifrost(pub.keys, "proposer", "approver"), version=version,
              signed_at=signed, lifetime=timedelta(days=1))
    gate.transition("4 head expired", await vor.read(), "head-expired", "gate-i.4-head-expired")

    attestation.write_bytes(original)
    pub.add_lifecycle(mappings.parent, ["deprecate", "retire"])
    gate.transition("5 meaning retired", await vor.read(), "meaning-retired", "gate-i.5-meaning-retired")


async def drive(stack: Stack, cfg: Path, recipes: Path, mappings: Path, pub: Publisher, gate: Gate,
                probe: Probe) -> None:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=sys.executable, args=["-m", "vor.server"],
                                   env={**os.environ, "VOR_CONFIG": str(cfg)})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = [t.name for t in (await session.list_tools()).tools]
        gate.check(f"MCP lists exactly read_governed ({tools})", tools == ["read_governed"], tools,
                   case="V2.mcp-tools", expected=["read_governed"], actual=tools)
        vor = VorClient(session)
        # V2-02. Vor joined after the edge node's birth, so it has no sample until a rebirth, which it never requests
        # itself. Its MQTT subscription is not observable from here, so the gate waits a few seconds before asking.
        out = await vor.read()
        gate.check(f"Vor answers no-sample before any rebirth ({gate.outcome(out)})", gate.outcome(out) == "no-sample",
                   out, case="V2-02.no-sample", expected="no-sample", actual=verdict_of(out))
        await asyncio.sleep(3)
        stack.rebirth()
        asked = time.monotonic()
        out = await vor.until(gate, "usable", 15, poll=0.1)
        took_ms = int((time.monotonic() - asked) * 1000)
        gate.check(f"Vor answers usable {took_ms} ms after one rebirth request (limit {REBIRTH_WITHIN_MS} ms, three "
                   f"publish periods; {gate.outcome(out)})",
                   gate.outcome(out) == "usable" and took_ms <= REBIRTH_WITHIN_MS, out,
                   case="V2-02.rebirth-usable", expected={"outcome": "usable", "withinMs": REBIRTH_WITHIN_MS},
                   actual={"tookMs": took_ms, **verdict_of(out)})
        # V2-01 on the normal Muninn path: the births so far (the first one, before Vor joined, and the rebirth) each
        # open a session NBIRTH 0 -> DBIRTH 1 -> DDATA 2, 3, ... on the bound device. Vor's first sample after the
        # rebirth may be the DBIRTH's own metric; within three publish periods it must come from the device's DDATA.
        first = topic_of(out)
        dbirth, ddata = (f"spBv1.0/{GROUP}/{kind}/{EDGE}/{DEVICE}" for kind in ("DBIRTH", "DDATA"))
        deadline = time.monotonic() + REBIRTH_WITHIN_MS / 1000
        while topic_of(out) != ddata and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
            out = await vor.read()
        events = probe.snapshot()
        births, problems = session_problems(events, DEVICE)
        topic = topic_of(out)
        gate.check(f"device path: {births} births, each NBIRTH 0 -> DBIRTH 1 -> DDATA in sequence on {DEVICE} "
                   f"({len(events)} messages, {len(problems)} out of order); Vor's sample from {first}, then {topic}",
                   births >= 2 and not problems and first in (dbirth, ddata) and topic == ddata
                   and gate.outcome(out) == "usable", {"problems": problems[:20], "events": events[:40]},
                   case="V2-01.device-birth",
                   expected={"birthsAtLeast": 2, "problems": 0, "first": [dbirth, ddata], "then": ddata},
                   actual={"births": births, "problems": problems[:20], "messages": len(events), "first": first,
                           "then": topic, "outcome": gate.outcome(out)})
        async with Opc() as opc:
            v1 = await side_by_side(gate, vor, opc)
            await location_mapping_unit(gate, vor, opc, stack, recipes, mappings, pub, v1)
            await refusal(gate, vor, opc, stack, mappings, pub)


def git_commit(path: Path) -> str | None:
    r = run("git", "-C", str(path), "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def versions(a, stack: Stack | None) -> dict:
    image = run("docker", "image", "inspect", "hivemq/hivemq-ce:latest", "--format", "{{index .RepoDigests 0}}")
    java = run("java", "-version")
    return {
        "vor": git_commit(ROOT), "bifrost": git_commit(a.bifrost), "muninn": git_commit(a.muninn),
        # Uncommitted changes in a checkout: the commit alone does not name what ran.
        "dirty": {name: bool(run("git", "-C", str(path), "status", "--porcelain", "--untracked-files=no").stdout.strip())
                  for name, path in (("vor", ROOT), ("bifrost", a.bifrost), ("muninn", a.muninn))},
        "artifacts": {} if stack is None else {
            "bifrost-gates.jar": file_sha(stack.gates_jar), "bifrost-sim.jar": file_sha(stack.sim_jar),
            "muninn.jar": file_sha(stack.muninn_jar)},
        "hivemqImage": image.stdout.strip() if image.returncode == 0 else None,
        "java": ((java.stderr or java.stdout).splitlines() or [None])[0] if java.returncode == 0 else None,
        "python": platform.python_version(),
    }


def write_report(a, run_id: str, gate: Gate, stack: Stack | None, outcome: str, error: str | None, started: str,
                 took_ms: int) -> Path:
    out = a.reports / run_id
    out.mkdir(parents=True, exist_ok=True)
    inputs = {"gate": file_sha(Path(__file__)), "docker-compose.yml": file_sha(ROOT / "docker-compose.yml")}
    if stack is not None:
        inputs.update({"recipe": file_sha(stack.recipe), "vor-read-bundle": tree_sha(stack.source)})
    summary = {"runId": run_id, "mode": "all-signed" if a.all_signed else "recipe-allowed-unsigned",
               "negativeControl": a.negative_control, "result": outcome, "error": error, "startedAt": started,
               "durationMs": took_ms, "expectedCases": list(CASES), "inputs": inputs, "cases": gate.results}
    (out / "summary.json").write_text(json.dumps(summary, indent=2, default=str) + "\n", encoding="utf-8")
    (out / "versions.json").write_text(json.dumps(versions(a, stack), indent=2) + "\n", encoding="utf-8")
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bifrost", type=Path, default=ROOT.parent / "bifrost")
    ap.add_argument("--muninn", type=Path, default=ROOT.parent / "muninn")
    ap.add_argument("--negative-control", nargs="?", const="bad-quality", choices=sorted(NEGATIVE_CONTROLS))
    ap.add_argument("--all-signed", action="store_true")
    ap.add_argument("--reports", type=Path, default=ROOT / "reports")
    a = ap.parse_args()
    a.bifrost, a.muninn = a.bifrost.resolve(), a.muninn.resolve()
    started = datetime.now(timezone.utc)
    run_id = (started.strftime("%Y%m%dT%H%M%SZ") + ("-all-signed" if a.all_signed else "-recipe-allowed-unsigned")
              + (f"-nc-{a.negative_control}" if a.negative_control else ""))
    t0 = time.monotonic()
    gate = Gate(a.negative_control)
    work = Path(tempfile.mkdtemp(prefix="vor-gate-"))
    stack = relay = None
    outcome, error = "PASS", None
    try:
        stack = Stack(a.bifrost, a.muninn, work, a.all_signed)
        print(f"[GATE] work dir {work}", flush=True)
        stack.broker()
        stack.sim()
        recipes = stack.recipe_registry()
        pub = Publisher(Gates(stack.gates_jar), stack.source, work)
        registry = pub.registry(work / "registry")
        (work / "trusted-keys.jsonl").write_text(pub.authorized)
        relay = Relay()
        cfg = work / "vor.json"
        cfg.write_text(json.dumps({"registry": "registry", "trustedKeys": "trusted-keys.jsonl", "stateDir": "state",
                                   "mqtt": relay.url, "questions": {QUESTION: {
                                       "stream": "line1", "binding": BINDING,
                                       "description": "Mixer1 process temperature in Cel"}}}), encoding="utf-8")
        with Probe() as probe:
            log = stack.feed(recipes, registry / "mappings")
            if a.all_signed:
                gate.check("Muninn fed a signed recipe with no allow flag",
                           log_has(log, "Line1-Mixer@1.0.0 attested by alice"), str(log),
                           case="V2.input-attestation", expected="attested by alice")
            else:
                gate.check("Muninn fed the unsigned recipe allowed by name",
                           log_has(log, "Line1-Mixer@1.0.0 is unsigned"), str(log),
                           case="V2.input-attestation", expected="unsigned, allowed by name")
            asyncio.run(drive(stack, cfg, recipes, registry / "mappings", pub, gate, probe))
            if a.negative_control == "vor-publish":
                # Stands in for a Vor that publishes: one message through Vor's relay, on a topic of Muninn's edge,
                # which the topic probe alone would count as Muninn's.
                import paho.mqtt.client as mqtt
                c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="vor-gate-negative-control")
                c.connect("127.0.0.1", relay.port)
                c.loop_start()
                c.publish(f"spBv1.0/{GROUP}/DDATA/{EDGE}/{DEVICE}", b"", qos=1).wait_for_publish(10)
                c.loop_stop()
                c.disconnect()
            time.sleep(1)
            counts = relay.counts()
            sent, received = counts["sent"], counts["received"]
            gate.check(f"Vor's broker connection sent {sent.get('PUBLISH', 0)} PUBLISH ({counts['connections']} "
                       f"connection(s); sent {sent}; received {received.get('PUBLISH', 0)} PUBLISH)",
                       counts["connections"] >= 1 and sent.get("CONNECT", 0) >= 1 and sent.get("SUBSCRIBE", 0) >= 1
                       and received.get("PUBLISH", 0) > 0 and sent.get("PUBLISH", 0) == 0, counts,
                       case="V2-02.vor-publish-count",
                       expected={"sent PUBLISH": 0, "sent CONNECT": ">=1", "sent SUBSCRIBE": ">=1",
                                 "received PUBLISH": ">0"}, actual=counts)
            gate.check(f"broker traffic is Muninn's ({probe.muninn} messages) and the gate's rebirth commands "
                       f"({probe.ncmd} of {stack.rebirths}); no other topic (other: {probe.other[:5]})",
                       probe.muninn > 0 and probe.ncmd == stack.rebirths and not probe.other,
                       {"other": probe.other[:20]}, case="V2-02.broker-traffic",
                       expected={"ncmd": stack.rebirths, "other": []},
                       actual={"muninn": probe.muninn, "ncmd": probe.ncmd, "other": probe.other[:20]})
        if gate.assertions != EXPECTED_ASSERTIONS:
            raise GateFailure(f"{gate.assertions} assertions ran, expected {EXPECTED_ASSERTIONS}")
    except Exception as e:
        while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:  # the MCP client's task group wraps it
            e = e.exceptions[0]
        outcome, error = ("BLOCKED" if isinstance(e, Blocked) else "FAIL"), f"{type(e).__name__}: {e}"
        print(f"[GATE] {outcome}: {error}", flush=True)
        gate.not_run(f"not reached: {error[:120]}")
        for log in sorted(work.glob("*.log")):
            print(f"--- {log.name} (tail) ---")
            print("\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]))
    finally:
        if relay:
            relay.close()
        if stack:
            stack.stop()
        # The private keys of this run (mapping proposer/approver, recipe signer) are not kept.
        for keys in ("keys", "recipe-keys"):
            shutil.rmtree(work / keys, ignore_errors=True)
    report = write_report(a, run_id, gate, stack, outcome, error, started.isoformat(),
                          int((time.monotonic() - t0) * 1000))
    print(f"[GATE] report {report}", flush=True)
    if outcome != "PASS":
        return 2 if outcome == "BLOCKED" else 1
    print(f"[GATE] PASS: {gate.assertions} cases, gates (i) and (ii), V1-02, V2-01 and V2-02", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
