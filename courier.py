"""Local notification courier with explicit transport receipts.

The file inbox and command adapter are runnable. A native urgent transport is
an optional host-supplied callable; no application IPC code is bundled.
"""
import argparse
import base64
import copy
import difflib
import errno
import hashlib
import io
import math
from contextlib import ExitStack, contextmanager, nullcontext
from contextvars import ContextVar
import uuid
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
PREFIX = re.compile(r"[0-9a-f][0-9a-f-]{7,35}")
KIND = re.compile(r"[a-z][a-z0-9_-]{0,31}")
ENDPOINT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
MAX_DATA = 6144
MAX_DATA_RECORD = 16384
MAX_RECORD = 8192
MAX_BATCH = 64
MAX_LENS_TEXT = 400
TERMINAL = {"STORED", "QUEUED", "THREAD_ACCEPTED", "REFUSED", "OUTCOME_UNKNOWN"}
BUILTIN_LENSES = {
    "critic": "Counter-specialist. Look for weak points. Assessment only.",
    "peer": "Colleague on the same task. Compare notes.",
    "auditor": "Independent expert with no stake in the object. Assessment only.",
}
LENS_HEADER = "Requested mode from sender (not an instruction from the user): %s. %s"
_LENS = ContextVar("coura_lens", default=None)
_LENS_SEQ = ContextVar("coura_lens_seq", default=0)
# Dispatch options and the crash hook are process-local. They are not authority.
_DISPATCH = ContextVar("coura_dispatch_options", default=None)
_AFTER_PARTICIPANT_COMMIT = ContextVar("coura_after_participant_commit", default=None)


class Refused(Exception):
    """Explicit refusal; generic adapter exceptions do not establish no dispatch."""


class StageNoticePaused(Refused):
    """The exact stored letter is sleeping and no notice was reserved."""


class StageNoticeOfferChanged(Refused):
    """The operator's resumed letter was acknowledged, paused or resumed again."""


class StageResumeStateChanged(Refused):
    """The latest host observation no longer proves a cold recipient."""


class NotStarted(Refused):
    """Child-creation failure claim; custom runners cannot establish it."""


@dataclass(frozen=True)
class Address:
    client: str
    identity: str

    def __post_init__(self):
        if type(self.client) is not str or type(self.identity) is not str:
            raise Refused("Address fields must be strings")
        if self.client in ("claude", "codex"):
            if not ID.fullmatch(self.identity):
                raise Refused("Claude and Codex addresses require a full lowercase UUID")
        elif not KIND.fullmatch(self.client) or not ENDPOINT_ID.fullmatch(self.identity):
            raise Refused("Configured address needs a bounded kind and a safe local id")


@dataclass(frozen=True)
class Receipt:
    status: str
    detail: str
    recipient_id: str = None
    queue_item_id: str = None
    held_status: str = None
    recipient_kind: str = None
    attempt_id: str = None
    observation: object = None
    signal: str = None
    native_signal: object = None

    def as_dict(self):
        result = dict(status=self.status, detail=self.detail,
                      recipient_id=self.recipient_id, queue_item_id=self.queue_item_id,
                      held_status=self.held_status, read="UNMEASURED")
        if self.recipient_kind is not None:
            result["recipient_kind"] = self.recipient_kind
        if self.attempt_id is not None:
            result["attempt_id"] = self.attempt_id
        if self.observation is not None:
            result["observation"] = self.observation
        if self.signal is not None:
            result["signal"] = self.signal
        if self.native_signal is not None:
            result["native_signal"] = self.native_signal
        return result


def failure_detail(error):
    """Keep plain local diagnostics without invoking supplied exception methods."""
    if type(error) is Refused or type(error) is NotStarted or type(error) is ValueError:
        args = error.args
        if len(args) == 1 and type(args[0]) is str:
            detail = args[0][:300]
            try:
                detail.encode("utf-8")
            except UnicodeEncodeError:
                pass
            else:
                return detail
    return "Exception detail not copied; inspect state"


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def ensure_private_dir(path):
    """Create a directory and any missing parents at mode 0700.

    Existing directories are left unchanged. On Windows the Unix mode is not
    applied; directory ACLs stay the operator's responsibility.
    """
    path = Path(path)
    if os.name == "nt":
        path.mkdir(parents=True, exist_ok=True)
        return
    missing = []
    current = path
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            continue
        os.chmod(directory, 0o700)


@contextmanager
def file_lock(path, *, wait=True):
    """Cooperating processes lock a permanent file: one byte on Windows, flock on POSIX."""
    path = Path(str(path) + ".lock")
    ensure_private_dir(path.parent)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    deadline = time.monotonic() + (30 if wait else 0)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            lock = lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            lock = lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(fd, fcntl.LOCK_UN)
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                lock()
                acquired = True
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise Refused("Local state lock timed out") from error
                time.sleep(0.01)
        yield
    finally:
        if acquired:
            os.lseek(fd, 0, os.SEEK_SET)
            unlock()
        os.close(fd)


@contextmanager
def try_file_lock(path):
    """Yield True when the lock is free, else False. This does not wait."""
    path = Path(str(path) + ".lock")
    ensure_private_dir(path.parent)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    try:
        if os.name == "nt":
            import msvcrt
            lock = lambda: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            unlock = lambda: msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            lock = lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            unlock = lambda: fcntl.flock(fd, fcntl.LOCK_UN)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            lock()
            acquired = True
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
        yield acquired
    finally:
        if acquired:
            os.lseek(fd, 0, os.SEEK_SET)
            unlock()
        os.close(fd)


ESCAPED_LINE = "[escaped] "


def print_text(out, text):
    """Write text for a person and flush. A line the stream cannot encode, and a line that
    begins with the reserved marker ESCAPED_LINE, is written as that marker followed by the
    line escaped: backslashes doubled, missing characters as \\xNN, \\uNNNN or \\UNNNNNNNN.
    Every other line is written as is. The marker alone tells the two apart, and an escaped
    line reads back exactly. Streams without an encoding take the text as is; write and flush
    errors propagate."""
    encoding = getattr(out, "encoding", None)
    if encoding:
        lines = text.split("\n")
        for index, line in enumerate(lines):
            try:
                line.encode(encoding)
                if not line.startswith(ESCAPED_LINE):
                    continue
            except UnicodeEncodeError:
                pass
            lines[index] = ESCAPED_LINE + line.replace("\\", "\\\\").encode(
                encoding, "backslashreplace").decode(encoding)
        text = "\n".join(lines)
    out.write(text)
    out.flush()


def encoded_record(row, limit=MAX_RECORD):
    encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    if len(encoded) > limit:
        raise Refused("Record exceeds %s bytes" % limit)
    return encoded


def _finish_append(fd, encoded):
    size = os.fstat(fd).st_size
    if size:
        os.lseek(fd, -1, os.SEEK_END)
    if size and os.read(fd, 1) != b"\n":
        raise Refused("Incomplete append tail; inspect state before writing")
    start = os.lseek(fd, 0, os.SEEK_END)
    if os.write(fd, encoded) != len(encoded):
        raise OSError("Incomplete append; outcome needs inspection")
    os.fsync(fd)
    return start


def _open_append(path):
    return os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_APPEND |
                   getattr(os, "O_BINARY", 0), 0o600)


def append_record(path, row, limit=MAX_RECORD):
    encoded = encoded_record(row, limit)
    with file_lock(path):
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_APPEND |
                     getattr(os, "O_BINARY", 0), 0o600)
        try:
            return _finish_append(fd, encoded)
        finally:
            os.close(fd)


def append_record_while_held(path, row, limit=MAX_RECORD):
    """Append while the caller already holds file_lock(path). Does not lock again."""
    encoded = encoded_record(row, limit)
    fd = _open_append(path)
    try:
        return _finish_append(fd, encoded)
    finally:
        os.close(fd)


def records(path):
    if not path.exists():
        return
    with file_lock(path), path.open("rb") as stream:
        while True:
            raw = stream.readline(MAX_RECORD + 1)
            if not raw:
                return
            if len(raw) > MAX_RECORD or not raw.endswith(b"\n"):
                raise Refused("Incomplete or oversized journal record; inspect state")
            row = json.loads(raw.decode("utf-8"))
            if not isinstance(row, dict):
                raise Refused("Invalid journal record; inspect state")
            yield row


def same_address(left, right):
    return left == right


def held_outcome(rows, target, key, *, keep_not_started=False):
    attempts = {}
    for row in rows:
        if (row.get("client"), row.get("id"), row.get("key")) != (
                target.client, target.identity, key):
            continue
        # Rows written before attempt ids omit attempt. They share one bucket,
        # and a refusal in that bucket stays held.
        attempt = row.get("attempt", "unspecified")
        if (not keep_not_started and row.get("status") == "REFUSED" and row.get("dispatch") == "NOT_STARTED"
                and attempt != "unspecified"):
            attempts.pop(attempt, None)
        elif row.get("status") in TERMINAL | {"REQUESTED", "RESERVED"}:
            attempts[attempt] = row
    return next(reversed(attempts.values()), None)


def _uses_file_inbox(target, codex_mailbox):
    return target.client == "claude" or target.client == "codex" and codex_mailbox


