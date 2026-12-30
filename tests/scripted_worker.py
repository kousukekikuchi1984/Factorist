"""Test-only, single-trial host. No client, model, subprocess or transport."""

from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3


def digest(data):
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Grant:
    role: str
    source: bytes
    expires: int = 100
    adapter: str = "scripted"
    isolated: bool = True


def frame(proposal, source, operation="propose"):
    body = json.dumps([1, proposal, digest(source), operation]).encode()
    return len(body).to_bytes(4, "big") + body


class Worker:
    """The scripted peer receives just a proposal function and frozen input."""

    def __init__(self, submit, source):
        self.submit = submit
        self.source = source

    def propose(self, name):
        return self.submit(frame(name, self.source))


class Engine:
    """The endpoint owns intake. Observation may be delayed independently."""

    def __init__(self):
        self.intake = []
        self.visible = set()
        self.delay = False

    def invoke(self, key, source, proposal):
        if digest(proposal) != key[3] or json.loads(proposal[4:])[2] != digest(source):
            raise ValueError("input_mismatch")
        self.intake.append(key)
        if not self.delay:
            self.visible.add(key)
        return key

    def confirm(self, key):
        if key in self.intake:
            self.visible.add(key)


class Host:
    """One serialized driver. Faults are injected between committed steps."""

    def __init__(self, path, engine, bills, clock):
        self.db = sqlite3.connect(path)
        self.engine = engine
        self.bills = bills
        self.clock = clock
        self.grant = None
        self.generation = None
        self.launches = 0
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS trial(
                id INTEGER PRIMARY KEY, generation INTEGER, warned INTEGER);
            INSERT OR IGNORE INTO trial VALUES (1, 0, 0);
            CREATE TABLE IF NOT EXISTS stops(reason TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS requests(
                slot INTEGER PRIMARY KEY, generation INTEGER, role TEXT, proposal TEXT,
                fingerprint TEXT, frame BLOB, started INTEGER DEFAULT 0, returned INTEGER DEFAULT 0,
                arrived INTEGER DEFAULT 0, settled INTEGER DEFAULT 0,
                UNIQUE(generation, proposal));
        """)

    def one(self, query, *args):
        return self.db.execute(query, args).fetchone()

    def counts(self):
        return self.one("SELECT coalesce(sum(started),0), coalesce(sum(arrived),0), "
                        "coalesce(sum(settled),0) FROM requests")

    def stop(self, reason):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO stops VALUES (?)", (reason,))

    def resume(self, reason):
        hold = self.unresolved()
        if hold:
            return hold
        with self.db:
            changed = self.db.execute("DELETE FROM stops WHERE reason=?", (reason,))
            return "cleared" if changed.rowcount else "unknown_stop"

    def unresolved(self):
        row = self.one("SELECT started,returned,arrived FROM requests WHERE settled=0")
        if not row or not row[0]:
            return None
        if not row[1]:
            return "unknown_exposure"
        return "billing_missing" if row[2] else "unresolved_delivery"

    def gate(self, grant):
        if grant.adapter != "scripted" or grant.isolated is not True:
            return "fanout_unenforceable"
        if self.clock() >= min(grant.expires, 100):
            return "expired"
        if self.one("SELECT 1 FROM stops"):
            return "stop_active"
        return self.unresolved()

    def open(self, role, grant, *, bind_session=None):
        if role not in ("reasoning", "coding") or grant.role != role:
            return "wrong_role"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            denial = self.gate(grant)
            if denial:
                return denial
            if self.one("SELECT 1 FROM requests WHERE settled=0"):
                return "pending_slot"
            generation, = self.one("SELECT generation+1 FROM trial")
            if bind_session is not None:
                bind_session(generation)
            self.db.execute("UPDATE trial SET generation=?", (generation,))
        self.grant = grant
        self.generation = generation
        self.launches += 1
        return Worker(lambda data: self.submit(generation, grant, data), grant.source)

    def submit(self, generation, grant, data):
        if (type(data) is not bytes or not 4 < len(data) <= 516
                or int.from_bytes(data[:4], "big") != len(data) - 4):
            return "invalid_frame"
        try:
            fields = json.loads(data[4:].decode("utf-8"))
        except ValueError:
            return "invalid_frame"
        if type(fields) is not list or len(fields) != 4:
            return "invalid_frame"
        version, name, source, operation = fields
        if (type(version) is not int or version != 1 or type(name) is not str
                or not re.fullmatch(r"[a-z0-9-]{1,32}", name)
                or operation not in ("propose", "revise")):
            return "invalid_frame"
        if source != digest(grant.source):
            return "input_mismatch"
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if self.one("SELECT generation FROM trial") != (generation,):
                return "stale_session"
            old = self.one("SELECT fingerprint,settled FROM requests "
                           "WHERE generation=? AND proposal=?", generation, name)
            if old:
                if old[0] != digest(data):
                    return "conflict"
                return "settled" if old[1] else "pending"
            denial = self.gate(grant)
            if denial:
                return denial
            if self.one("SELECT 1 FROM requests WHERE settled=0"):
                return "pending_slot"
            slot = self.one("SELECT count(*) FROM requests")[0] + 1
            if slot > 100:
                return "cap_exhausted"
            self.db.execute("INSERT INTO requests(slot,generation,role,proposal,fingerprint,frame) "
                            "VALUES (?,?,?,?,?,?)", (slot, generation, grant.role, name, digest(data), data))
            if slot == 80:
                self.db.execute("UPDATE trial SET warned=warned+1")
                return "warning"
            return "allocated"

    def deliver(self, *, crash=False):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.one("SELECT slot,generation,role,fingerprint,started,frame FROM requests "
                           "WHERE settled=0")
            if not row:
                return "no_pending_slot"
            slot, generation, role, fingerprint, started, proposal = row
            if started:
                return self.unresolved()
            if (self.grant is None or self.grant.role != role or self.generation != generation
                    or self.one("SELECT generation FROM trial") != (generation,)):
                return "stale_session"
            denial = self.gate(self.grant)
            if denial:
                return denial
            self.db.execute("UPDATE requests SET started=1 WHERE slot=?", (slot,))
        if crash:
            return "interrupted"
        key = (slot, generation, role, fingerprint)
        if self.engine.invoke(key, self.grant.source, proposal) != key:
            return "return_mismatch"
        with self.db:
            self.db.execute("UPDATE requests SET returned=1 WHERE slot=?", (slot,))
        return self.reconcile()

    def reconcile(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            key = self.one("SELECT slot,generation,role,fingerprint FROM requests "
                           "WHERE started=1 AND settled=0")
            if not key:
                return "nothing_to_settle"
            if key not in self.engine.visible:
                return self.unresolved()
            self.db.execute("UPDATE requests SET arrived=1 WHERE slot=?", (key[0],))
            if key not in self.bills:
                return "billing_missing"
            amount = self.bills[key]
            if type(amount) is not int or amount != 0:
                return "zero_unproven"
            if self.unresolved() == "unknown_exposure":
                return "unknown_exposure"
            self.db.execute("UPDATE requests SET settled=1 WHERE slot=?", (key[0],))
            return "settled"
