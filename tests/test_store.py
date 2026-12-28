import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading

import pytest

import fake_gmail  # noqa: F401  (makes the plugin importable without Hermes)
from conftest import ROOT
from gmail import store as store_module
from gmail.store import MAX_SENDS, IllegalMove, Store, StoreError, open_readonly

SENDER = "alice@example.com"


@pytest.fixture
def path(tmp_path):
    return tmp_path / "data" / "mail.db"


def with_mail(path, *ids, admitted=True):
    store = Store(path)
    store.advance("100", [(gmail_id, f"t-{gmail_id}") for gmail_id in ids])
    for gmail_id in ids if admitted else ():
        assert store.admit(gmail_id, SENDER, f"<{gmail_id}@example.com>")
    return store


def states(store):
    return {row.gmail_id: row.state for row in store.pending()}


# -- The file ------------------------------------------------------------------


def test_the_file_is_private_and_in_wal_mode(path):
    with_mail(path, "a")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    path.chmod(0o644)
    Store(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    conn.execute("BEGIN IMMEDIATE")
    assert stat.S_IMODE(path.with_name("mail.db-wal").stat().st_mode) == 0o600
    conn.close()


@pytest.mark.parametrize("damage", ["garbage", "torn", "newer", "foreign"])
def test_a_file_that_cannot_be_trusted_is_an_error_and_stays_as_it_is(path, damage):
    store = with_mail(path, *(f"m{i}" for i in range(500)))
    conn = sqlite3.connect(path)
    if damage == "newer":
        conn.execute("PRAGMA user_version = 99")
    elif damage == "foreign":
        conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()
    data = path.read_bytes()
    if damage == "garbage":
        path.write_bytes(b"not a database at all, " * 100)
    elif damage == "torn":
        path.write_bytes(data[:4096] + b"\xff" * 4096 + data[8192:])
    before = path.read_bytes()
    for opener in (Store, open_readonly):
        with pytest.raises(StoreError):
            opener(path)
    assert path.read_bytes() == before
    assert store is not None


def test_a_file_deleted_while_we_run_is_an_error_and_not_a_new_memory(path):
    store = with_mail(path, "a")
    path.unlink()
    with pytest.raises(StoreError):
        store.pending()
    with pytest.raises(StoreError):
        store.advance("200", [])
    assert not path.exists()


def test_a_crash_right_after_the_file_was_created_is_no_problem(path):
    path.parent.mkdir()
    path.touch()
    assert Store(path).cursor() is None


def test_readonly_sees_everything_and_changes_nothing(path):
    with pytest.raises(StoreError):
        open_readonly(path)
    assert not path.exists()
    store = with_mail(path, "a", "b")
    store.set_meta("last_push", "123")
    looking = open_readonly(path)
    assert looking.cursor() == "100" and looking.counts()["new"] == 2 and looking.meta("last_push") == "123"
    for change in (lambda: looking.advance("101", []), lambda: looking.set_meta("x", "y"), lambda: looking.claim("a")):
        with pytest.raises(StoreError):
            change()
    store.claim("a")
    assert looking.ids("running") == ["a"]


def test_the_store_belongs_to_one_mailbox(path):
    store = Store(path)
    store.bind("agent@example.com")
    Store(path).bind("agent@example.com")
    with pytest.raises(StoreError) as error:
        store.bind("other@example.com")
    assert "example.com" not in str(error.value) and store.meta("mailbox") == "agent@example.com"
    with pytest.raises(ValueError):
        store.set_meta("mailbox", "other@example.com")


# -- Intake --------------------------------------------------------------------


def test_the_cursor_and_its_mails_are_one_step(path):
    store = with_mail(path, "a")

    def broken():
        yield "b", "t-b"
        raise RuntimeError("the process is in trouble")

    with pytest.raises(RuntimeError):
        store.advance("200", broken())
    assert store.cursor() == "100" and states(store) == {"a": "new"}


def test_the_cursor_goes_back_only_on_purpose(path):
    store = Store(path)
    assert store.cursor() is None
    store.advance("1000", [])
    store.advance("999", [("late", "t")])  # as numbers: "999" > "1000" as text
    assert store.cursor() == "1000" and states(store) == {"late": "new"}
    store.advance("999", [], reset=True)
    assert store.cursor() == "999"
    with pytest.raises(ValueError):
        store.set_meta("cursor", "1")
    with pytest.raises(ValueError):
        store.advance("", [])


def test_a_mail_seen_again_keeps_its_state(path):
    store = with_mail(path, "a", "b")
    store.ignore("a", "not_listed")
    store.claim("b")
    store.advance("300", [("a", "t-a"), ("b", "t-b"), ("c", "t-c")])
    assert store.get("a").state == "ignored" and states(store) == {"b": "running", "c": "new"}
    assert int(store.meta("last_sync")) == store.get("c").received_at


def test_a_second_copy_is_ignored_and_the_first_can_be_admitted_again(path):
    store = Store(path)
    store.advance("1", [("a", "t"), ("b", "t"), ("c", "t"), ("d", "t"), ("e", "t")])
    assert store.admit("a", SENDER, "<1@example.com>")
    assert not store.admit("b", SENDER, "<1@example.com>")
    assert store.get("b").state == "ignored" and store.get("b").reason == "duplicate"
    assert store.admit("a", SENDER, "<1@example.com>")  # the gate runs again after a crash
    assert store.admit("c", "bob@example.com", "<1@example.com>")  # anybody can copy a Message-ID
    assert store.admit("d", SENDER, "") and store.admit("e", SENDER, "")
    store.claim("a")
    store.ready("a", b"x", "r")
    with pytest.raises(IllegalMove):
        store.admit("a", SENDER, "<1@example.com>")


def test_a_copy_of_a_mail_that_was_never_answered_counts(path):
    store = with_mail(path, "a", "b", admitted=False)
    store.admit("a", SENDER, "<1@example.com>")
    store.ignore("a", "trashed")
    assert store.admit("b", SENDER, "<1@example.com>")


# -- States --------------------------------------------------------------------

STEPS = {
    "ignore": lambda s: s.ignore("a", "why"), "stale": lambda s: s.mark("a", "stale", "old"),
    "claim": lambda s: s.claim("a"), "release": lambda s: s.release("a"),
    "ready": lambda s: s.ready("a", b"reply", "r-1"), "sending": lambda s: s.sending("a", s.get("a").sends),
    "not_sent": lambda s: s.not_sent("a"), "sent": lambda s: s.sent("a", "s-1"),
    "mismatch": lambda s: s.mark("a", "mismatch", "to"), "uncertain": lambda s: s.mark("a", "uncertain", "sends"),
}
REACH = {
    "new": (), "running": ("claim",), "ready": ("claim", "ready"), "sending": ("claim", "ready", "sending"),
    "sent": ("claim", "ready", "sending", "sent"), "uncertain": ("claim", "ready", "sending", "uncertain"),
    "mismatch": ("claim", "ready", "sending", "sent", "mismatch"), "ignored": ("ignore",), "stale": ("stale",),
}
LEGAL = {
    "new": {"ignore": "ignored", "stale": "stale", "claim": "running", "ready": "ready"},
    "running": {"ignore": "ignored", "stale": "stale", "release": "new", "ready": "ready"},
    "ready": {"ignore": "ignored", "stale": "stale", "sending": "sending"},
    "sending": {"sending": "sending", "not_sent": "ready", "sent": "sent", "mismatch": "mismatch",
                "uncertain": "uncertain"},
    "uncertain": {"sent": "sent", "mismatch": "mismatch"},
    "sent": {"mismatch": "mismatch"}, "mismatch": {}, "ignored": {}, "stale": {},
}


@pytest.mark.parametrize("state", REACH)
@pytest.mark.parametrize("step", STEPS)
def test_only_legal_steps_change_anything(path, state, step):
    store = with_mail(path, "a")
    for name in REACH[state]:
        STEPS[name](store)
    before = store.get("a")
    assert before.state == state
    if step in LEGAL[state]:
        assert STEPS[step](store) in (None, True)
        assert store.get("a").state == LEGAL[state][step]
    else:
        if step in ("claim", "sending"):
            assert STEPS[step](store) is False
        else:
            with pytest.raises(IllegalMove):
                STEPS[step](store)
        assert store.get("a") == before


def test_nothing_is_run_or_answered_for_a_sender_that_was_not_authenticated(path):
    store = with_mail(path, "a", admitted=False)
    assert not store.claim("a")
    with pytest.raises(IllegalMove):
        store.ready("a", b"reply", "r-1")
    assert store.get("a").state == "new"


def test_mark_and_unknown_ids(path):
    store = with_mail(path, "a")
    for state in ("new", "running", "ready", "sending", "sent", "nonsense"):
        with pytest.raises(ValueError):
            store.mark("a", state, "x")
    assert not store.claim("nobody") and not store.sending("nobody") and store.get("nobody") is None
    with pytest.raises(IllegalMove):
        store.ignore("nobody", "x")


def test_a_run_counts_only_when_something_ran(path):
    store = with_mail(path, "a")
    store.claim("a")
    store.release("a")  # turned away before the first model call
    assert store.get("a").runs == 0
    store.claim("a")
    store.release("a", ran=True)  # cut off by a restart
    store.claim("a")
    assert store.get("a").runs == 2


def test_a_reply_goes_out_a_limited_number_of_times(path):
    store = with_mail(path, "a")
    store.ready("a", b"reply", "r-1")
    for previous in range(MAX_SENDS):
        assert store.sending("a", previous)
    assert not store.sending("a", MAX_SENDS) and store.get("a").sends == MAX_SENDS


def test_a_send_that_never_left_does_not_count(path):
    store = with_mail(path, "a")
    store.ready("a", b"reply", "r-1")
    for _ in range(10):
        assert store.sending("a")
        store.not_sent("a")
        assert (store.get("a").state, store.get("a").sends) == ("ready", 0)
    store.sending("a")  # this one may have arrived
    store.sending("a", 1)
    store.not_sent("a")
    assert (store.get("a").state, store.get("a").sends) == ("sending", 1)


def test_the_text_of_a_sent_reply_is_gone_from_the_disk(path):
    store = with_mail(path, "a", "b")
    for gmail_id in "ab":
        store.ready(gmail_id, b"private answer " * 1000, "r")
        store.sending(gmail_id)
    store.mark("b", "uncertain", "sends")
    assert store.get("b").raw and store.get("a").raw
    store.sent("a", "s-1")
    store.sent("b", "s-2")
    row = store.get("a")
    assert row.raw is None and row.sent_id == "s-1" and row.sent_at
    assert all(b"private answer" not in file.read_bytes() for file in path.parent.iterdir())


# -- Crashes -------------------------------------------------------------------


@pytest.mark.parametrize("done, found", [
    (0, ("new", 0, 0)), (1, ("running", 1, 0)), (2, ("ready", 1, 0)), (3, ("sending", 1, 1)), (4, None)])
def test_the_next_start_knows_what_to_do(path, done, found):
    store = with_mail(path, "a")
    for step in ("claim", "ready", "sending", "sent")[:done]:
        STEPS[step](store)
    again = Store(path)
    rows = again.pending()
    if found is None:
        assert rows == [] and not again.claim("a") and not again.sending("a")
        return
    assert [(row.state, row.runs, row.sends) for row in rows] == [found]
    assert rows[0].raw == (b"reply" if done >= 2 else None) and rows[0].reply_id == ("r-1" if done >= 2 else "")
    assert again.claim("a") == (done == 0)


def test_a_killed_process_leaves_no_half_step(path):
    code = f"""
import sys
sys.path.insert(0, {str(ROOT / "gmail")!r})
from store import Store
store = Store({str(path)!r})
for n in range(1, 100000):
    store.advance(str(n), [(f"m{{n}}", "t"), (f"k{{n}}", "t")])
    store.admit(f"m{{n}}", "alice@example.com", f"<{{n}}@example.com>")
    store.ready(f"m{{n}}", b"reply " * 5000, f"r{{n}}")
    print(n, flush=True)
"""
    process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE, text=True)
    for line in process.stdout:
        if int(line) >= 20:
            os.kill(process.pid, signal.SIGKILL)
            break
    printed = int((line + process.stdout.read()).split()[-1])
    process.wait()
    store = Store(path)
    cursor = int(store.cursor())
    assert cursor >= printed >= 20
    rows = {row.gmail_id: row for row in store.pending()}
    assert len(rows) == 2 * cursor
    assert all((row.state == "ready") == (row.raw is not None) == bool(row.reply_id) for row in rows.values())
    assert all(rows[f"m{n}"].state == "ready" for n in range(1, printed + 1))