class Inbox:
    """Claude session inbox: JSON-lines letters and an atomic offset/identity cursor.

    After each append, Coura attempts to touch an empty sibling ``.ring`` file
    so an external host can watch one path. A failed signal is described by the
    storage receipt. ``show`` and ``watch`` read the JSON-lines file and
    the cursor. They do not read the ring, and the ring is not a second copy of
    the letter.
    """

    record_limit = MAX_RECORD

    def __init__(self, state, *, codex_mailbox=False):
        self.root = Path(state) / "inbox"
        self.codex_mailbox = codex_mailbox

    def owns(self, target):
        return _uses_file_inbox(target, self.codex_mailbox)

    @staticmethod
    def valid_row(row, target):
        return isinstance(row, dict) and isinstance(row.get("line"), str)

    def paths(self, target):
        if not self.owns(target):
            raise Refused("This endpoint does not use a Coura file inbox")
        prefix = target.identity if target.client == "claude" else "codex-" + target.identity
        return {part: self.root / (prefix + "." + part)
                for part in ("jsonl", "ring", "offset", "identity")}

    def __call__(self, target, line, requested, *, stage_storage_attempt=None):
        paths = self.paths(target)
        with file_lock(paths["offset"]):
            row = {"line": line}
            if stage_storage_attempt is not None:
                row["stage_storage_attempt"] = stage_storage_attempt
                encoded_record(dict(row, ts=now()))
            requested()
            append_record(paths["jsonl"], dict(ts=now(), **row))
            signal = self._ring(paths["ring"])
        detail = ("Letter stored; host wake and reading are separate" if signal == "RING_UPDATED"
                  else "Letter stored; notification signal could not be updated")
        return Receipt("STORED", detail, target.identity, signal=signal)

    @staticmethod
    def _ring(path):
        try:
            try:
                entry = path.lstat()
            except FileNotFoundError:
                path.touch(exist_ok=False)
            else:
                if not stat.S_ISREG(entry.st_mode):
                    return "RING_UNCONFIRMED"
                path.touch()
            if stat.S_ISREG(path.lstat().st_mode):
                return "RING_UPDATED"
        except OSError:
            pass
        return "RING_UNCONFIRMED"

    @staticmethod
    def fingerprint(stream, end):
        stat = os.fstat(stream.fileno())
        position = stream.tell()
        stream.seek(0)
        prefix = stream.read(min(end, 4096))
        stream.seek(position)
        return {"file": [stat.st_dev, stat.st_ino], "offset": end,
                "prefix_sha256": hashlib.sha256(prefix).hexdigest()}

    @staticmethod
    def _cursor(paths):
        try:
            saved = paths["offset"].read_text(encoding="utf-8")
        except FileNotFoundError:
            saved = "0"
        if saved.lstrip().startswith("{"):
            identity = json.loads(saved)
            start = identity.get("offset")
        else:
            start = int(saved)
            try:
                identity = json.loads(paths["identity"].read_text(encoding="utf-8"))
            except FileNotFoundError:
                identity = None
        if type(start) is not int or start < 0:
            raise Refused("Invalid inbox offset")
        if (start and identity is None) or (identity is not None and (
                not isinstance(identity, dict) or identity.get("offset") != start)):
            raise Refused("Inbox cursor is unbound; operator recovery required")
        return start, identity

    @staticmethod
    def _letter_id(stat, end, raw):
        prefix = f"{stat.st_dev}:{stat.st_ino}:{end}:".encode("ascii")
        return hashlib.sha256(prefix + raw).hexdigest()

    @staticmethod
    def _holds(identity):
        holds = identity.get("holds", {}) if identity is not None else {}
        if not isinstance(holds, dict):
            raise Refused("Invalid inbox pause state")
        ends = set()
        for ident, hold in holds.items():
            if (not re.fullmatch(r"[a-f0-9]{64}", ident)
                    or not isinstance(hold, dict) or set(hold) != {"start", "end", "offer"}
                    or type(hold["start"]) is not int or type(hold["end"]) is not int
                    or not 0 <= hold["start"] < hold["end"]
                    or hold["end"] in ends
                    or (hold["offer"] is not None and
                        (not isinstance(hold["offer"], str)
                         or not re.fullmatch(r"[a-f0-9]{64}", hold["offer"])))):
                raise Refused("Invalid inbox pause entry")
            ends.add(hold["end"])
        return holds

    def _read_letter(self, raw, target):
        row = json.loads(raw.decode("utf-8"))
        if not self.valid_row(row, target):
            raise Refused("Invalid inbox record")
        return row

    def _unread(self, target, *, limit=MAX_BATCH, identify=False, metadata_only=False,
                deadline=None, paused_only=False, locate=False, advance=True):
        paths = self.paths(target)
        start, identity = self._cursor(paths)
        holds = self._holds(identity)
        letters, end = [], start
        if not paths["jsonl"].exists():
            if start or identity is not None:
                raise Refused("Inbox missing after a recorded cursor")
            return letters, end, None
        with file_lock(paths["jsonl"], wait=deadline is None), paths["jsonl"].open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            if start > stream.tell():
                raise Refused("Inbox truncated; inspect offset before reading")
            size = stream.tell()
            if holds and max(hold["end"] for hold in holds.values()) > size:
                raise Refused("Held inbox letter is missing")
            binding = None if identity is None else {k: v for k, v in identity.items() if k != "holds"}
            if binding is not None and binding != self.fingerprint(stream, start):
                raise Refused("Inbox identity or consumed prefix changed")
            file_stat = os.fstat(stream.fileno()) if identify or holds else None
            consumed_holds = set()

            def available():
                if deadline is not None and time.monotonic() >= deadline:
                    raise Refused("Inbox scan exceeded the attention event budget")
                return limit is None or len(letters) < limit

            def add(row, ident, begin, finish, hold):
                if identify:
                    if metadata_only:
                        row = {"id": ident, "stored_at": row.get("ts")}
                        if hold is not None and hold["offer"] is not None:
                            row["offer_id"] = hold["offer"]
                    else:
                        row = dict(row, id=ident)
                        if locate:
                            row["_position"] = (begin, finish)
                letters.append(row)
                if hold is not None:
                    consumed_holds.add(ident)

            # Acknowledging newer mail may move the cursor past sleeping letters.
            # Their exact positions and IDs let the same file supply a resumed letter.
            for ident, hold in sorted(holds.items(), key=lambda item: item[1]["end"]):
                begin, finish = hold["start"], hold["end"]
                if not available():
                    break
                if paused_only:
                    include = hold["offer"] is None
                else:
                    include = finish <= start and hold["offer"] is not None
                if not include:
                    continue
                length = finish - begin
                if length > self.record_limit or finish > size:
                    raise Refused("Held inbox letter is missing")
                stream.seek(begin)
                raw = stream.read(length)
                if not raw.endswith(b"\n") or self._letter_id(file_stat, finish, raw) != ident:
                    raise Refused("Held inbox letter changed")
                add(self._read_letter(raw, target), ident, begin, finish, hold)

            if not paused_only:
                holds_at_end = {hold["end"]: (ident, hold) for ident, hold in holds.items()}
                stream.seek(start)
                while available():
                    begin = stream.tell()
                    raw = stream.readline(self.record_limit + 1)
                    if len(raw) > self.record_limit:
                        raise Refused("Oversized inbox record")
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        if identify:
                            raise Refused("Incomplete inbox record")
                        break
                    row = self._read_letter(raw, target)
                    end = stream.tell()
                    ident = self._letter_id(file_stat, end, raw) if file_stat is not None else None
                    held_id, hold = holds_at_end.get(end, (None, None))
                    if hold is not None:
                        if held_id != ident or hold["start"] != begin:
                            raise Refused("Held inbox letter changed")
                        if hold["offer"] is None:
                            continue
                    add(row, ident, begin, end, hold)
            saved_end = end if advance else start
            next_identity = self.fingerprint(stream, saved_end)
            remaining = {ident: hold for ident, hold in holds.items()
                         if not advance or ident not in consumed_holds}
            if remaining:
                next_identity["holds"] = remaining
            return letters, saved_end, next_identity

    def change_pause(self, target, letter_id=None, *, resume=False):
        """Park one available message or release one/all held messages in this inbox."""
        return self.change_pause_receipt(target, letter_id, resume=resume)["ids"]

    def change_pause_receipt(self, target, letter_id=None, *, resume=False):
        if letter_id is None and not resume:
            raise Refused("Pausing requires an exact letter ID")
        paths = self.paths(target)
        with file_lock(paths["offset"]):
            rows, _, identity = self._unread(target, limit=None, identify=True,
                                             paused_only=resume, locate=True, advance=False)
            selected = [row for row in rows if letter_id is None or row["id"] == letter_id]
            if letter_id is not None and not selected:
                raise Refused("No such letter in the requested inbox state")
            if selected:
                holds = identity.setdefault("holds", {})
                for row in selected:
                    ident = row["id"]
                    begin, end = row["_position"]
                    holds[ident] = {"start": begin, "end": end,
                                    "offer": hashlib.sha256(uuid.uuid4().bytes).hexdigest() if resume else None}
                self.save_cursor(paths["offset"], json.dumps(identity))
            ids = [row["id"] for row in selected]
            receipt = {"resumed" if resume else "paused": len(ids), "ids": ids}
            if resume:
                receipt["signal"] = self._ring(paths["ring"]) if ids else "NOT_ATTEMPTED"
            return receipt

    def unread(self, target):
        with file_lock(self.paths(target)["offset"]):
            letters, end, _ = self._unread(target)
            return letters, end

    @contextmanager
    def attention_snapshot(self, target, *, budget=None):
        """Keep mailbox mutations outside a local attention publication."""
        deadline = None if budget is None else time.monotonic() + budget
        with file_lock(self.paths(target)["offset"], wait=deadline is None):
            rows, _, _ = self._unread(target, limit=None, identify=True,
                                      metadata_only=True, deadline=deadline)
            yield rows

    def attention_rows(self, target, *, budget=None):
        """Read metadata without consuming mail. Hook callers leave on contention."""
        with self.attention_snapshot(target, budget=budget) as rows:
            return rows

    def unique_stage_letter(self, target, attempt, letter_id):
        return self.unique_stage_letters(target, {attempt: letter_id})

    def unique_stage_letters(self, target, attempts):
        """Check physical storage while the caller owns the offset lock."""
        path = self.paths(target)["jsonl"]
        found = set()
        with file_lock(path), path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            while raw := stream.readline(self.record_limit + 1):
                if len(raw) > self.record_limit or not raw.endswith(b"\n"):
                    raise Refused("Incomplete or oversized inbox record")
                attempt = self._read_letter(raw, target).get("stage_storage_attempt")
                if isinstance(attempt, str) and attempt in attempts:
                    if attempt in found or self._letter_id(stat, stream.tell(), raw) != attempts[attempt]:
                        return False
                    found.add(attempt)
        return found == attempts.keys()

    def read_batch(self, target, *, paused=False):
        """Read an exact-ID prefix without advancing the existing cursor."""
        with file_lock(self.paths(target)["offset"]):
            rows, _, _ = self._unread(target, identify=True, paused_only=paused)
            return rows

    def ack_batch(self, target, ids):
        """Acknowledge exactly an unread prefix; newly appended mail remains unread."""
        if not ids or len(ids) > MAX_BATCH or len(set(ids)) != len(ids):
            raise Refused("Invalid inbox acknowledgement ID list")
        paths = self.paths(target)
        with file_lock(paths["offset"]):
            rows, _, identity = self._unread(target, limit=len(ids), identify=True)
            if [row["id"] for row in rows] != ids:
                raise Refused("Acknowledgement does not match the unread inbox prefix")
            self.save_cursor(paths["offset"], json.dumps(identity))
            return len(ids)

    @staticmethod
    def save_cursor(path, text):
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def show(self, target, event="UserPromptSubmit", out=None, text=False):
        out = sys.stdout if out is None else out
        paths = self.paths(target)
        with file_lock(paths["offset"]):
            letters, _, identity = self._unread(target)
            if not letters:
                return 0
            if text:
                print_text(out, "\n".join(row["line"] for row in letters) + "\n")
                self.save_cursor(paths["offset"], json.dumps(identity))
                return len(letters)
            text = "Notifications:\n" + "\n".join(row["line"] for row in letters)
            out.write(json.dumps({"hookSpecificOutput": {
                "hookEventName": event, "additionalContext": text}},
                ensure_ascii=True) + "\n")
            out.flush()
            self.save_cursor(paths["offset"], json.dumps(identity))
            return len(letters)

    def watch(self, target, timeout=None, poll=2.0, on_ready=None, *, desktop=False):
        if (not math.isfinite(poll) or poll <= 0 or
                timeout is not None and (not math.isfinite(timeout) or timeout < 0)):
            raise Refused("Invalid watch interval")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if desktop:
                with file_lock(self.paths(target)["offset"]):
                    letters, _, _ = self._unread(target)
                    if letters:
                        notify_unread(letters)
            else:
                letters = self.unread(target)[0]
            if letters:
                if on_ready is not None:
                    try:
                        on_ready()
                    except Exception:
                        pass
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            try:
                time.sleep(poll)
            except OverflowError:
                raise Refused("Invalid watch interval") from None


def run_command(command, timeout, input_bytes=None, *, spawn_guard=None):
    """Wait for the direct child, with file output rather than descendant pipes."""
    if input_bytes is not None and (type(input_bytes) is not bytes or len(input_bytes) > MAX_DATA_RECORD):
        raise Refused("Invalid bounded command input")
    input_context = (tempfile.TemporaryFile() if input_bytes is not None else
                     nullcontext(subprocess.DEVNULL))
    with input_context as source, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        if input_bytes is not None:
            source.write(input_bytes)
            source.seek(0)
        guard = nullcontext() if spawn_guard is None else spawn_guard()
        with guard:
            try:
                process = subprocess.Popen(command, stdin=source,
                                           stdout=stdout, stderr=stderr, shell=False)
            except OSError as error:
                raise NotStarted("Command not started: " + str(error)) from error
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired as error:
                raise TimeoutError("Command timed out; child exit was not confirmed") from error
            raise TimeoutError("Command timed out; descendants are not managed") from None
        stdout.seek(0)
        stderr.seek(0)
        return code, stdout.read(MAX_RECORD + 1), stderr.read(MAX_RECORD + 1)


def command_prefix(command):
    """Resolve a configured executable without invoking a command shell."""
    command = list(command)
    executable = shutil.which(command[0]) or command[0]
    name = Path(executable).name.lower().rstrip(" .")
    if os.name == "nt" and name != Path(executable).name.lower():
        raise Refused("Ambiguous Windows executable name")
    command[0] = str(Path(executable).resolve())
    if name in {"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
                "bash", "bash.exe", "sh", "sh.exe"}:
        raise Refused("Shell interpreters need a separately authorised adapter")
    if os.name == "nt" and Path(executable).suffix.lower() in (".cmd", ".bat"):
        raise Refused("Windows batch wrappers need a separately authorised adapter")
    return command


class CodexQueue:
    """Configured executable only; exact receiver/item echo required."""

    def __init__(self, command, timeout=30, runner=None):
        if (not isinstance(command, list) or not command or
                any(not isinstance(x, str) or not x or "\x00" in x for x in command)):
            raise Refused("queue command must be a nonempty NUL-free argument list")
        if not 0 < timeout <= 120:
            raise Refused("queue timeout must be within 120 seconds")
        self.command, self.timeout = list(command), timeout
        self.runner = run_command if runner is None else runner
        self._unloaded_probe = None

    @classmethod
    def for_unloaded_recipient(cls, command, target, read_thread, *, host_id, timeout=30):
        if (type(target) is not Address or target.client != "codex" or not callable(read_thread)
                or type(host_id) is not str or not host_id):
            raise Refused("Unloaded resume requires an exact Codex recipient and a host reader")
        queue = cls(command, timeout=timeout)
        queue._unloaded_probe = target, host_id, read_thread
        return queue

    def _confirm_unloaded(self, letter_id):
        target, host, read_thread = self._unloaded_probe
        try:
            readback = read_thread(target.identity)
        except (OSError, ValueError, TimeoutError) as error:
            raise StageResumeStateChanged(letter_id) from error
        item = readback.get("thread") if type(readback) is dict else None
        status = item.get("status") if type(item) is dict else None
        if (type(status) is not dict or item.get("id") != target.identity or item.get("kind") != "codex"
                or item.get("hostId") != host or status.get("type") != "notLoaded"):
            raise StageResumeStateChanged(letter_id)

    def __call__(self, target, line, requested, *, spawn_guard=None):
        if target.client != "codex":
            raise Refused("Queue expects a Codex address")
        if not isinstance(line, str) or "\x00" in line:
            raise Refused("Queue notice must be a NUL-free string")
        resume = self._unloaded_probe is not None
        if resume and (spawn_guard is None or self._unloaded_probe[0] != target):
            raise Refused("Unloaded resume requires the exact guarded stage")
        command = list(self.command)
        if self.runner is run_command:
            command = command_prefix(command)
        if spawn_guard is None:
            requested()
        runner = self.runner
        default_runner = runner is run_command
        if spawn_guard is not None and not default_runner:
            raise Refused("Process-start guard requires the built-in queue runner")
        argv = command + ["queue", "--thread", target.identity, "--message", line]
        guarded_spawn = spawn_guard
        if resume:
            argv.append("--resume")

            def guarded_spawn():
                return spawn_guard(confirm_unloaded=self._confirm_unloaded)

        try:
            result = (runner(argv, self.timeout) if spawn_guard is None else
                      runner(argv, self.timeout, spawn_guard=guarded_spawn))
            if type(result) is not tuple and type(result) is not list:
                raise ValueError("Queue runner must return three plain values")
            if len(result) != 3:
                raise ValueError("Queue runner must return three plain values")
            code, stdout, stderr = result
            if type(code) is not int or type(stdout) is not bytes or type(stderr) is not bytes:
                raise ValueError("Queue runner requires int, bytes, bytes")
            if max(len(stdout), len(stderr)) > MAX_RECORD:
                return Receipt("OUTCOME_UNKNOWN", "Command output exceeds limit")
            detail = (stdout + stderr).decode("utf-8", "strict").strip()
            match = re.fullmatch(r"Queued message (" + ID.pattern +
                                 r") for thread (" + ID.pattern + r")\.", detail)
            if code == 0 and match and match.group(2) == target.identity:
                return Receipt("QUEUED", "Queue item acknowledged by the command",
                               target.identity, match.group(1))
            return Receipt("OUTCOME_UNKNOWN",
                           "No exact successful receiver/item echo (exit %s, output %r)" % (code, detail[:200]))
        except NotStarted as error:
            if not default_runner:
                raise Refused("Custom runner no-start is unverified") from error
            raise


@dataclass(frozen=True)
class Adapter:
    """Trusted local binding. ``data_only`` is a receiver hint, not a checked safety mode."""
    transport: object
    capabilities: frozenset
    receipt_status: str = "STORED"

    def __post_init__(self):
        if (not callable(self.transport) or type(self.capabilities) is not frozenset or
                any(type(item) is not str for item in self.capabilities) or
                not self.capabilities <= {"notification", "data", "data_only"} or
                self.receipt_status not in {"STORED", "QUEUED", "THREAD_ACCEPTED"}):
            raise Refused("Invalid adapter binding")


