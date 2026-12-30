"""Private coding-channel experiment. No Delegist CLI or live transport."""

from dataclasses import astuple, dataclass
import re
import sqlite3

from scripted_worker import Grant, Worker, digest, frame


@dataclass(frozen=True)
class Binding:
    attempt: str
    session: str
    dispatcher: str
    client: str
    protocol: str
    input_digest: str


@dataclass(frozen=True)
class Reply:
    session: str
    proposal: str
    disposition: str


def open_channel(host, grant, approved, observed):
    """Host-only setup. Both bindings come from protected fixtures, never a hello."""
    if not isinstance(grant, Grant) or grant.role != "coding":
        return "wrong_role"
    if type(approved) is not Binding or type(observed) is not Binding:
        return "binding_missing"
    if approved.protocol != "proposal-v1" or (
        approved.dispatcher, approved.client
    ) != ("fixture-dispatcher-1", "fixture-client-1"):
        return "fanout_unenforceable"
    if (any(type(v) is not str for v in astuple(approved) + astuple(observed))
            or not all(re.fullmatch(r"[a-z0-9-]{1,32}", v)
                       for v in (approved.attempt, approved.session))
            or observed != approved):
        return "binding_mismatch"
    if type(grant.source) is not bytes or digest(grant.source) != approved.input_digest:
        return "input_mismatch"

    # One serialized fixture driver. Never re-open an old attempt as new work.
    host.db.execute("""CREATE TABLE IF NOT EXISTS coding_sessions(
        generation INTEGER PRIMARY KEY, attempt TEXT UNIQUE, session TEXT UNIQUE,
        dispatcher TEXT, client TEXT, protocol TEXT, input_digest TEXT)""")
    if host.one("SELECT 1 FROM coding_sessions WHERE attempt=? OR session=?",
                approved.attempt, approved.session):
        return "binding_reused"

    def register(generation):
        host.db.execute("INSERT INTO coding_sessions VALUES (?,?,?,?,?,?,?)",
                        (generation, *astuple(approved)))

    try:
        peer = host.open("coding", grant, bind_session=register)
    except sqlite3.IntegrityError:
        return "binding_conflict"
    if not isinstance(peer, Worker):
        return peer

    def propose(name, operation):
        # Two bounded peer fields. The transport supplies the session and input.
        if (type(name) is not str or not re.fullmatch(r"[a-z0-9-]{1,32}", name)
                or type(operation) is not str or operation not in ("propose", "revise")):
            return Reply(approved.session, "", "invalid_frame")
        try:
            host.one("SELECT 1")
        except sqlite3.ProgrammingError:
            # A detached proposal closure may outlive its host connection.
            return Reply(approved.session, name, "stale_session")
        status = peer.submit(frame(name, peer.source, operation))
        return Reply(approved.session, name, status)

    return propose


def deliver_pending(host, observed):
    """Host only. Never take a destination, grant or permit from the peer."""
    row = host.one("""SELECT s.attempt,s.session,s.dispatcher,s.client,s.protocol,
                             s.input_digest,r.proposal
                      FROM requests r JOIN coding_sessions s USING(generation)
                      WHERE r.role='coding' AND r.settled=0""")
    if not row:
        return "no_pending_slot"
    binding = Binding(*row[:-1])
    if type(observed) is not Binding or observed != binding:
        return "binding_mismatch"
    if host.grant is None or digest(host.grant.source) != binding.input_digest:
        return "stale_session"
    return Reply(binding.session, row[-1], host.deliver())