def test_many_threads_and_one_winner(path):
    store = with_mail(path, "a", *(f"m{i}" for i in range(8)))
    won, start = [], threading.Barrier(8)

    def work(number):
        start.wait()
        if store.claim("a"):
            won.append(number)
        store.advance(str(200 + number), [(f"n{number}", "t")])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(won) == 1 and store.cursor() == "207" and store.counts()["new"] == 16


# -- Upkeep --------------------------------------------------------------------


def test_imported_mail_is_never_answered(path):
    store = with_mail(path, "waiting", "busy")
    store.claim("busy")
    store.import_rows([("old", "t", "sent"), ("skipped", "t", "ignored"),
                       ("waiting", "t", "sent"), ("busy", "t", "sent")])
    store.advance("500", [("old", "t"), ("skipped", "t"), ("next", "t")])
    assert states(store) == {"busy": "running", "next": "new"} and store.get("old").reason == "imported"
    with pytest.raises(ValueError):
        store.import_rows([("x", "t", "new")])


def test_prune_forgets_only_old_finished_mail(path, monkeypatch):
    store = with_mail(path, "done", "waiting", "sending")
    store.ignore("done", "x")
    store.ready("sending", b"reply", "r")
    store.sending("sending")
    assert store.prune(0) == 0  # never sooner than 90 days
    later = store_module.time.time() + store_module.KEEP_SECONDS + 5
    monkeypatch.setattr(store_module.time, "time", lambda: later)
    assert store.prune(200 * 86400) == 0
    assert store.prune(0) == 1
    assert store.get("done") is None and states(store) == {"waiting": "new", "sending": "sending"}


def test_counts_and_ids(path):
    store = with_mail(path, "a", "b", "c")
    store.ignore("b", "x")
    store.ignore("a", "x")
    assert store.counts() == dict.fromkeys(store_module.STATES, 0) | {"new": 1, "ignored": 2}
    assert store.ids("ignored") == ["a", "b"]


def test_a_private_conversation_stays_private(path):
    store = with_mail(path, "a")
    assert not store.is_private("c-1")
    store.keep_private("c-1")
    store.keep_private("c-1")
    assert Store(path).is_private("c-1") and not store.is_private("c-2")