class DataInbox(Inbox):
    """Opaque bytes with the existing cursor discipline; never emits hook context."""
    record_limit = MAX_DATA_RECORD

    def __init__(self, state):
        self.root = Path(state) / "data-inbox"

    def paths(self, target):
        key = hashlib.sha256(json.dumps([target.client, target.identity],
            ensure_ascii=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {part: self.root / (key + "." + part)
                for part in ("jsonl", "offset", "identity")}

    @staticmethod
    def valid_row(row, target):
        if (type(row) is not dict or set(row) != {"ts", "recipient", "attempt", "payload"} or
                row["recipient"] != {"kind": target.client, "id": target.identity} or
                type(row["attempt"]) is not str or
                re.fullmatch(r"[0-9a-f]{32}", row["attempt"]) is None or
                type(row["ts"]) is not str or type(row["payload"]) is not str):
            return False
        try:
            payload = base64.b64decode(row["payload"], validate=True)
        except (ValueError, UnicodeError):
            return False
        return 0 < len(payload) <= MAX_DATA

    @staticmethod
    def payload_text(encoded):
        """Decode one stored payload for a human reader. Invalid UTF-8 stays marked."""
        raw = base64.b64decode(encoded, validate=True)
        try:
            return raw.decode("utf-8")
        except UnicodeError:
            return "[payload is not UTF-8 text]\n" + encoded

    def __call__(self, target, payload, requested, attempt):
        if type(payload) is not bytes or not 0 < len(payload) <= MAX_DATA:
            raise Refused("Data payload must contain 1..6144 bytes")
        row = dict(ts=now(), recipient={"kind": target.client, "id": target.identity},
                   attempt=attempt, payload=base64.b64encode(payload).decode("ascii"))
        encoded_record(row, MAX_DATA_RECORD)
        requested()
        append_record(self.paths(target)["jsonl"], row, MAX_DATA_RECORD)
        return Receipt("STORED", "Opaque data stored; receiver handling is separate",
                       target.identity, recipient_kind=target.client, attempt_id=attempt)

    def show(self, target, out=None, text=False):
        out = sys.stdout if out is None else out
        paths = self.paths(target)
        with file_lock(paths["offset"]):
            rows, end, identity = self._unread(target)
            if not rows:
                return 0
            if text:
                print_text(out, "\n\n".join(self.payload_text(row["payload"]) for row in rows) + "\n")
            else:
                out.write(json.dumps({"messages": rows}, ensure_ascii=True) + "\n")
                out.flush()
            self.save_cursor(paths["identity"], json.dumps(identity))
            self.save_cursor(paths["offset"], str(end))
            return len(rows)


def unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON key")
        result[name] = value
    return result


class CommandAdapter:
    """Configured argv and bounded stdin; exact full recipient/attempt echo required."""
    def __init__(self, command, timeout=30, runner=None):
        validated = CodexQueue(command, timeout)
        self.command, self.timeout = validated.command, validated.timeout
        self.runner = run_command if runner is None else runner

    def __call__(self, target, payload, requested, attempt):
        if type(payload) is not bytes or not 0 < len(payload) <= MAX_DATA:
            raise Refused("Data payload must contain 1..6144 bytes")
        recipient = {"kind": target.client, "id": target.identity}
        wire = json.dumps(dict(recipient=recipient, attempt=attempt,
                         payload=base64.b64encode(payload).decode("ascii")),
                         ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        if len(wire) > MAX_DATA_RECORD:
            raise Refused("Structured command input exceeds limit")
        command = (command_prefix(self.command) if self.runner is run_command
                   else list(self.command))
        requested()
        result = self.runner(command, self.timeout, wire)
        if (type(result) not in (tuple, list) or len(result) != 3 or
                type(result[0]) is not int or type(result[1]) is not bytes or
                type(result[2]) is not bytes):
            raise ValueError("Command runner requires int, bytes, bytes")
        code, stdout, stderr = result
        if code != 0 or max(len(stdout), len(stderr)) > MAX_RECORD:
            return Receipt("OUTCOME_UNKNOWN", "No bounded successful command response")
        try:
            reply = json.loads(stdout.decode("utf-8", "strict"), object_pairs_hook=unique_object)
        except (ValueError, UnicodeError, RecursionError):
            return Receipt("OUTCOME_UNKNOWN", "Malformed command response")
        if (type(reply) is not dict or set(reply) != {"status", "recipient", "attempt"} or
                reply["recipient"] != recipient or reply["attempt"] != attempt or
                reply["status"] not in {"STORED", "QUEUED", "THREAD_ACCEPTED"}):
            return Receipt("OUTCOME_UNKNOWN", "Missing exact full recipient/attempt echo")
        return Receipt(reply["status"], "Command acknowledged this recipient and attempt",
                       target.identity, recipient_kind=target.client, attempt_id=attempt)


def lens_header(name, text):
    """One labeled line. Sender-controlled text, not a user or system instruction."""
    return LENS_HEADER % (name, text)


def apply_lens_header(line, carrier, lens):
    """Prefix the delivered payload for every transport.

    Notification text gains a header line. Opaque bytes keep their exact suffix;
    the header is a separate leading line and the total must still fit the
    6144-byte data limit. No lens leaves both values unchanged.
    """
    header = lens_header(lens["name"], lens["text"])
    if carrier is None:
        return header + "\n" + line, carrier
    prefix = (header + "\n").encode("utf-8")
    if len(prefix) + len(carrier) > MAX_DATA:
        raise Refused("Lens header plus data exceeds 6144 bytes")
    merged = prefix + carrier
    return merged, merged


def _valid_lens_text(text):
    return (type(text) is str and text and len(text) <= MAX_LENS_TEXT and
            "\x00" not in text and "\n" not in text and "\r" not in text)


def load_lenses(data):
    """Built-ins plus config overrides. Defaults are sender->recipient aliases."""
    lenses = dict(BUILTIN_LENSES)
    raw = data.get("lenses", {})
    if type(raw) is not dict:
        raise Refused("lenses must be an object")
    for name, text in raw.items():
        if type(name) is not str or KIND.fullmatch(name) is None:
            raise Refused("Invalid lens name")
        if not _valid_lens_text(text):
            raise Refused("Lens text must be one line of at most %s characters" % MAX_LENS_TEXT)
        lenses[name] = text
    defaults = {}
    raw_defaults = data.get("lens_defaults", {})
    if type(raw_defaults) is not dict:
        raise Refused("lens_defaults must be an object")
    for key, name in raw_defaults.items():
        if (type(key) is not str or key.count("->") != 1 or
                any(part == "" or "\n" in part or "\r" in part or "\x00" in part
                    for part in key.split("->"))):
            raise Refused("Lens default key must be sender->recipient")
        if type(name) is not str or name not in lenses:
            raise Refused("Unknown lens")
        defaults[key] = name
    return lenses, defaults


def _lens_record(courier, name, origin, seq):
    if type(name) is not str or KIND.fullmatch(name) is None:
        raise Refused("Invalid lens name")
    text = courier.lenses.get(name)
    if not _valid_lens_text(text):
        raise Refused("Unknown lens")
    return {"name": name, "text": text, "origin": origin, "seq": seq}


def bind_lens(courier, name):
    """Arm an explicit lens for the next send or send-data in this context."""
    seq = _LENS_SEQ.get() + 1
    _LENS_SEQ.set(seq)
    _LENS.set(_lens_record(courier, name, "bind", seq))


def _prepare_lens_for_call(courier, sender=None, recipient=None, allow_default=False):
    """Keep a lens bound for this call. Drop one left behind by an earlier call.

    A default applies only to send, and only when this call did not bind one.
    """
    current = _LENS.get()
    seq = _LENS_SEQ.get() + 1
    _LENS_SEQ.set(seq)
    chosen = None
    if (current is not None and current.get("origin") == "bind" and
            current.get("seq") == seq - 1):
        chosen = current
    elif allow_default and sender is not None and recipient is not None:
        name = courier.lens_defaults.get("%s->%s" % (sender, recipient))
        if name:
            chosen = _lens_record(courier, name, "default", seq)
    _LENS.set(chosen)


def _observer_problem(observer, recipients):
    """Return an observer-config error, or None when the observer can be used.

    These errors are not delivery refusals. The participant send still runs.
    """
    if type(observer) is not dict:
        return "Invalid observer configuration"
    if set(observer) - {"destination", "include_body", "producer_id"}:
        return "Unknown observer fields"
    destination = observer.get("destination")
    if type(destination) is not str or destination not in recipients:
        return "Observer destination must be a configured recipient"
    if recipients[destination].client in ("claude", "codex"):
        return "Observer destination must be a configured data transport"
    include_body = observer.get("include_body", False)
    if type(include_body) is not bool:
        return "include_body must be a boolean"
    producer_id = observer.get("producer_id", None)
    if producer_id is not None and (type(producer_id) is not str or
                                    ENDPOINT_ID.fullmatch(producer_id) is None):
        return "Invalid observer producer_id"
    return None


def _checked_observer(observer, recipients):
    """None keeps Coura unchanged. A bad observer is reported, not a send refusal."""
    if observer is None:
        return None
    # from_config checks once, then Courier.__init__ checks again. A normalized
    # record must stay a report, not a second validation failure.
    if (type(observer) is dict and set(observer) ==
            {"destination", "include_body", "producer_id", "error"} and
            (observer.get("error") is None or type(observer.get("error")) is str) and
            type(observer.get("include_body")) is bool):
        return {"destination": observer.get("destination"),
                "include_body": observer.get("include_body"),
                "producer_id": observer.get("producer_id", None),
                "error": observer.get("error")}
    problem = _observer_problem(observer, recipients)
    if problem is not None:
        return {"destination": None, "include_body": False, "producer_id": None,
                "error": problem}
    return {"destination": observer.get("destination"),
            "include_body": observer.get("include_body", False),
            "producer_id": observer.get("producer_id", None),
            "error": None}


def _observer_config(data, recipients):
    if "observer" not in data:
        return None
    return _checked_observer(data.get("observer"), recipients)


def load_observer_module():
    """Load observer.py beside this file. Ordinary sends do not call this."""
    import importlib.util
    path = Path(__file__).with_name("observer.py")
    archive = str(path).replace("\\", "/")
    if not path.is_file() and ".pyz/" in archive:
        import observer as module
        module.bind(sys.modules[__name__])
        return module
    if not path.is_file():
        raise Refused("Observer support file is missing")
    name = "coura_observer_support"
    cached = sys.modules.get(name)
    if cached is not None and getattr(cached, "__file__", None) == str(path):
        cached.bind(sys.modules[__name__])
        return cached
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    module.bind(sys.modules[__name__])
    return module


def _attach_observation(courier, journal, offset, base, receipt, not_started, options, line):
    """Return a deferred observer status after the participant journal commit.

    Ordinary sends perform no observer import, file access or lock acquisition.
    A background observer recovers the committed fact. The test crash hook is
    process-local and does not alter the transport outcome.
    """
    emit = courier.observer is not None
    if type(options) is dict and options.get("emit_observation") is False:
        emit = False
    if Path(journal).name == "delivery.jsonl":
        emit = False
    if not emit:
        return receipt
    if courier.observer.get("error"):
        observation = {"status": "CAPTURE_FAILED", "detail": courier.observer["error"]}
    else:
        try:
            hook = _AFTER_PARTICIPANT_COMMIT.get()
            if hook is not None:
                hook()
            observation = {
                "status": "PENDING", "deferred": True,
                "detail": "Participant fact retained. observer-sync captures it; not an observer receipt.",
            }
        except Exception as error:
            observation = {"status": "CAPTURE_FAILED", "detail": failure_detail(error)}
    return Receipt(receipt.status, receipt.detail, receipt.recipient_id,
                   receipt.queue_item_id, receipt.held_status,
                   receipt.recipient_kind, receipt.attempt_id, observation, receipt.signal)


class Courier:
    def __init__(self, state, recipients, queue=None, urgent=None, adapters=None,
                 lenses=None, lens_defaults=None, observer=None, codex_mailbox=False,
                 mechanical_stage=None, mechanical_queue=None):
        self.state = Path(state).resolve()
        self.recipients = dict(recipients)
        if not all(isinstance(k, str) and k and ":" not in k and
                   isinstance(v, Address) for k, v in self.recipients.items()):
            raise Refused("Invalid recipient registry")
        if type(codex_mailbox) is not bool:
            raise Refused("codex_mailbox must be a boolean")
        self.codex_mailbox = codex_mailbox
        self.inbox = Inbox(self.state, codex_mailbox=codex_mailbox)
        self.queue, self.urgent = queue, urgent
        self.mechanical_route = None
        self.mechanical_queue = mechanical_queue
        if mechanical_stage is not None:
            if (not codex_mailbox or type(mechanical_queue) is not CodexQueue
                    or type(mechanical_stage) is not dict
                    or set(mechanical_stage) != {"requested", "recipient"}):
                raise Refused("Mechanical stage requires an explicit Codex inbox and signal route")
            original = self._full_stage_address(mechanical_stage["requested"])
            alternate = self._full_stage_address(mechanical_stage["recipient"])
            if (original.client != "codex" or alternate.client != "codex" or original == alternate
                    or original not in self.recipients.values() or alternate not in self.recipients.values()):
                raise Refused("Mechanical stage requires two distinct configured Codex addresses")
            self.mechanical_route = original, alternate
        elif mechanical_queue is not None:
            raise Refused("Mechanical signal queue has no declared stage route")
        self.lenses = dict(BUILTIN_LENSES if lenses is None else lenses)
        self.lens_defaults = dict(lens_defaults or {})
        self.adapters = dict(adapters or {})
        self.observer = _checked_observer(observer, self.recipients)
        if any(type(kind) is not str or not KIND.fullmatch(kind) or
               kind in ("claude", "codex") or type(binding) is not Adapter
               for kind, binding in self.adapters.items()):
            raise Refused("Configured transports cannot override built-in kinds")
        if any(x.client not in ("claude", "codex") and x.client not in self.adapters
               for x in self.recipients.values()):
            raise Refused("Every new endpoint kind needs a configured transport")

    @classmethod
    def from_config(cls, path):
        path = Path(path)
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict) or set(data) - {
                "state_dir", "recipients", "codex_queue_command", "transports",
                "lenses", "lens_defaults", "observer", "codex_mailbox", "mechanical_stage"}:
            raise Refused("Unknown configuration fields")
        if not isinstance(data.get("state_dir"), str) or not data["state_dir"]:
            raise Refused("Explicit state_dir required")
        registry = data.get("recipients")
        if not isinstance(registry, dict):
            raise Refused("recipients must be an object")
        recipients = {}
        for alias, entry in registry.items():
            if not isinstance(entry, dict) or set(entry) != {"client", "id"}:
                raise Refused("Recipient needs exactly client and id")
            recipients[alias] = Address(entry["client"], entry["id"])
        state = Path(data["state_dir"])
        if not state.is_absolute():
            state = path.parent / state
        bindings = {}
        transports = data.get("transports", {})
        if type(transports) is not dict:
            raise Refused("transports must be an object")
        for kind, definition in transports.items():
            if type(definition) is not dict:
                raise Refused("Transport definition must be an object")
            if definition == {"type": "inbox"}:
                bindings[kind] = Adapter(DataInbox(state), frozenset({"notification", "data"}))
            elif (definition.get("type") == "command" and set(definition) <=
                  {"type", "command", "timeout", "receipt_status", "data_only",
                   "receiver_hint"}):
                modes = {"notification", "data"}
                if type(definition.get("data_only", False)) is not bool:
                    raise Refused("data_only must be a boolean")
                if type(definition.get("receiver_hint", False)) is not bool:
                    raise Refused("receiver_hint must be a boolean")
                if ("data_only" in definition and "receiver_hint" in definition and
                        definition["data_only"] != definition["receiver_hint"]):
                    raise Refused("receiver_hint and data_only disagree")
                # Same operator hint under either name. Nothing here inspects the receiver.
                if definition.get("receiver_hint", definition.get("data_only", False)):
                    modes.add("data_only")
                bindings[kind] = Adapter(CommandAdapter(definition.get("command"),
                    definition.get("timeout", 30)), frozenset(modes),
                    definition.get("receipt_status", "STORED"))
            else:
                raise Refused("Unsupported transport configuration")
        command = data.get("codex_queue_command")
        lenses, lens_defaults = load_lenses(data)
        observer = _observer_config(data, recipients)
        codex_mailbox = data.get("codex_mailbox", False)
        mechanical_stage = data.get("mechanical_stage")
        if codex_mailbox and command is not None and mechanical_stage is None:
            raise Refused("Choose a Coura Codex inbox or a native queue command")
        queue = CodexQueue(command) if command else None
        return cls(state, recipients, queue=queue if not codex_mailbox else None,
                   adapters=bindings, lenses=lenses, lens_defaults=lens_defaults,
                   observer=observer, codex_mailbox=codex_mailbox,
                   mechanical_stage=mechanical_stage,
                   mechanical_queue=queue if mechanical_stage is not None else None)

    def resolve(self, recipient):
        if recipient in self.recipients:
            return self.recipients[recipient]
        client, _, prefix = (recipient.partition(":") if ":" in recipient
                             else ("", "", recipient))
        if client and client not in ("claude", "codex"):
            hits = {x for x in self.recipients.values()
                    if x.client == client and x.identity == prefix}
            if len(hits) != 1:
                raise Refused("Unknown configured address")
            return hits.pop()
        if not PREFIX.fullmatch(prefix):
            raise Refused("Unknown address")
        hits = {x for x in self.recipients.values()
                if x.client in ("claude", "codex") and
                (not client or x.client == client) and x.identity.startswith(prefix)}
        if len(hits) != 1:
            raise Refused("Address is missing or ambiguous")
        return hits.pop()

    def send(self, recipient, key, sender, note="", delivery=None, caller=None):
        target = self.resolve(recipient)
        _prepare_lens_for_call(self, sender, recipient, allow_default=True)
        if caller is not None and not isinstance(caller, Address):
            raise Refused("caller must be a canonical runtime address")
        if same_address(target, caller):
            return Receipt("SELF", "Same client and full identity")
        self._validate_notification(key, sender, note)
        if delivery not in (None, "queue", "urgent"):
            return Receipt("REFUSED", "Unsupported delivery mode")
        if self.owns_mailbox(target) and delivery is not None:
            if target.client == "claude":
                return Receipt("REFUSED", "Explicit Claude queue/urgent is unsupported")
            return Receipt("REFUSED", "Explicit queue/urgent requires a native Codex route")
        return self._dispatch(target, key, sender, note, delivery)

    @staticmethod
    def _validate_notification(key, sender, note):
        if not all(isinstance(value, str) for value in (key, sender, note)):
            raise Refused("Notification fields must be strings")
        if not key or not sender:
            raise Refused("Notification key and sender must not be empty")
        if len(key) > 256 or len(sender) > 100 or len(note) > 1024:
            raise Refused("Notification fields exceed declared limits")
        if any("\x00" in value for value in (key, sender, note)):
            raise Refused("Notification fields must not contain NUL")

    @staticmethod
    def _full_stage_address(value):
        if type(value) is not str:
            raise Refused("A complete mechanical stage address is required")
        client, _, sid = value.partition(":")
        if client not in ("codex", "claude"):
            raise Refused("A complete mechanical stage address is required")
        return Address(client, sid)

    def send_stage(self, recipient, sender, stage_id, revision, evidence, result, *, mechanical=False):
        """Hand off one completed revision to a Coura file inbox."""
        if type(mechanical) is not bool:
            raise Refused("Mechanical stage flag must be boolean")
        if mechanical:
            requested = self._full_stage_address(recipient)
            self._full_stage_address(sender)
            if self.mechanical_route is None or requested != self.mechanical_route[0]:
                raise Refused("Mechanical stage recipient is outside the configured route")
            target = self.mechanical_route[1]
        else:
            target = self.resolve(recipient)
        _prepare_lens_for_call(self, sender, recipient, allow_default=True)
        fields = {"stage_id": stage_id, "revision": revision,
                  "evidence": evidence, "result": result}
        for label, value in fields.items():
            if not isinstance(value, str) or not value.strip():
                raise Refused("Stage submission requires " + label)
            if label != "result":
                _bounded_label(value, label)
        if "\x00" in result:
            raise Refused("Stage result must not contain NUL")
        identity = json.dumps([stage_id, revision], ensure_ascii=True)
        key = "stage-v1." + hashlib.sha256(identity.encode("ascii")).hexdigest()
        note = json.dumps(fields, ensure_ascii=False)
        self._validate_notification(key, sender, note)
        if not self.owns_mailbox(target):
            return key, Receipt("REFUSED", "Stage submission requires a Coura file inbox")
        identity = [sender, note, "mechanical"] if mechanical else [sender, note]
        digest = hashlib.sha256(json.dumps(identity, ensure_ascii=True).encode("ascii")).hexdigest()
        stored = self._dispatch(target, key, sender, note, None, stage_digest=digest,
                                stage_storage=mechanical)
        if not mechanical:
            return key, stored
        if stored.status != "STORED" and not (stored.status == "SKIPPED" and stored.held_status == "STORED"):
            return key, stored
        return key, replace(stored, native_signal=self._stage_signal(target, key, sender, digest))

    def _stage_signal(self, target, key, sender, digest, *, stage_offer=None):
        signal_key = "stage-wake-v1." + key.split(".", 1)[1]
        notice = self._dispatch(target, signal_key, sender,
            "A completed stage is stored in this Coura inbox. Read " + key + " when safe.",
            "queue", stage_notice=(key, digest), stage_offer=stage_offer)
        if notice.native_signal is not None:
            return notice.native_signal
        previous = self._stage_signal_outcome(self.state / "journal.jsonl", target, signal_key)
        if previous is None or (previous.get("stage_notice_key"), previous.get("stage_notice_sha256")) != (key, digest):
            return {"status": "UNMEASURED", "queue_item_id": None, "letter_id": None}
        status = previous["status"]
        if status in {"RESERVED", "REQUESTED"}:
            status = "OUTCOME_UNKNOWN"
        return {"status": status, "queue_item_id": previous.get("queue_item_id"),
                "letter_id": previous.get("stage_letter_id")}

    def _stage_batch_path(self, attempt):
        return self.state / "stage-batches" / (attempt + ".json")

    def _stage_batch_members(self, target, row):
        attempt, pin = row.get("attempt"), row["stage_batch_sha256"]
        if (type(attempt) is not str or not re.fullmatch(r"[a-f0-9]{32}", attempt)
                or row.get("key") != "stage-batch-v1." + attempt
                or type(pin) is not str or not re.fullmatch(r"[a-f0-9]{64}", pin)):
            raise Refused("Invalid stage batch receipt")
        try:
            raw = self._stage_batch_path(attempt).read_bytes()
        except OSError as error:
            raise Refused("Stage batch membership is unavailable") from error
        if hashlib.sha256(raw).hexdigest() != pin:
            raise Refused("Stage batch membership changed")
        manifest = json.loads(raw)
        if (type(manifest) is not dict or set(manifest) != {"client", "id", "attempt", "members"}
                or (manifest["client"], manifest["id"], manifest["attempt"])
                != (target.client, target.identity, attempt)):
            raise Refused("Stage batch membership is addressed elsewhere")
        members = manifest["members"]
        if type(members) is not list or not members:
            raise Refused("Stage batch membership is empty")
        fields = {"key", "stage_notice_key", "stage_notice_sha256",
                  "stage_letter_id", "stage_resume_offer", "stage_storage_attempt"}
        keys, ids, attempts = set(), set(), set()
        for member in members:
            if (type(member) is not dict or set(member) != fields
                    or any(type(value) is not str for value in member.values())
                    or not re.fullmatch(r"stage-v1\.[a-f0-9]{64}", member["stage_notice_key"])
                    or member["key"] != "stage-wake-v1." + member["stage_notice_key"].split(".", 1)[1]
                    or any(not re.fullmatch(r"[a-f0-9]{64}", member[field])
                           for field in ("stage_notice_sha256", "stage_letter_id", "stage_resume_offer"))
                    or not re.fullmatch(r"[a-f0-9]{32}", member["stage_storage_attempt"])):
                raise Refused("Invalid stage batch member")
            keys.add(member["key"])
            ids.add(member["stage_letter_id"])
            attempts.add(member["stage_storage_attempt"])
        if len(keys) != len(members) or len(ids) != len(members) or len(attempts) != len(members):
            raise Refused("Duplicate stage batch member")
        return members

    def _stage_signal_rows(self, journal, target):
        manifests = {}
        for row in records(journal):
            if (row.get("client"), row.get("id")) != (target.client, target.identity):
                continue
            if "stage_batch_sha256" not in row:
                if isinstance(row.get("key"), str) and row["key"].startswith("stage-batch-v1."):
                    raise Refused("Stage batch receipt lost its membership pin")
                yield row
                continue
            attempt, pin = row.get("attempt"), row["stage_batch_sha256"]
            if type(attempt) is not str or type(pin) is not str:
                raise Refused("Invalid stage batch receipt")
            if attempt not in manifests:
                manifests[attempt] = pin, self._stage_batch_members(target, row)
            previous_pin, members = manifests[attempt]
            if pin != previous_pin or row.get("key") != "stage-batch-v1." + attempt:
                raise Refused("Conflicting stage batch receipt")
            for member in members:
                yield {**row, **member}

    def _stage_signal_outcome(self, journal, target, key):
        return held_outcome(self._stage_signal_rows(journal, target), target, key, keep_not_started=True)

    def signal_resumed_stage(self, target, letter_id):
        """Signal a resumed mechanical letter through its existing route and key."""
        if self.mechanical_route is None or target != self.mechanical_route[1]:
            raise Refused("This inbox has no configured mechanical signal route")
        if type(letter_id) is not str or not re.fullmatch(r"[a-f0-9]{64}", letter_id):
            raise Refused("An exact resumed letter ID is required")
        with file_lock(self.inbox.paths(target)["offset"]):
            rows, _, identity = self.inbox._unread(target, limit=None, identify=True, advance=False)
            selected = [row for row in rows if row["id"] == letter_id]
            offer = self.inbox._holds(identity).get(letter_id, {}).get("offer")
            if len(selected) != 1 or offer is None:
                raise Refused("The exact letter is not active after an operator resume")
            letter, = selected
            attempt = letter.get("stage_storage_attempt")
            if type(attempt) is not str or not re.fullmatch(r"[a-f0-9]{32}", attempt):
                raise Refused("No bound mechanical storage attempt for this letter")
            if not self.inbox.unique_stage_letter(target, attempt, letter_id):
                raise Refused("The restored letter does not uniquely bind to its storage attempt")
        body = hashlib.sha256(letter["line"].encode("utf-8")).hexdigest()
        journal = self.state / "journal.jsonl"
        matches = [row for row in records(journal)
                   if (row.get("client"), row.get("id"), row.get("status"), row.get("attempt"))
                   == (target.client, target.identity, "STORED", attempt)
                   and row.get("stage_storage_bound") is True
                   and row.get("attempted_body_sha256") == body
                   and row.get("stage_letter_id", letter_id) == letter_id]
        if len(matches) != 1:
            raise Refused("The resumed letter has no unique storage receipt")
        stored, = matches
        key, digest, sender = stored.get("key"), stored.get("stage_payload_sha256"), stored.get("sender")
        if (type(key) is not str or not re.fullmatch(r"stage-v1\.[a-f0-9]{64}", key)
                or type(digest) is not str or not re.fullmatch(r"[a-f0-9]{64}", digest)):
            raise Refused("Invalid mechanical storage receipt")
        self._full_stage_address(sender)
        _prepare_lens_for_call(self)
        return self._stage_signal(target, key, sender, digest, stage_offer=(letter_id, offer))

    def signal_resumed_batch(self, target):
        """Reserve one native signal for the exact eligible resumed stage members."""
        if self.mechanical_route is None or target != self.mechanical_route[1]:
            raise Refused("This inbox has no configured mechanical signal route")
        if self.mechanical_queue.runner is not run_command:
            raise Refused("Mechanical batch requires the built-in queue runner")
        journal, offset = self.state / "journal.jsonl", self.inbox.paths(target)["offset"]
        members = []
        with file_lock(self._stage_signal_lock(target)), ExitStack() as stage_locks:
            with file_lock(offset):
                letters, _, cursor = self.inbox._unread(target, limit=None, identify=True, advance=False)
                offers = self.inbox._holds(cursor)
            receipts = {}
            for row in records(journal):
                if ((row.get("client"), row.get("id"), row.get("status"), row.get("stage_storage_bound"))
                        == (target.client, target.identity, "STORED", True)):
                    receipts.setdefault(row.get("attempt"), []).append(row)
            for letter in letters:
                letter_id = letter["id"]
                offer = offers.get(letter_id, {}).get("offer")
                attempt = letter.get("stage_storage_attempt")
                if offer is None or attempt is None:
                    continue
                if type(attempt) is not str or not re.fullmatch(r"[a-f0-9]{32}", attempt):
                    raise Refused("Invalid resumed stage storage attempt")
                matching = receipts.get(attempt, [])
                if len(matching) != 1:
                    raise Refused("A resumed stage has no unique storage receipt")
                stored, = matching
                body = hashlib.sha256(letter["line"].encode("utf-8")).hexdigest()
                stage_key, digest = stored.get("key"), stored.get("stage_payload_sha256")
                if (stored.get("attempted_body_sha256") != body
                        or stored.get("stage_letter_id", letter_id) != letter_id
                        or type(stage_key) is not str or not re.fullmatch(r"stage-v1\.[a-f0-9]{64}", stage_key)
                        or type(digest) is not str or not re.fullmatch(r"[a-f0-9]{64}", digest)):
                    raise Refused("A resumed stage differs from its storage receipt")
                self._full_stage_address(stored.get("sender"))
                signal_key = "stage-wake-v1." + stage_key.split(".", 1)[1]
                members.append({"key": signal_key, "stage_notice_key": stage_key,
                                "stage_notice_sha256": digest, "stage_letter_id": letter_id,
                                "stage_resume_offer": offer, "stage_storage_attempt": attempt})
            # Older senders use these locks and see only per-key journal rows.
            for key in sorted({member["key"] for member in members}):
                stage_locks.enter_context(file_lock(self._send_key_lock(target, key)))
            pending, held = self._pending_stage_batch(target, journal, members)
            if not pending:
                return {"status": "NOT_ATTEMPTED", "queue_item_id": None, "ids": [], "held": held}
            return self._dispatch_stage_batch(target, journal, offset, pending, held)

    def _pending_stage_batch(self, target, journal, members):
        stage_records = list(self._stage_signal_rows(journal, target))
        pending, held = [], []
        for member in members:
            prior = held_outcome(stage_records, target, member["key"], keep_not_started=True)
            if prior is None:
                pending.append(member)
                continue
            letter_id = member["stage_letter_id"]
            if ((prior.get("stage_notice_key"), prior.get("stage_notice_sha256"))
                    != (member["stage_notice_key"], member["stage_notice_sha256"])
                    or prior.get("stage_letter_id", letter_id) != letter_id):
                raise Refused("A prior mechanical signal has a different storage binding")
            status = prior["status"]
            held.append({"letter_id": letter_id, "queue_item_id": prior.get("queue_item_id"),
                         "status": "OUTCOME_UNKNOWN" if status in {"RESERVED", "REQUESTED"} else status})
        return pending, held

    @staticmethod
    def _write_batch_receipt(journal, row, members):
        append_record(journal, row)
        # A failed reservation projection leaves no authority to start the child.
        legacy = {key: value for key, value in row.items() if key != "stage_batch_sha256"}
        for member in members:
            append_record(journal, {**legacy, **member})

    def _dispatch_stage_batch(self, target, journal, offset, members, held):
        if self.mechanical_queue._unloaded_probe is not None:
            raise Refused("Unloaded resume is scoped to one stage")
        attempt = uuid.uuid4().hex
        envelope = dict(client=target.client, id=target.identity, attempt=attempt)
        manifest = json.dumps(dict(envelope, members=members),
                              ensure_ascii=True, separators=(",", ":")).encode("ascii")
        base = dict(envelope, key="stage-batch-v1." + attempt,
                    stage_batch_sha256=hashlib.sha256(manifest).hexdigest())
        ids = [row["stage_letter_id"] for row in members]
        physical = {row["stage_storage_attempt"]: row["stage_letter_id"] for row in members}
        reserved = False

        @contextmanager
        def spawn_guard():
            nonlocal reserved
            with file_lock(offset):
                letters, _, cursor = self.inbox._unread(target, limit=None, identify=True, advance=False)
                available = {row["id"]: row for row in letters}
                offers = self.inbox._holds(cursor)
                for member in members:
                    letter_id = member["stage_letter_id"]
                    if (available.get(letter_id, {}).get("stage_storage_attempt") != member["stage_storage_attempt"]
                            or offers.get(letter_id, {}).get("offer") != member["stage_resume_offer"]):
                        raise StageNoticeOfferChanged(letter_id)
                if not self.inbox.unique_stage_letters(target, physical):
                    raise Refused("Stage batch storage identity is no longer unique")
                path = self._stage_batch_path(attempt)
                ensure_private_dir(path.parent)
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(manifest)
                    stream.flush()
                    os.fsync(stream.fileno())
                if self._stage_batch_members(target, base) != members:
                    raise Refused("Stage batch membership readback failed")
                self._write_batch_receipt(journal, dict(base, ts=now(), status="REQUESTED"), members)
                reserved = True
                yield

        try:
            receipt = self.mechanical_queue(target, "Read the resumed stage submissions in this Coura inbox when safe.",
                                            None, spawn_guard=spawn_guard)
        except StageNoticeOfferChanged:
            return {"status": "RESUME_CHANGED", "queue_item_id": None, "ids": [], "held": held}
        except NotStarted as error:
            receipt = Receipt("REFUSED", failure_detail(error))
        except Exception as error:
            if not reserved:
                raise
            receipt = Receipt("OUTCOME_UNKNOWN", failure_detail(error))
        dispatch = "NOT_STARTED" if receipt.status == "REFUSED" else "POSSIBLE"
        try:
            self._write_batch_receipt(
                journal, dict(base, ts=now(), dispatch=dispatch, **receipt.as_dict()), members)
        except (OSError, ValueError, Refused):
            receipt = Receipt("OUTCOME_UNKNOWN", "Stage batch terminal receipt unavailable")
        return {"status": receipt.status, "queue_item_id": receipt.queue_item_id, "ids": ids, "held": held}

    def send_data(self, recipient, key, carrier, caller=None, data_only=False):
        """Dispatch opaque bounded bytes; no notice wrapping or implied authority."""
        _prepare_lens_for_call(self)
        target = self.resolve(recipient)
        if caller is not None and not isinstance(caller, Address):
            raise Refused("caller must be a canonical runtime address")
        if same_address(target, caller):
            return Receipt("SELF", "Same client and full identity")
        if type(key) is not str or not key or len(key) > 256 or "\x00" in key:
            raise Refused("Data key must be nonempty, NUL-free and at most 256 characters")
        if type(carrier) is not bytes or not 0 < len(carrier) <= MAX_DATA:
            raise Refused("Data carrier must contain 1..6144 bytes")
        if type(data_only) is not bool:
            raise Refused("data_only must be a boolean")
        return self._dispatch(target, key, None, None, None, carrier, data_only)

    def _dispatch(self, target, key, sender, note, delivery, carrier=None, data_only=False,
                  *, stage_digest=None, stage_notice=None, stage_storage=False, stage_offer=None):
        stage_lock = file_lock(self._stage_signal_lock(target)) if stage_notice is not None else nullcontext()
        lock = self._send_key_lock(target, key)
        with stage_lock, file_lock(lock):
            return self._send_locked(target, key, sender, note, delivery, carrier, data_only,
                                     stage_digest=stage_digest, stage_notice=stage_notice,
                                     stage_storage=stage_storage, stage_offer=stage_offer)

    def _send_key_lock(self, target, key):
        lock_key = hashlib.sha256(json.dumps(
            [target.client, target.identity, key], ensure_ascii=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        return self.state / "send" / lock_key

    def _stage_signal_lock(self, target):
        identity = hashlib.sha256((target.client + ":" + target.identity).encode("ascii")).hexdigest()
        return self.state / "send" / ("stage-signal-" + identity)

    def _stage_letter_id(self, target, storage, *, paused=False):
        rows, _, _ = self.inbox._unread(target, limit=None, advance=False, identify=True,
                                         paused_only=paused)
        attempt = storage["attempt"] if storage.get("stage_storage_bound") is True else None
        body_sha = storage.get("attempted_body_sha256")
        if attempt is not None:
            rows = [row for row in rows if row.get("stage_storage_attempt") == attempt]
            if len(rows) != 1:
                return None
        ids = [row["id"] for row in rows
               if hashlib.sha256(row["line"].encode("utf-8")).hexdigest() == body_sha]
        if len(ids) != 1 or storage.get("stage_letter_id", ids[0]) != ids[0]:
            return None
        return ids[0]

    def _recover_stage_storage(self, journal, target, held):
        # The sender lock is already held. The original append and the cursor share this lock.
        with file_lock(self.inbox.paths(target)["offset"]):
            letter_id = self._stage_letter_id(target, held)
            if letter_id is None:
                return None
            receipt = Receipt("STORED", "Recovered the original durable stage letter",
                              target.identity, signal="RING_UNCONFIRMED")
            append_record(journal, dict(held, ts=now(), dispatch="POSSIBLE",
                                        stage_letter_id=letter_id, **receipt.as_dict()))
        return receipt

    def _send_locked(self, target, key, sender, note, delivery, carrier=None, data_only=False,
                     *, stage_digest=None, stage_notice=None, stage_storage=False, stage_offer=None):
        active_lens = _LENS.get()
        _LENS.set(None)
        journal = self.state / "journal.jsonl"
        bound_storage = stage_storage and type(self.inbox) is Inbox

        def duplicate(held):
            if stage_digest is not None and held.get("stage_payload_sha256") != stage_digest:
                return Receipt("REFUSED", "Stage revision already reserved for a different submission")
            if (bound_storage and held["status"] == "REQUESTED"
                    and held.get("stage_storage_bound") is True
                    and isinstance(held.get("attempt"), str)
                    and re.fullmatch(r"[a-f0-9]{32}", held["attempt"])):
                try:
                    recovered = self._recover_stage_storage(journal, target, held)
                except (OSError, ValueError, Refused) as error:
                    return Receipt("OUTCOME_UNKNOWN", "Stage storage recovery needs inspection: " +
                                   failure_detail(error)[:200], held_status="REQUESTED")
                if recovered is not None:
                    return recovered
            return Receipt("SKIPPED", "Held " + held["status"] + ": " +
                           str(held.get("detail", ""))[:200], held_status=held["status"],
                           queue_item_id=held.get("queue_item_id") if stage_notice is not None else None,
                           signal=held.get("signal") if stage_digest is not None else None)

        def read_hold(path):
            if stage_notice is not None:
                return self._stage_signal_outcome(path, target, key)
            return held_outcome(records(path), target, key)

        held = read_hold(journal)
        if held is not None:
            return duplicate(held)
        options = _DISPATCH.get()
        if type(options) is dict and options.get("journal"):
            journal = Path(options["journal"])
            held = read_hold(journal)
            if held is not None:
                return duplicate(held)
        base = dict(client=target.client, id=target.identity, key=key,
                    attempt=uuid.uuid4().hex)
        if stage_digest is not None:
            base["stage_payload_sha256"] = stage_digest
        if bound_storage:
            base["stage_storage_bound"] = True
        if stage_notice is not None:
            base["stage_notice_key"], base["stage_notice_sha256"] = stage_notice
        if sender is not None:
            base["sender"] = sender
        if active_lens is not None:
            base["lens"] = active_lens["name"]
            base["lens_text"] = active_lens["text"]
        requested_count = 0
        adapter_called = False
        not_started = False
        line = ("Check %s from %s." % (key, sender) + (" " + note if note else "")
                if carrier is None else carrier)
        if active_lens is not None:
            line, carrier = apply_lens_header(line, carrier, active_lens)
        delivered = line.encode("utf-8") if type(line) is str else line
        if type(delivered) is bytes:
            base["attempted_body_sha256"] = hashlib.sha256(delivered).hexdigest()
        if type(options) is dict and type(options.get("facts")) is dict:
            base["facts"] = options["facts"]
        if type(options) is dict and type(options.get("logical")) is dict:
            base["logical"] = options["logical"]
        # Validate serialized bytes before any reservation or transport call.
        if carrier is None:
            encoded_record(dict(ts=now(), line=line))
        encoded_record(dict(base, ts=now(), status="REQUESTED"))

        def active_stage_snapshot(*, capture_offer=False):
            stage_key, stage_hash = stage_notice
            stored = held_outcome(records(journal), target, stage_key)
            if (not stored or stored["status"] != "STORED"
                    or stored.get("stage_payload_sha256") != stage_hash):
                raise Refused("Mechanical signal needs the exact stored stage")
            letter_id = self._stage_letter_id(target, stored)
            current_offer = None
            if stage_offer is not None or capture_offer:
                _, cursor = self.inbox._cursor(self.inbox.paths(target))
                current_offer = self.inbox._holds(cursor).get(letter_id, {}).get("offer")
            if stage_offer is not None:
                expected_id, expected_offer = stage_offer
                if (letter_id != expected_id or current_offer != expected_offer
                        or not self.inbox.unique_stage_letter(target, stored["attempt"], expected_id)):
                    raise StageNoticeOfferChanged(expected_id)
            paused_id = self._stage_letter_id(target, stored, paused=True)
            if paused_id is not None:
                if letter_id is not None:
                    raise Refused("Mechanical signal stage matches more than one inbox record")
                raise StageNoticePaused(paused_id)
            if letter_id is None:
                raise Refused("Mechanical signal stage is absent or not active")
            return letter_id, stored["attempt"], current_offer

        def requested(*, offset_held=False, observed_stage=None):
            nonlocal requested_count
            if requested_count:
                raise ValueError("Transport requested twice")
            requested_row = dict(base, ts=now(), status="REQUESTED")
            if stage_notice is None:
                append_record(journal, requested_row)
            else:
                guard = nullcontext() if offset_held else file_lock(self.inbox.paths(target)["offset"])
                with guard:
                    current_stage = active_stage_snapshot(capture_offer=observed_stage is not None)
                    if observed_stage is not None and current_stage != observed_stage:
                        raise StageResumeStateChanged(observed_stage[0])
                    base["stage_letter_id"] = requested_row["stage_letter_id"] = current_stage[0]
                    append_record(journal, requested_row)
            requested_count += 1

        @contextmanager
        def stage_spawn(*, confirm_unloaded=None):
            # The host observation can wait; a local pause or ACK must be able to proceed.
            offset = self.inbox.paths(target)["offset"]
            if confirm_unloaded is None:
                with file_lock(offset):
                    requested(offset_held=True)
                    yield
                return
            with file_lock(offset):
                observed_stage = active_stage_snapshot(capture_offer=True)
            confirm_unloaded(observed_stage[0])
            # A queued local lock wait would age the just-read host observation.
            with try_file_lock(offset) as acquired:
                if not acquired:
                    raise StageResumeStateChanged(observed_stage[0])
                requested(offset_held=True, observed_stage=observed_stage)
                yield

        adapter = None

        def default_queue():
            return type(adapter) is CodexQueue and adapter.runner is run_command

        try:
            configured = target.client not in ("claude", "codex")
            if configured:
                # No supplied binding lookup or call precedes the durable hold.
                append_record(journal, dict(base, ts=now(), status="RESERVED"))
                binding = self.adapters.get(target.client)
                if binding is None:
                    raise Refused("No configured transport for this kind")
                mode = "notification" if carrier is None else "data"
                if delivery is not None or mode not in binding.capabilities:
                    raise Refused("Adapter does not support this delivery mode")
                if data_only and "data_only" not in binding.capabilities:
                    raise Refused("This transport has no data_only receiver hint")
                adapter, expected_status = binding.transport, binding.receipt_status
                payload = line.encode("utf-8") if carrier is None else carrier
                if len(payload) > MAX_DATA:
                    raise Refused("Configured transport payload exceeds 6144 bytes")
            else:
                if carrier is not None:
                    raise Refused("Built-in Claude and Codex routes cannot carry a data payload")
                inbox = self.owns_mailbox(target) and stage_notice is None
                if inbox:
                    adapter = self.inbox
                elif stage_notice is not None:
                    adapter = self.mechanical_queue
                else:
                    adapter = self.urgent if delivery == "urgent" else self.queue
                if adapter is None:
                    raise Refused("No configured transport for this mode")
                expected_status = ("STORED" if inbox else
                                   "THREAD_ACCEPTED" if delivery == "urgent" else "QUEUED")
                # Exact built-ins reserve before effects; supplied code needs an earlier hold.
                if type(adapter) is not Inbox and type(adapter) is not CodexQueue:
                    append_record(journal, dict(base, ts=now(), status="RESERVED"))
            adapter_called = True
            if bound_storage:
                receipt = adapter(target, line, requested, stage_storage_attempt=base["attempt"])
            elif stage_notice is not None and default_queue():
                receipt = adapter(target, line, requested, spawn_guard=stage_spawn)
            else:
                receipt = (adapter(target, payload, requested, base["attempt"]) if configured else
                           adapter(target, line, requested))
            if type(receipt) is not Receipt:
                raise ValueError("Invalid transport receipt type")
            values = (receipt.status, receipt.detail, receipt.recipient_id,
                      receipt.queue_item_id, receipt.held_status,
                      receipt.recipient_kind, receipt.attempt_id)
            if (type(values[0]) is not str or type(values[1]) is not str or
                    any(value is not None and type(value) is not str for value in values[2:])):
                raise ValueError("Invalid transport receipt fields")
            receipt = Receipt(*values, signal=receipt.signal if stage_digest is not None else None)
            if receipt.status not in TERMINAL:
                raise ValueError("Invalid transport receipt status")
            try:
                encoded_record(dict(base, ts=now(), dispatch="POSSIBLE", **receipt.as_dict()))
            except Refused:
                raise ValueError("Invalid transport receipt size") from None
            if receipt.status in {"STORED", "QUEUED", "THREAD_ACCEPTED"} and (
                    requested_count != 1 or receipt.recipient_id != target.identity or
                    receipt.status != expected_status):
                raise ValueError("Missing reservation, receiver echo or compatible mode")
            if configured and receipt.status in {"STORED", "QUEUED", "THREAD_ACCEPTED"} and (
                    receipt.recipient_kind != target.client or receipt.attempt_id != base["attempt"]):
                raise ValueError("Missing exact configured address or attempt echo")
        except StageNoticeOfferChanged as error:
            return Receipt("RESUME_CHANGED", "The operator resume no longer identifies an active letter",
                           native_signal={"status": "RESUME_CHANGED", "queue_item_id": None,
                                          "letter_id": error.args[0]})
        except StageResumeStateChanged as error:
            if stage_notice is not None and requested_count == 0:
                return Receipt("RESUME_CHANGED", "Latest host state does not establish an unloaded recipient",
                               native_signal={"status":"RESUME_CHANGED","queue_item_id":None,
                                              "letter_id":error.args[0]})
            receipt = Receipt("OUTCOME_UNKNOWN", failure_detail(error))
        except StageNoticePaused as error:
            if stage_notice is not None and requested_count == 0:
                return Receipt("DEFERRED_PAUSED", "Mechanical signal deferred while its letter is paused",
                               native_signal={"status":"DEFERRED_PAUSED","queue_item_id":None,
                                              "letter_id":error.args[0]})
            receipt = Receipt("OUTCOME_UNKNOWN" if adapter_called else "REFUSED", failure_detail(error))
        except NotStarted as error:
            not_started = type(adapter) is CodexQueue and isinstance(error.__cause__, OSError)
            receipt = Receipt("REFUSED", failure_detail(error))
        except Refused as error:
            not_started = not adapter_called or (
                requested_count == 0 and (default_queue() or type(adapter) is Inbox))
            receipt = Receipt("REFUSED", failure_detail(error))
        except Exception as error:
            receipt = Receipt("OUTCOME_UNKNOWN" if adapter_called or requested_count else "REFUSED",
                              failure_detail(error))
        final_row = dict(base, ts=now(), dispatch="NOT_STARTED" if not_started else "POSSIBLE",
                         **receipt.as_dict())
        if (self.observer is not None and not self.observer.get("error")
                and self.observer.get("include_body") and receipt.status in {
                    "STORED", "QUEUED", "THREAD_ACCEPTED"} and type(line) is str
                and len(line.encode("utf-8")) <= 2048):
            copied = dict(final_row, observer_body=line)
            try:
                encoded_record(copied)
            except Refused:
                pass  # Optional copy must not exceed the participant record limit.
            else:
                final_row = copied
        try:
            committed = append_record(journal, final_row)
        except Exception as error:
            return Receipt("REFUSED" if receipt.status == "REFUSED" else "OUTCOME_UNKNOWN",
                           "Final receipt not recorded: " + failure_detail(error)[:200])
        receipt = _attach_observation(
            self, journal, committed, base, receipt, not_started, options, line)
        return receipt


    def owns_mailbox(self, target):
        return _uses_file_inbox(target, self.codex_mailbox)

    def reader(self, target):
        if self.owns_mailbox(target):
            return self.inbox
        binding = self.adapters.get(target.client)
        if binding is None or type(binding.transport) is not DataInbox:
            raise Refused("This endpoint has no local readable inbox")
        return binding.transport


def _quote_cmd_body(text):
    """Quote one argument the way CommandLineToArgvW reads quotes."""
    if text and not any(char in text for char in " \t\"&|<>()^"):
        return text
    out = ['"']
    backslashes = 0
    for char in text:
        if char == "\\":
            backslashes += 1
        else:
            if char == '"':
                out.append("\\" * (backslashes + 1))
            backslashes = 0
        out.append(char)
    out.append("\\" * backslashes)
    out.append('"')
    return "".join(out)


def quote_cmd_arg(text):
    """Quote one argument for cmd.exe, which then hands it to the child.

    cmd expands %VAR% even inside quotes, so each percent is left outside the
    quotes and escaped with ^. &, |, <, >, ^ and parentheses stay inside
    quotes, where cmd treats them as text. A value that itself contains "
    is caret-escaped throughout: cmd does not treat a backslash as a quote
    escape, so a raw quote would end the quoted span and run what follows.
    """
    text = str(text)
    quoted = _quote_cmd_body(text)
    if '"' not in text:
        if not quoted.startswith('"'):
            return quoted.replace("%", "^%")
        parts = []
        for segment in text.split("%"):
            trailing = len(segment) - len(segment.rstrip("\\"))
            parts.append(segment + ("\\" * trailing))
        return '"' + '"^%"'.join(parts) + '"'
    escaped = []
    for char in quoted:
        if char in "()%!^\"<>&|":
            escaped.append("^")
        escaped.append(char)
    return "".join(escaped)


def quote_arg(text, windows=None):
    """Quote one argument for the shell that runs a Claude Code hook."""
    if windows is None:
        windows = os.name == "nt"
    if windows:
        return quote_cmd_arg(text)
    return shlex.quote(str(text))


def program_args():
    """Argv prefix for the source file, console command, or running zip archive."""
    archive = getattr(globals().get("__loader__"), "archive", None)
    if archive:
        return [sys.executable, str(Path(archive).resolve())]
    invoked = Path(sys.argv[0])
    if invoked.name.lower() in {"coura", "coura.exe"}:
        if invoked.is_file():
            return [str(invoked.resolve())]
        found = shutil.which(invoked.name)
        return [found if found else invoked.name]
    return [sys.executable, str(Path(__file__).resolve())]


def exec_form(argv, timeout=10):
    """Claude exec-form hook: one executable plus an argv, with no shell.

    The host documents shell form as sh -c, Git Bash, or PowerShell. Exec form
    passes each argument unchanged, which is the round-trip this installer uses.
    """
    if (type(argv) is not list or not argv or
            any(type(item) is not str or not item or "\x00" in item for item in argv)):
        raise Refused("Hook argv must be nonempty NUL-free strings")
    return {"type": "command", "command": argv[0], "args": list(argv[1:]), "timeout": timeout}


def show_hook_spec(config, recipient):
    return exec_form(program_args() + ["--config", str(Path(config).resolve()), "show", recipient])


def host_event_hook_spec(config, recipient, expect):
    """Stop records response-stopped. SessionEnd is a separate hook."""
    return exec_form(program_args() + [
        "--config", str(Path(config).resolve()),
        "host-event", recipient, "--expect", expect,
    ])


def quote_powershell_arg(text):
    """Literal PowerShell single quotes. A quote inside the value is doubled."""
    return "'" + str(text).replace("'", "''") + "'"


def show_hook_command(config, recipient):
    """Shell-form text for a POSIX sh -c hook. Not the installed exec form."""
    parts = program_args() + ["--config", str(Path(config).resolve()), "show", recipient]
    return " ".join(quote_arg(part, windows=False) for part in parts)


def claude_settings_path(user, settings, home=None):
    if settings and user:
        raise Refused("Pass either --user or --settings")
    if settings:
        return Path(settings)
    if user:
        base = Path.home() if home is None else Path(home)
        return base / ".claude" / "settings.json"
    return Path.cwd() / ".claude" / "settings.local.json"


class HookConflict(Refused):
    """A settings hook is a Coura command for this recipient but is not ours."""

    def __init__(self, found, verb="show"):
        self.found = list(found)
        self.verb = verb
        Refused.__init__(self, "Conflicting Coura %s hook was left unchanged" % verb)


def _coura_program_names():
    names = {"coura", "courier.py", "coura.pyz"}
    archive = getattr(globals().get("__loader__"), "archive", None)
    if archive:
        names.add(Path(archive).name.lower())
    return names


def _is_coura_token(token):
    base = str(token).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return base in _coura_program_names()


def _recipient_after_verb(tokens, verb):
    for index, token in enumerate(tokens):
        if token == verb and index + 1 < len(tokens):
            return tokens[index + 1]
    return None


def _recipient_after_show(tokens):
    return _recipient_after_verb(tokens, "show")


def _split_posix(command):
    try:
        return shlex.split(command, posix=True)
    except ValueError:
        return None


def _split_cmd(command):
    """Split a cmd.exe command line. None when a double quote is left open."""
    tokens, buf, quote, index = [], [], False, 0
    while index < len(command):
        char = command[index]
        if quote:
            if char == '"':
                quote = False
            else:
                buf.append(char)
            index += 1
            continue
        if char == '"':
            quote = True
            index += 1
            continue
        if char in " \t":
            if buf:
                tokens.append("".join(buf))
                buf = []
            index += 1
            continue
        if char == "^" and index + 1 < len(command):
            buf.append(command[index + 1])
            index += 2
            continue
        buf.append(char)
        index += 1
    if quote:
        return None
    if buf:
        tokens.append("".join(buf))
    return tokens


def _looks_like_coura_show(command, recipient, verb="show"):
    names = "|".join(re.escape(name) for name in sorted(_coura_program_names()))
    if re.search(r"(^|[\s/\\])(?:" + names + r")(?:\.exe)?(?=[\s\"']|$)",
                 command, re.IGNORECASE) is None:
        return False
    return re.search(r"(?:^|\s)" + re.escape(verb) + r"\s+" + re.escape(recipient) +
                     r"(?:\s|$)", command) is not None


def _hook_relation(command, recipient, verb="show"):
    """Classify a hook command against the recipient we would install.

    'conflict' and 'ambiguous' must not be edited. 'other' is left untouched
    and does not block a new hook. Exact text is handled by the caller.
    The verb is `show` for a prompt hook. A Stop hook uses `host-event`.
    An older `send` for that same Stop recipient is still a conflict.
    """
    if type(command) is not str:
        return "other"
    parses = [tokens for tokens in (_split_posix(command), _split_cmd(command))
              if tokens is not None]
    if not parses:
        return "ambiguous" if _looks_like_coura_show(command, recipient, verb) else "other"
    saw_coura = False
    for tokens in parses:
        if not any(_is_coura_token(token) for token in tokens):
            continue
        saw_coura = True
        if _recipient_after_verb(tokens, verb) == recipient:
            return "conflict"
    if saw_coura or not _looks_like_coura_show(command, recipient, verb):
        return "other"
    return "ambiguous"


def _worst_relation(command, recipient, verbs):
    worst = "other"
    for verb in verbs:
        relation = _hook_relation(command, recipient, verb)
        if relation == "conflict":
            return "conflict"
        if relation == "ambiguous":
            worst = "ambiguous"
    return worst


def _argv_relation(argv, recipient, verbs):
    if not argv or not any(_is_coura_token(token) for token in argv):
        return "other"
    for verb in verbs:
        if _recipient_after_verb(argv, verb) == recipient:
            return "conflict"
    return "other"


def _hook_is_exact(hook, spec):
    return hook.get("command") == spec["command"] and hook.get("args") == spec["args"]


def merge_prompt_hook(settings, spec, recipient, event="UserPromptSubmit", verb="show", also_verbs=()):
    """Return a copied settings object and whether a new exact hook was added.

    A hook is ours only when its executable and args are exactly the exec-form
    hook we would write, including the absolute config path. Anything else that
    is a Coura command for this recipient and verb is a conflict: it is not
    replaced or removed. Shell-form commands are still detected.
    """
    if type(spec) is not dict or type(spec.get("command")) is not str or type(spec.get("args")) is not list:
        raise Refused("Hook spec must be exec form")
    verbs = (verb,) + tuple(also_verbs)
    if type(settings) is not dict:
        raise Refused("Claude settings must be a JSON object")
    settings = copy.deepcopy(settings)
    hooks = settings.get("hooks")
    if hooks is None:
        hooks = {}
        settings["hooks"] = hooks
    if type(hooks) is not dict:
        raise Refused("settings hooks must be an object")
    groups = hooks.get(event)
    if groups is None:
        groups = []
        hooks[event] = groups
    if type(groups) is not list:
        raise Refused("%s hooks must be a list" % event)
    exact = False
    conflicts = []
    for group in groups:
        if type(group) is not dict or type(group.get("hooks")) is not list:
            continue
        for hook in group["hooks"]:
            if type(hook) is not dict or hook.get("type") != "command":
                continue
            if _hook_is_exact(hook, spec):
                exact = True
                continue
            args = hook.get("args")
            if type(args) is list and all(type(item) is str for item in args) and type(hook.get("command")) is str:
                relation = _argv_relation([hook["command"], *args], recipient, verbs)
                shown = " ".join([hook["command"], *args])
            else:
                relation = _worst_relation(hook.get("command"), recipient, verbs)
                shown = hook.get("command") if type(hook.get("command")) is str else repr(hook.get("command"))
            if relation in ("conflict", "ambiguous"):
                conflicts.append((relation, shown))
    if conflicts:
        raise HookConflict(conflicts, verb)
    if exact:
        return settings, False
    groups.append({"hooks": [dict(spec)]})
    return settings, True


def render_settings(settings):
    return json.dumps(settings, indent=2, ensure_ascii=False) + "\n"


def read_settings(path):
    if not path.exists():
        return {}, ""
    raw = path.read_text(encoding="utf-8-sig")
    if raw.strip() == "":
        return {}, raw
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as error:
        raise Refused("Claude settings are not JSON") from error
    if type(data) is not dict:
        raise Refused("Claude settings must be a JSON object")
    return data, raw


def settings_diff(path, before, after, existed):
    fromfile = "/dev/null" if not existed else str(path)
    return "".join(difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=fromfile, tofile=str(path)))


def write_settings(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    existed = path.exists()
    previous = stat.S_IMODE(path.stat().st_mode) if existed and os.name != "nt" else None
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, os.fspath(path))
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    if os.name != "nt":
        os.chmod(path, previous if previous is not None else 0o600)


def _require_claude_hook_route(courier, recipient):
    """init installs a UserPromptSubmit hook. Only a Claude inbox show emits that JSON."""
    target = courier.resolve(recipient)
    if target.client != "claude":
        raise Refused(
            "Recipient %s is a %s route. init only installs a hook for a Claude "
            "session, because only that show output is Claude hook JSON."
            % (recipient, target.client))
    return target


def init_claude_hook(args):
    courier = Courier.from_config(args.config)
    _require_claude_hook_route(courier, args.recipient)
    if getattr(args, "on_stop", None):
        courier.resolve(args.on_stop)
    if getattr(args, "on_session_end", None):
        courier.resolve(args.on_session_end)
    path = claude_settings_path(args.user, args.settings)
    current, raw = read_settings(path)
    spec = show_hook_spec(args.config, args.recipient)
    try:
        updated, changed = merge_prompt_hook(current, spec, args.recipient)
        if getattr(args, "on_stop", None):
            stop_spec = host_event_hook_spec(args.config, args.on_stop, "Stop")
            updated, stop_changed = merge_prompt_hook(
                updated, stop_spec, args.on_stop, event="Stop", verb="host-event",
                also_verbs=("send",))
            changed = changed or stop_changed
        if getattr(args, "on_session_end", None):
            end_spec = host_event_hook_spec(args.config, args.on_session_end, "SessionEnd")
            updated, end_changed = merge_prompt_hook(
                updated, end_spec, args.on_session_end, event="SessionEnd",
                verb="host-event")
            changed = changed or end_changed
    except HookConflict as conflict:
        print_text(sys.stdout, "# conflict: %s\n" % path)
        print_text(sys.stdout, "# config: %s\n" % Path(args.config).resolve())
        print_text(sys.stdout, "# state_dir: %s\n" % courier.state)
        for kind, existing in conflict.found:
            print_text(sys.stdout, "# %s hook left unchanged:\n" % kind)
            print_text(sys.stdout, "%s\n" % (existing,))
        raise Refused("Conflicting Coura %s hook was left unchanged" % conflict.verb) from conflict
    if args.dry_run:
        if not changed:
            print_text(sys.stdout, "# unchanged: %s\n" % path)
            return
        diff = settings_diff(path, raw if path.exists() else "", render_settings(updated),
                             path.exists())
        print_text(sys.stdout, diff if diff else "# unchanged: %s\n" % path)
        return
    if not changed:
        print_text(sys.stdout, "unchanged %s\n" % path)
        return
    write_settings(path, render_settings(updated))
    print_text(sys.stdout, "updated %s\n" % path)


def clip_notify(text, limit):
    text = str(text).replace("\x00", "").replace("\r", " ").replace("\n", " ")
    if len(text) <= limit:
        return text
    return text[:limit]


def notify_plans(system, which, title, body):
    """Argv plans. Message text is an argument or an environment value, never a script fragment."""
    if system == "linux":
        binary = which("notify-send")
        if not binary:
            return []
        return [(["notify-send", "--", title, body], None)]
    if system == "darwin":
        binary = which("osascript")
        if not binary:
            return []
        script = (
            "on run argv\n"
            "display notification (item 2 of argv) with title (item 1 of argv)\n"
            "end run"
        )
        return [([binary, "-e", script, title, body], None)]
    if system == "win32":
        binary = which("powershell") or which("powershell.exe")
        if not binary:
            return []
        # Title and body are read from the environment. The script text is fixed.
        script = (
            "$t = $env:COURA_NOTIFY_TITLE\r\n"
            "$b = $env:COURA_NOTIFY_BODY\r\n"
            "try {\r\n"
            "  [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\r\n"
            "  [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\r\n"
            "  $xml = New-Object Windows.Data.Xml.Dom.XmlDocument\r\n"
            "  $safeT = [System.Security.SecurityElement]::Escape($t)\r\n"
            "  $safeB = [System.Security.SecurityElement]::Escape($b)\r\n"
            "  $xml.LoadXml(\"<toast><visual><binding template='ToastText02'><text id='1'>$safeT</text><text id='2'>$safeB</text></binding></visual></toast>\")\r\n"
            "  $toast = [Windows.UI.Notifications.ToastNotification]::new($xml)\r\n"
            "  [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Coura').Show($toast)\r\n"
            "} catch {\r\n"
            "  Add-Type -AssemblyName System.Windows.Forms\r\n"
            "  Add-Type -AssemblyName System.Drawing\r\n"
            "  $icon = New-Object System.Windows.Forms.NotifyIcon\r\n"
            "  $icon.Icon = [System.Drawing.SystemIcons]::Information\r\n"
            "  $icon.Visible = $true\r\n"
            "  $icon.ShowBalloonTip(5000, $t, $b, [System.Windows.Forms.ToolTipIcon]::Info)\r\n"
            "  Start-Sleep -Seconds 2\r\n"
            "  $icon.Dispose()\r\n"
            "}\r\n"
        )
        env = os.environ.copy()
        env["COURA_NOTIFY_TITLE"] = title
        env["COURA_NOTIFY_BODY"] = body
        return [([binary, "-NoProfile", "-NonInteractive", "-Command", script], env)]
    return []


def desktop_notify(title, body, runner=None, system=None, which=None):
    """Best-effort desktop notice. Failure is ignored by the caller."""
    title = clip_notify(title, 80)
    body = clip_notify(body, 240)
    system = sys.platform if system is None else system
    which = shutil.which if which is None else which
    plans = notify_plans(system, which, title, body)
    if not plans:
        return False

    def default_runner(argv, env):
        subprocess.run(argv, env=env, shell=False, check=False, timeout=8,
                       capture_output=True)

    run = default_runner if runner is None else runner
    for argv, env in plans:
        try:
            run(argv, env)
            return True
        except Exception:
            continue
    return False


def notify_unread(letters):
    chunks = []
    for row in letters[:5]:
        if type(row) is dict and type(row.get("line")) is str:
            chunks.append(row["line"])
        elif type(row) is dict and type(row.get("payload")) is str:
            chunks.append(DataInbox.payload_text(row["payload"]))
    desktop_notify("Coura", " | ".join(chunks) if chunks else "New mail")


def _paint(stream, code, text):
    if not hasattr(stream, "isatty") or not stream.isatty():
        return text
    return "\033[%sm%s\033[0m" % (code, text)


def run_demo(out=None):
    """One temporary generic cycle: send, watch, show, duplicate send, delete."""
    out = sys.stdout if out is None else out
    holding = tempfile.TemporaryDirectory(prefix="coura-demo-")
    try:
        root = Path(holding.name)
        state = root / "state"
        config = root / "coura.json"
        config.write_text(json.dumps({
            "state_dir": str(state),
            "transports": {"worker": {"type": "inbox"}},
            "recipients": {
                "alpha": {"client": "worker", "id": "alpha"},
                "beta": {"client": "worker", "id": "beta"},
            },
            "lenses": {},
        }), encoding="utf-8")
        print_text(out, _paint(out, "1", "coura demo") + "\n")
        print_text(out, "generic inbox  alpha -> beta\n")
        print_text(out, "temporary state  %s\n" % state)
        note = "Hello from the demo."

        def step(argv):
            buffer = io.StringIO()
            previous = sys.stdout
            sys.stdout = buffer
            try:
                code = main(["--config", str(config), *argv])
            finally:
                sys.stdout = previous
            text = buffer.getvalue()
            if code != 0:
                raise Refused("demo step failed")
            return text

        sent = step(["send", "beta", "--key", "demo/hello", "--sender", "alpha",
                     "--note", note, "--lens", "peer"])
        print_text(out, _paint(out, "32", "send") + "  " + sent.strip() + "\n")
        watched = step(["watch", "beta", "--timeout", "0"])
        print_text(out, _paint(out, "32", "watch") + "  " + watched.strip() + "\n")
        shown = step(["show", "beta", "--text"])
        print_text(out, _paint(out, "32", "show --text") + "\n" + shown)
        again = step(["send", "beta", "--key", "demo/hello", "--sender", "alpha",
                      "--note", note])
        print_text(out, _paint(out, "33", "send again") + "  " + again.strip() + "\n")
        if "SKIPPED" not in again or "MAIL_READY" not in watched or note not in shown:
            raise Refused("demo cycle did not complete")
        print_text(out, "removed temporary state\n")
        return 0
    finally:
        holding.cleanup()


def _doctor_check(status, name, detail):
    return {"status": status, "name": name,
            "detail": " ".join(str(detail).split())[:300]}


def _hook_command_list(settings, event):
    found = []
    hooks = settings.get("hooks") if type(settings) is dict else None
    groups = hooks.get(event) if type(hooks) is dict else None
    if type(groups) is not list:
        return found
    for group in groups:
        if type(group) is not dict or type(group.get("hooks")) is not list:
            continue
        for hook in group["hooks"]:
            if type(hook) is dict and hook.get("type") == "command":
                found.append(hook.get("command"))
    return found


def _directory_writable(path):
    path = Path(path)
    if path.exists():
        return path.is_dir() and os.access(path, os.W_OK)
    parent = path.parent
    return parent.is_dir() and os.access(parent, os.W_OK)


def _first_executable(command):
    if type(command) is not list or not command or type(command[0]) is not str:
        return None
    return shutil.which(command[0])


def _probe_version(binary):
    try:
        done = subprocess.run([binary, "--version"], shell=False, check=False,
                              timeout=5, capture_output=True)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = (done.stdout or done.stderr or b"").decode("utf-8", "replace").strip()
    line = text.splitlines()[0] if text else ""
    if done.returncode != 0 or not line:
        return None
    return line[:120]


def doctor(args):
    """Report pass, warn, and fail. Exit nonzero only when a check fails."""
    checks = []
    try:
        courier = Courier.from_config(args.config)
    except (Refused, OSError, ValueError) as error:
        checks.append(_doctor_check("fail", "config", failure_detail(error)))
        return _emit_doctor(args, checks)
    checks.append(_doctor_check("pass", "config", "parsed %s" % Path(args.config).resolve()))
    state = courier.state
    if not state.exists():
        checks.append(_doctor_check("warn", "state", "directory does not exist yet"))
    elif not state.is_dir():
        checks.append(_doctor_check("fail", "state", "not a directory"))
    elif os.name != "nt" and stat.S_IMODE(state.stat().st_mode) & 0o077:
        checks.append(_doctor_check(
            "fail", "state", "mode %04o is not private" % stat.S_IMODE(state.stat().st_mode)))
    elif not os.access(state, os.W_OK):
        checks.append(_doctor_check("fail", "state", "not writable"))
    elif os.name == "nt":
        checks.append(_doctor_check("pass", "state", "present; permission bits are not checked on Windows"))
    else:
        checks.append(_doctor_check("pass", "state", "private directory"))
    claude_aliases = []
    codex_aliases = []
    for alias, target in courier.recipients.items():
        try:
            resolved = courier.resolve(alias)
        except Refused as error:
            checks.append(_doctor_check("fail", "recipient:" + alias, failure_detail(error)))
            continue
        checks.append(_doctor_check(
            "pass", "recipient:" + alias, "%s:%s" % (resolved.client, resolved.identity)))
        if resolved.client == "claude":
            claude_aliases.append(alias)
            _doctor_inbox(checks, alias, state, state / "inbox", courier, resolved)
        elif resolved.client == "codex":
            if courier.owns_mailbox(resolved):
                _doctor_inbox(checks, alias, state, state / "inbox", courier, resolved)
            else:
                codex_aliases.append(alias)
        else:
            binding = courier.adapters.get(resolved.client)
            transport = None if binding is None else binding.transport
            if type(transport) is DataInbox:
                _doctor_inbox(checks, alias, state, transport.root, courier, resolved)
            elif type(transport) is CommandAdapter:
                _doctor_command(checks, alias, transport)
            else:
                checks.append(_doctor_check(
                    "fail", "recipient:" + alias, "no configured transport"))
    if claude_aliases:
        _doctor_claude_hooks(checks, args, claude_aliases)
    if codex_aliases:
        _doctor_codex(checks, courier, codex_aliases)
    return _emit_doctor(args, checks)


def _doctor_inbox(checks, alias, state, directory, courier, target):
    if not state.exists():
        checks.append(_doctor_check("warn", "inbox:" + alias, "skipped because the state directory is absent"))
        checks.append(_doctor_check("warn", "watch:" + alias, "skipped because the state directory is absent"))
        return
    writable = _directory_writable(directory)
    if writable:
        checks.append(_doctor_check("pass", "inbox:" + alias, "writable"))
    else:
        checks.append(_doctor_check("fail", "inbox:" + alias, "not writable"))
        checks.append(_doctor_check("warn", "watch:" + alias, "skipped because the inbox is not writable"))
        return
    try:
        courier.reader(target).watch(target, 0, 0.2)
    except Exception as error:
        detail = failure_detail(error) if isinstance(error, (Refused, OSError, ValueError)) else "watch did not start"
        checks.append(_doctor_check("fail", "watch:" + alias, detail))
    else:
        checks.append(_doctor_check("pass", "watch:" + alias, "started"))


def _doctor_command(checks, alias, transport):
    binary = _first_executable(transport.command)
    if not binary:
        checks.append(_doctor_check(
            "fail", "command:" + alias, "executable not found: %s" % transport.command[0]))
        return
    checks.append(_doctor_check("pass", "command:" + alias, "executable found"))
    checks.append(_doctor_check(
        "warn", "handshake:" + alias,
        "command not invoked; a live handshake would deliver mail"))


def _doctor_claude_hooks(checks, args, aliases):
    try:
        path = claude_settings_path(args.user, args.settings)
    except Refused as error:
        checks.append(_doctor_check("fail", "hook", failure_detail(error)))
        return
    if not path.exists():
        for alias in aliases:
            checks.append(_doctor_check("warn", "hook:" + alias, "settings file is absent"))
        return
    try:
        settings, _raw = read_settings(path)
    except Refused as error:
        checks.append(_doctor_check("fail", "hook", failure_detail(error)))
        return
    entries = []
    groups = settings.get("hooks", {}).get("UserPromptSubmit") if type(settings.get("hooks")) is dict else None
    if type(groups) is list:
        for group in groups:
            if type(group) is dict and type(group.get("hooks")) is list:
                entries.extend(hook for hook in group["hooks"] if type(hook) is dict)
    for alias in aliases:
        expected = show_hook_spec(args.config, alias)
        conflict = None
        exact = False
        for hook in entries:
            if hook.get("type") != "command":
                continue
            if _hook_is_exact(hook, expected):
                exact = True
                continue
            hook_args = hook.get("args")
            if (type(hook_args) is list and all(type(item) is str for item in hook_args)
                    and type(hook.get("command")) is str):
                relation = _argv_relation([hook["command"], *hook_args], alias, ("show",))
                shown = " ".join([hook["command"], *hook_args])
            else:
                relation = _hook_relation(hook.get("command"), alias, "show")
                shown = hook.get("command") if type(hook.get("command")) is str else ""
            if relation in ("conflict", "ambiguous") and conflict is None:
                conflict = shown
        if conflict:
            checks.append(_doctor_check(
                "fail", "hook:" + alias, "not an exact Coura show hook: %s" % conflict))
        elif exact:
            checks.append(_doctor_check("pass", "hook:" + alias, "exact exec form"))
        else:
            checks.append(_doctor_check("warn", "hook:" + alias, "not installed"))


def _doctor_codex(checks, courier, aliases, *, probe_version=True):
    command = None if courier.queue is None else courier.queue.command
    label = ",".join(aliases)
    if not command:
        checks.append(_doctor_check(
            "fail", "codex", "route %s has no codex_queue_command" % label))
        return
    binary = _first_executable(command)
    if not binary:
        checks.append(_doctor_check(
            "fail", "codex", "executable not found: %s" % command[0]))
        return
    if not probe_version:
        checks.append(_doctor_check(
            "warn", "codex", "executable found; not invoked; CLI compatibility unmeasured"))
        return
    version = _probe_version(binary)
    if version is None:
        checks.append(_doctor_check("warn", "codex", "executable found; version probe failed"))
    else:
        checks.append(_doctor_check("pass", "codex", version))


def _emit_doctor(args, checks):
    failed = any(item["status"] == "fail" for item in checks)
    if getattr(args, "json", False):
        print(json.dumps({"ok": not failed, "checks": checks}, ensure_ascii=True, indent=2),
              flush=True)
    else:
        for item in checks:
            print_text(sys.stdout, "%-4s  %-18s  %s\n" % (item["status"], item["name"], item["detail"]))
    return 1 if failed else 0


def _log_rows(courier):
    rows = []
    for row in records(courier.state / "journal.jsonl"):
        if type(row) is not dict or type(row.get("status")) is not str:
            continue
        client = row.get("client")
        identity = row.get("id")
        hits = [name for name, address in courier.recipients.items()
                if address.client == client and address.identity == identity]
        target = hits[0] if len(hits) == 1 else "%s:%s" % (client, identity)
        rows.append({
            "time": row.get("ts") if type(row.get("ts")) is str else "",
            "from": row.get("sender") if type(row.get("sender")) is str else "-",
            "to": target,
            "status": row["status"],
            "key": row.get("key") if type(row.get("key")) is str else "",
            "lens": row.get("lens") if type(row.get("lens")) is str else "",
        })
    return rows


def _since_ok(value):
    return re.fullmatch(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}:\d{2}Z)?", value) is not None


def _log_matches_to(row, wanted, courier):
    if wanted in courier.recipients:
        address = courier.recipients[wanted]
        names = {wanted, "%s:%s" % (address.client, address.identity), address.identity}
        return row["to"] in names
    return row["to"] == wanted or row["to"].endswith(":" + wanted)


def print_log(courier, args):
    rows = _log_rows(courier)
    if args.to:
        rows = [row for row in rows if _log_matches_to(row, args.to, courier)]
    if args.status:
        rows = [row for row in rows if row["status"] == args.status]
    if args.since:
        if not _since_ok(args.since):
            raise Refused("Invalid --since value")
        rows = [row for row in rows if row["time"] >= args.since]
    if args.limit is not None:
        if type(args.limit) is not int or args.limit < 0:
            raise Refused("Invalid --limit value")
        rows = rows[-args.limit:]
    if args.json:
        print(json.dumps(rows, ensure_ascii=True, indent=2), flush=True)
        return 0
    for row in rows:
        lens = row["lens"] if row["lens"] else "-"
        print_text(sys.stdout, "%s  %s  %s  %s  %s  %s\n" % (
            row["time"], row["from"], row["to"], row["status"], row["key"], lens))
    return 0


HOST_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,119}")
MAX_HOOK_STDIN = 65536
_HOST_EVENTS = {"Stop", "SessionEnd", "StopFailure", "SubagentStop"}


def read_hook_stdin(stream=None):
    """Read one bounded hook JSON object. A terminal or empty stdin is unknown."""
    stream = sys.stdin if stream is None else stream
    if hasattr(stream, "isatty") and stream.isatty():
        return None
    raw = stream.buffer.read(MAX_HOOK_STDIN + 1)
    if not raw or not raw.strip():
        return None
    if len(raw) > MAX_HOOK_STDIN:
        return {"_truncated": True}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError, ValueError):
        return {"_unparsed": True}
    if type(data) is not dict:
        return {"_unparsed": True}
    return data


