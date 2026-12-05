"""Check guarded resume using one exact synthetic recipient and an inert queue."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
from threading import Event
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
A = "44444444-4444-4444-8444-444444444444"
B = "55555555-5555-4555-8555-555555555555"
S = "66666666-6666-4666-8666-666666666666"
Q = "77777777-7777-4777-8777-777777777777"
ARGS = ("codex:" + A, "codex:" + S, "project/s1", "r1", "fixture://proof", "done")


def need(ok, name):
    if not ok:
        raise AssertionError(name)


def load(name, code):
    module = ModuleType(name)
    module.__file__ = str(ROOT / "courier.py")
    sys.modules[name] = module
    exec(compile(code, module.__file__, "exec"), module.__dict__)
    return module


def endpoint(module, root):
    a, b = module.Address("codex", A), module.Address("codex", B)
    owner = module.Courier(root, {"agenda": a, "reader": b}, codex_mailbox=True,
                           mechanical_stage={"requested": ARGS[0], "recipient": "codex:" + B},
                           mechanical_queue=module.CodexQueue([str(root / "synthetic-codex.exe")]))
    return owner, b


def sample(state):
    return {"thread": {"id": B, "hostId": "local", "kind": "codex", "status": {"type": state}}}


def trial(mod, root, kind):
    owner, recipient = endpoint(mod, root)
    entered, finish = Event(), Event()
    called = []
    timeline = []
    initial = owner.mechanical_queue

    def observe(thread_id):
        need(thread_id==B,"EXACT_STATUS_TARGET")
        timeline.append("host_read_started")
        entered.set()
        need(finish.wait(8),"HOST_FIXTURE_RELEASED")
        timeline.append("host_read_returned")
        return sample(state="active" if kind == "active" else "notLoaded")

    owner.mechanical_queue = mod.CodexQueue.for_unloaded_recipient(initial.command,recipient,observe,host_id="local")
    paths = owner.inbox.paths(recipient)

    def fake_spawn(argv, *, stdin, stdout, stderr, shell):
        need(argv[-1]=="--resume" and argv[1:4]==["queue","--thread",B] and not shell,"SCOPED_RESUME_ARGV")
        called.append(argv)
        timeline.append("inert_spawn")
        stdout.write(f"Queued message {Q} for thread {B}.\n".encode())
        return SimpleNamespace(wait=lambda timeout: 0)

    def send():
        return owner.send_stage(*ARGS,mechanical=True)[1].native_signal

    def wake_rows():
        return [r for r in mod.records(root/"journal.jsonl") if r["key"].startswith("stage-wake-v1.")]

    with patch.object(mod.subprocess,"Popen",fake_spawn), ThreadPoolExecutor(max_workers=1) as work:
        result = work.submit(send)
        try:
            need(entered.wait(4),"HOST_FIXTURE_REACHED")
            with mod.try_file_lock(paths["offset"]) as acquired:
                need(acquired,"OPERATOR_OFFSET_AVAILABLE_WHILE_HOST_WAITING")
            letter, = owner.inbox.read_batch(recipient)
            ident = letter["id"]
            if kind in {"pause","pause_then_resume"}:
                need(owner.inbox.change_pause(recipient,ident)==[ident],"OPERATOR_PAUSES_WITH_HOST_WAITING")
                timeline.append("pause")
                if kind=="pause_then_resume":
                    need(owner.inbox.change_pause(recipient,ident,resume=True)==[ident],
                         "OPERATOR_RESTORES_WITH_HOST_WAITING")
                    timeline.append("operator_resume")
            if kind=="contention":
                with mod.file_lock(paths["offset"]):
                    finish.set()
                    got=result.result(timeout=3)
            else:
                finish.set()
                got=result.result(timeout=4)
        finally:
            finish.set()
    wanted = {"pause":"DEFERRED_PAUSED","pause_then_resume":"RESUME_CHANGED",
              "contention":"RESUME_CHANGED","active":"RESUME_CHANGED","normal":"QUEUED"}[kind]
    if kind=="pause_then_resume":
        need(got["status"]==wanted and not called,"OLD_HOST_OBSERVATION_CANNOT_CROSS_NEW_OFFER")
    else:
        need(got["status"]==wanted,"LOCAL_PAUSE_FENCE_OUTCOME")
    statuses = [row["status"] for row in wake_rows()]
    need(statuses==(["REQUESTED","QUEUED"] if kind=="normal" else [])
         and len(called)==int(kind=="normal") and got["letter_id"]==ident,
         "NO_RESERVATION_WITHOUT_SAME_ELIGIBLE_LETTER")
    return dict(signal=got["status"],events=timeline,journal=statuses,inert_calls=len(called))


def causal(run,name,case,first):
    try:
        run(case)
    except AssertionError as fault:
        need(str(fault)==first, f"WRONG_FIRST_RED {name}: {fault}")
        return str(fault)
    raise AssertionError("MUTATION_SURVIVED_" + name)


def main():
    source = (ROOT / "courier.py").read_text(encoding="utf-8")
    healthy = load("guarded_resume", source)
    mutations = (
        ("            confirm_unloaded(observed_stage[0])", "            with file_lock(offset):\n                confirm_unloaded(observed_stage[0])", "pause", "OPERATOR_OFFSET_AVAILABLE_WHILE_HOST_WAITING"),
        ('return letter_id, stored["attempt"], current_offer', 'return letter_id, stored["attempt"], None', "pause_then_resume", "OLD_HOST_OBSERVATION_CANNOT_CROSS_NEW_OFFER"),
        ('status.get("type") != "notLoaded"', 'False', "active", "LOCAL_PAUSE_FENCE_OUTCOME"),
    )
    with tempfile.TemporaryDirectory(prefix="coura-guarded-resume-") as temporary:
        fixture = Path(temporary)
        for case in ("normal", "active", "pause", "pause_then_resume", "contention"):
            trial(healthy, fixture / case, case)
        for index, (old, new, case, expected) in enumerate(mutations):
            need(source.count(old) == 1, "AMBIGUOUS_MUTATION")
            mutated = load(f"guarded_resume_mutation_{index}", source.replace(old, new, 1))
            marker = causal(lambda scenario: trial(mutated, fixture / f"mutation-{index}", scenario), str(index), case, expected)
            print("FIRST_RED", marker)
    print("Guarded resume: 5/5 synthetic controls, 3/3 named first-reds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