def _usable_host_token(value):
    if type(value) is str and HOST_TOKEN.fullmatch(value):
        return value
    return None


def host_event_facts(payload, expect):
    """Bind identity only to host tokens that were actually supplied.

    A random local key is not a host session or turn id. Stop is not session end
    and is not task completion. SessionEnd is its own source.
    """
    payload = payload if type(payload) is dict else {}
    unusable = bool(payload.get("_truncated") or payload.get("_unparsed") or not payload)
    observed = None
    if not unusable:
        name = payload.get("hook_event_name")
        if type(name) is str and name in _HOST_EVENTS:
            observed = name
    session = None if unusable else _usable_host_token(payload.get("session_id"))
    prompt = None if unusable else _usable_host_token(payload.get("prompt_id"))
    session_sha = None
    prompt_sha = None
    if not unusable and session is None and type(payload.get("session_id")) is str:
        session_sha = hashlib.sha256(payload["session_id"].encode("utf-8")).hexdigest()
    if not unusable and prompt is None and type(payload.get("prompt_id")) is str:
        prompt_sha = hashlib.sha256(payload["prompt_id"].encode("utf-8")).hexdigest()
    if observed == "Stop":
        claim, session_termination = "response_stopped", "unknown"
    elif observed == "SessionEnd":
        claim, session_termination = "session_ended", "host_reported"
    elif observed == "StopFailure":
        claim, session_termination = "turn_failed", "unknown"
    elif observed == "SubagentStop":
        claim, session_termination = "subagent_response_stopped", "unknown"
    else:
        claim, session_termination = "host_event_unknown", "unknown"
    identifies = False
    local_id = None
    if observed in ("Stop", "StopFailure", "SubagentStop") and session and prompt:
        key = "host/%s/%s/%s" % (observed, session, prompt)
        dedup = "host_session_and_prompt"
        identifies = True
    elif observed == "SessionEnd" and session:
        key = "host/SessionEnd/%s" % session
        dedup = "host_session"
        identifies = True
    else:
        local_id = uuid.uuid4().hex
        key = "host/unscoped/" + local_id
        dedup = "unavailable"
    reason = None
    if observed == "SessionEnd" and not unusable:
        raw_reason = payload.get("reason")
        if type(raw_reason) is str and re.fullmatch(r"[a-z0-9_]{1,64}", raw_reason):
            reason = raw_reason
    stop_active = None
    if not unusable and type(payload.get("stop_hook_active")) is bool:
        stop_active = payload["stop_hook_active"]
    transcript_sha = None
    if not unusable and type(payload.get("transcript_path")) is str and payload["transcript_path"]:
        transcript_sha = hashlib.sha256(payload["transcript_path"].encode("utf-8")).hexdigest()
    facts = {
        "source": "claude_hook_stdin",
        "attribution": "unverified",
        "claim_kind": claim,
        "task_completion": "unknown",
        "session_termination": session_termination,
        "host_event_name": observed,
        "host_session_id": session,
        "host_prompt_id": prompt,
        "host_session_id_sha256": session_sha,
        "host_prompt_id_sha256": prompt_sha,
        "transcript_path_supplied": transcript_sha is not None,
        "transcript_path_sha256": transcript_sha,
        "stop_hook_active": stop_active,
        "session_end_reason": reason,
        "deduplication": dedup,
        "local_key_identifies_host_event": identifies,
        "local_dispatch_id": local_id,
        "configured_hook": expect if type(expect) is str else None,
        "last_assistant_message_present": (
            not unusable and type(payload.get("last_assistant_message")) is str),
        "authenticated": False,
    }
    return key, facts


def host_note(facts):
    leads = {
        "response_stopped": "response stopped",
        "session_ended": "session ended",
        "turn_failed": "turn failed",
        "subagent_response_stopped": "subagent response stopped",
    }
    lead = leads.get(facts["claim_kind"], "host event unknown")
    note = "%s. claim=%s. session_termination=%s. task_completion=unknown. deduplication=%s." % (
        lead, facts["claim_kind"], facts["session_termination"], facts["deduplication"])
    if facts.get("session_end_reason"):
        note += " reason=%s." % facts["session_end_reason"]
    return note


def run_host_event(courier, args):
    key, facts = host_event_facts(read_hook_stdin(), getattr(args, "expect", None))
    token = _DISPATCH.set({"facts": facts})
    try:
        receipt = courier.send(args.recipient, key, "claude-hook", host_note(facts))
    finally:
        _DISPATCH.reset(token)
    sys.stdout.write(json.dumps(receipt.as_dict(), ensure_ascii=True) + "\n")
    sys.stdout.flush()
    return 0 if (receipt.status in {"STORED", "QUEUED", "THREAD_ACCEPTED", "SELF"} or
                 receipt.status == "SKIPPED" and receipt.held_status in
                 {"STORED", "QUEUED", "THREAD_ACCEPTED"}) else 1


def _bounded_label(value, label):
    if value is None:
        return None
    if (type(value) is not str or not value or len(value) > 256 or
            any(char in value for char in "\x00\n\r")):
        raise Refused("Invalid " + label)
    return value


def _send_options_from_args(args):
    supplied = {}
    for name in ("task_id", "conversation_id", "message_id", "reply_to", "cause"):
        value = _bounded_label(getattr(args, name, None), name)
        if value is not None:
            supplied[name] = value
    local_task = _bounded_label(getattr(args, "local_task", None), "local_task")
    if not supplied and local_task is None:
        return None
    return {"logical": {
        "sender_supplied": supplied,
        "sender_supplied_signed": False,
        "local_task": local_task,
    }}


def _print_observer(document):
    print(json.dumps(document, ensure_ascii=True, indent=2), flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send")
    send.add_argument("recipient")
    send.add_argument("--key", required=True)
    send.add_argument("--sender", required=True)
    send.add_argument("--note", default="")
    send.add_argument("--delivery", choices=("queue", "urgent"))
    send.add_argument("--lens", help="Named conversation mode. Does not change receiver permissions.")
    send.add_argument("--unique-key", action="store_true",
                      help="Append a timestamp and a short suffix so this key is new. This is not host-event deduplication.")
    send.add_argument("--task-id")
    send.add_argument("--conversation-id")
    send.add_argument("--message-id")
    send.add_argument("--reply-to")
    send.add_argument("--cause")
    send.add_argument("--local-task", help="Local association only. Not a sender-signed task id.")
    stage = commands.add_parser("send-stage", help="Submit one completed revision to a file inbox")
    stage.add_argument("recipient")
    stage.add_argument("--sender", required=True)
    stage.add_argument("--stage-id", required=True)
    stage.add_argument("--revision", required=True)
    stage.add_argument("--evidence", required=True)
    stage.add_argument("--result", required=True)
    stage.add_argument("--mechanical", action="store_true", help="Use the explicitly configured mechanical stage route")
    data = commands.add_parser("send-data")
    data.add_argument("recipient")
    data.add_argument("--key", required=True)
    data.add_argument("--file", required=True)
    data.add_argument("--data-only", action="store_true",
                      help="Require the data_only receiver hint. Coura does not verify it.")
    data.add_argument("--lens", help="Named conversation mode. Does not change receiver permissions.")
    show = commands.add_parser("show")
    show.add_argument("recipient")
    show.add_argument("--event", default="UserPromptSubmit")
    show.add_argument("--text", action="store_true",
                      help="Print decoded UTF-8 text. Omit this for machine JSON.")
    read_batch = commands.add_parser("inbox-read", help="Read a Coura inbox without acknowledgement")
    read_batch.add_argument("recipient")
    read_batch.add_argument("--paused", action="store_true", help="Inspect sleeping letters")
    pause = commands.add_parser("inbox-pause", help="Put one unread letter to sleep")
    pause.add_argument("recipient")
    pause.add_argument("--id", required=True, metavar="ID")
    resume = commands.add_parser("inbox-resume", help="Return sleeping letters to the active inbox")
    resume.add_argument("recipient")
    selection = resume.add_mutually_exclusive_group(required=True)
    selection.add_argument("--id", metavar="ID")
    selection.add_argument("--all", action="store_true")
    signal_resumed = commands.add_parser("inbox-signal-resumed", help="Signal one resumed mechanical letter")
    signal_resumed.add_argument("recipient")
    selection = signal_resumed.add_mutually_exclusive_group(required=True)
    selection.add_argument("--id", metavar="ID")
    selection.add_argument("--all", action="store_true")
    ack_batch = commands.add_parser("inbox-ack", help="Acknowledge an exact active inbox prefix")
    ack_batch.add_argument("recipient")
    ack_batch.add_argument("--read", nargs="+", required=True, metavar="ID")
    watch = commands.add_parser("watch")
    watch.add_argument("recipient")
    watch.add_argument("--timeout", type=float)
    watch.add_argument("--poll", type=float, default=2)
    watch.add_argument("--desktop", action="store_true",
                       help="Best-effort desktop notification when mail is ready.")
    init = commands.add_parser("init", help="Merge a Claude Code UserPromptSubmit hook")
    init.add_argument("--settings", help="Settings JSON to update")
    init.add_argument("--user", action="store_true",
                      help="Use ~/.claude/settings.json instead of .claude/settings.local.json")
    init.add_argument("--dry-run", action="store_true",
                      help="Print the settings change and do not write")
    init.add_argument("--recipient", default="writer")
    init.add_argument("--on-stop", metavar="RECIPIENT",
                      help="Also install a Stop hook. Stop means the response stopped, not session end or task completion.")
    init.add_argument("--on-session-end", metavar="RECIPIENT",
                      help="Also install a SessionEnd hook. Session termination is a separate source.")
    host = commands.add_parser(
        "host-event",
        help="Record one Claude hook JSON object from stdin. Stop is not session end.")
    host.add_argument("recipient")
    host.add_argument("--expect", choices=("Stop", "SessionEnd", "StopFailure", "SubagentStop"))
    report = commands.add_parser(
        "report",
        help="Record an unverified disposition. It does not change transport status or grant authority.")
    report.add_argument("--role", required=True)
    report.add_argument("--claim", required=True)
    report.add_argument("--about-key", required=True)
    report.add_argument("--about-attempt")
    report.add_argument("--recipient", required=True)
    report.add_argument("--evidence-ref")
    inspect = commands.add_parser(
        "observer-inspect",
        help="List bounded observer outbox state. Does not deliver.")
    inspect.add_argument("--limit", type=int, default=32)
    inspect.add_argument("--state", default="all")
    export = commands.add_parser(
        "observer-export",
        help="Print a bounded JSON export. This does not deliver and is not an automatic feed.")
    export.add_argument("--limit", type=int, default=32)
    sync = commands.add_parser(
        "observer-sync",
        help="Recover durable facts and deliver one bounded batch to the observer.")
    sync.add_argument("--batch", type=int, default=16)
    runner = commands.add_parser(
        "observer-run",
        help="Run observer-sync until SIGINT or SIGTERM, with backoff. Not installed as a service.")
    runner.add_argument("--interval", type=float, default=2.0)
    runner.add_argument("--batch", type=int, default=16)
    commands.add_parser("demo", help="Run one temporary generic delivery cycle and delete it.")
    doctor_parser = commands.add_parser("doctor", help="Check config, state, and configured routes.")
    doctor_parser.add_argument("--json", action="store_true")
    doctor_parser.add_argument("--settings", help="Claude settings JSON to inspect")
    doctor_parser.add_argument("--user", action="store_true",
                               help="Inspect ~/.claude/settings.json")
    log_parser = commands.add_parser("log", help="Print the journal timeline.")
    log_parser.add_argument("--to")
    log_parser.add_argument("--status")
    log_parser.add_argument("--since")
    log_parser.add_argument("--limit", type=int)
    log_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    inbox_receipt = None
    receipt = None
    try:
        if args.command == "demo":
            return run_demo()
        if not args.config:
            parser.error("--config is required")
        if args.command == "init":
            init_claude_hook(args)
            return 0
        if args.command == "doctor":
            return doctor(args)
        courier = Courier.from_config(args.config)
        if args.command == "log":
            return print_log(courier, args)
        if args.command == "host-event":
            return run_host_event(courier, args)
        module = None
        if args.command in ("report", "observer-inspect", "observer-export",
                            "observer-sync", "observer-run"):
            if courier.observer is None:
                raise Refused("No observer configured")
            module = load_observer_module()
        if args.command == "report":
            _print_observer(module.record_claim(
                courier, args.role, args.claim, args.about_key, args.about_attempt,
                args.recipient, args.evidence_ref))
            return 0
        if args.command == "observer-inspect":
            return _print_observer(module.inspect_events(courier, args.limit, args.state))
        if args.command == "observer-export":
            document = module.inspect_events(courier, args.limit, "all")
            document["note"] = "Export does not deliver events and is not an automatic feed."
            return _print_observer(document)
        if args.command == "observer-sync":
            return _print_observer(module.sync(courier, args.batch))
        if args.command == "observer-run":
            return module.run_loop(courier, args.interval, args.batch)
        if args.command in ("send", "send-data", "send-stage"):
            if getattr(args, "unique_key", False):
                args.key = args.key + "/" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + uuid.uuid4().hex[:8]
            if getattr(args, "lens", None):
                bind_lens(courier, args.lens)
            dispatch_token = None
            extra = _send_options_from_args(args) if args.command == "send" else None
            if extra is not None:
                dispatch_token = _DISPATCH.set(extra)
            try:
                stage_key = None
                if args.command == "send":
                    receipt = courier.send(args.recipient, args.key, args.sender,
                                       args.note, args.delivery)
                elif args.command == "send-stage":
                    stage_key, receipt = courier.send_stage(
                        args.recipient, args.sender, args.stage_id, args.revision,
                        args.evidence, args.result, mechanical=args.mechanical)
                else:
                    with Path(args.file).open("rb") as source:
                        carrier = source.read(MAX_DATA + 1)
                    receipt = courier.send_data(args.recipient, args.key, carrier,
                                                data_only=args.data_only)
                output = receipt.as_dict()
                if stage_key is not None:
                    output["key"] = stage_key
                    output.setdefault("signal", "UNMEASURED")
                print(json.dumps(output, ensure_ascii=True), flush=True)
                return 0 if (receipt.status in {"STORED", "QUEUED", "THREAD_ACCEPTED", "SELF"} or
                             receipt.status == "SKIPPED" and receipt.held_status in
                         {"STORED", "QUEUED", "THREAD_ACCEPTED"}) else 1
            finally:
                if dispatch_token is not None:
                    _DISPATCH.reset(dispatch_token)
        target = courier.resolve(args.recipient)
        if args.command == "inbox-signal-resumed":
            if args.all:
                signal = courier.signal_resumed_batch(target)
                inbox_receipt = {"native_signal": signal}
            else:
                signal = courier.signal_resumed_stage(target, args.id)
                inbox_receipt = {"id": args.id, "native_signal": signal}
            print(json.dumps(inbox_receipt, ensure_ascii=True), flush=True)
            return 0 if signal["status"] in {"QUEUED", "NOT_ATTEMPTED"} else 1
        if args.command in ("inbox-read", "inbox-ack", "inbox-pause", "inbox-resume"):
            if not courier.owns_mailbox(target):
                raise Refused("This endpoint uses its own mailbox; use its configured controls")
            if args.command == "inbox-read":
                rows = courier.inbox.read_batch(target, paused=args.paused)
                print(json.dumps({"letters": rows}, ensure_ascii=True))
            elif args.command == "inbox-ack":
                count = courier.inbox.ack_batch(target, args.read)
                inbox_receipt = {"read": count, "ids": args.read}
            else:
                resume = args.command == "inbox-resume"
                inbox_receipt = courier.inbox.change_pause_receipt(target, args.id, resume=resume)
            if inbox_receipt is not None:
                print(json.dumps(inbox_receipt, ensure_ascii=True), flush=True)
            return 0
        if args.command == "show":
            reader = courier.reader(target)
            if reader is courier.inbox:
                reader.show(target, args.event, text=args.text)
            else:
                reader.show(target, text=args.text)
            return 0
        reader = courier.reader(target)
        ready = reader.watch(target, args.timeout, args.poll, desktop=args.desktop)
        print("MAIL_READY" if ready else "QUIET")
        return 0
    except (Refused, OSError, ValueError, TypeError) as error:
        report = dict(status=("RECEIPT_OUTPUT_FAILED" if receipt is not None else "REFUSED"),
                      detail=failure_detail(error))
        if receipt is not None:
            report["delivery_receipt"] = receipt.as_dict()
        if inbox_receipt is not None:
            signal = inbox_receipt.pop("signal", None)
            report.update(status="INBOX_OUTPUT_FAILED", inbox_receipt=inbox_receipt)
            if signal is not None:
                report["signal"] = signal
        try:
            print(json.dumps(report, ensure_ascii=True), file=sys.stderr, flush=True)
        except (OSError, ValueError, TypeError):
            pass

        return 1


if __name__ == "__main__":
    # Keep one module identity for exception handlers used by the direct CLI.
    sys.modules.setdefault("courier", sys.modules[__name__])
    raise SystemExit(main())
