import datetime
import json
import os
import threading
import time
from types import SimpleNamespace

import pytest

from fake_gmail import FakeGmail
from gmail import credentials as credentials_module
from gmail.credentials import TokenSource, pubsub_credentials
from gmail.gmail_api import AuthFailed, GmailClient, Unreachable

LATER = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def gmail():
    server = FakeGmail()
    yield server
    server.close()


@pytest.fixture
def file(gmail, tmp_path):
    return gmail.write_token(tmp_path / "google_token.json")


def access(source, refused=""):
    return source.get(refused)[0]


def refreshes(gmail):
    return gmail.paths().count("/token")


def test_the_file_is_never_touched(gmail, file):
    file.chmod(0o440)  # not even we could write it
    os.utime(file, ns=(1, 1))
    before, stat = file.read_bytes(), file.stat()
    source = TokenSource(file, file)
    client = GmailClient(source, gmail.url)
    for _ in range(3):
        client.profile()
        gmail.expire_access()
    gmail.rotate_to = "refresh-2"  # also not when Google hands out a new refresh token
    client.profile()
    gmail.expire_access()
    client.profile()
    after = file.stat()
    assert refreshes(gmail) == 5 and file.read_bytes() == before
    assert (after.st_mtime_ns, after.st_mode, after.st_ino) == (1, stat.st_mode, stat.st_ino)
    assert [p.name for p in file.parent.iterdir()] == [file.name]


def test_a_good_token_from_the_file_is_used(gmail, file):
    gmail.access_tokens.add("from-file")
    gmail.write_token(file, token="from-file", expiry=LATER)
    assert access(TokenSource(file, file)) == "from-file"
    gmail.write_token(file, token="from-file", expiry=None)  # of unknown age: Gmail decides
    source = TokenSource(file, file)
    assert access(source) == "from-file" and refreshes(gmail) == 0
    assert access(source, refused="from-file").startswith("access-")


def test_a_token_is_refreshed_before_it_runs_out(gmail, file, monkeypatch):
    source = TokenSource(file, file)
    first = access(source)
    assert access(source) == first and refreshes(gmail) == 1
    now = time.time()
    monkeypatch.setattr(credentials_module.time, "time", lambda: now + 3599 - 60)
    assert access(source) != first and refreshes(gmail) == 2


def test_many_threads_share_one_refresh(gmail, file):
    source = TokenSource(file, file)
    old = access(source)
    gmail.fail("/token", delay=0.2)
    found = []
    threads = [threading.Thread(target=lambda: found.append(access(source, refused=old))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert refreshes(gmail) == 2 and len(set(found)) == 1 and old not in found


def test_a_file_replaced_while_we_run_is_read_again(gmail, file, tmp_path):
    source = TokenSource(file, file)
    access(source)
    gmail.refresh_tokens = {"refresh-new"}  # signed in again: the old grant is dead
    new = gmail.write_token(tmp_path / "new", refresh_token="refresh-new", token="new-access", expiry=LATER)
    os.replace(new, file)
    assert access(source) == "new-access"
    assert access(source, refused="new-access").startswith("access-")


def test_a_refresh_by_somebody_else_does_not_throw_our_token_away(gmail, file):
    source = TokenSource(file, file)
    ours = access(source)
    gmail.write_token(file, token="theirs", expiry=LATER)
    assert access(source) == ours
    assert access(source, refused=ours) != ours


def test_a_refresh_token_rotated_during_our_refresh(gmail, file):
    """The file changes after we read it and before Google refuses what was in it."""
    def rotate(call):
        gmail.on_call = lambda call: None
        stat = file.stat()
        gmail.refresh_tokens = {"refresh-2"}
        gmail.write_token(file, refresh_token="refresh-2")
        os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))  # and nothing but the content shows it

    gmail.on_call = rotate
    assert access(TokenSource(file, file)).startswith("access-") and refreshes(gmail) == 2


def test_a_revoked_grant_heals_when_somebody_signs_in_again(gmail, file):
    source = TokenSource(file, file)
    gmail.refresh_tokens = set()
    with pytest.raises(AuthFailed) as error:
        access(source)
    assert error.value.reason == "invalid_grant" and refreshes(gmail) == 1
    assert "refresh-1" not in str(error.value) and "secret" not in str(error.value)
    gmail.refresh_tokens = {"refresh-2"}
    gmail.write_token(file, refresh_token="refresh-2")
    assert access(source)


@pytest.mark.parametrize("content", [None, "", "{half", "[]", '{"token": ""}'])
def test_an_unreadable_file(gmail, file, content):
    running = TokenSource(file, file)
    access(running)
    if content is None:
        file.unlink()
    else:
        file.write_text(content)
    with pytest.raises(AuthFailed) as error:
        access(TokenSource(file, file))
    assert str(file) not in str(error.value)
    assert access(running, refused=access(running))  # who was running goes on with what it knows


def test_the_client_can_be_in_its_own_file(gmail, file, tmp_path):
    client_file = tmp_path / "client.json"
    client_file.write_text(json.dumps({"installed": {"client_id": "client-2", "client_secret": "s"}}))
    gmail.write_token(file, client_id=None, client_secret=None)
    assert TokenSource(file, client_file).get()
    with pytest.raises(AuthFailed):
        TokenSource(file, tmp_path / "missing").get()


@pytest.mark.parametrize("trouble", [
    {"status": 503}, {"status": 429}, {"drop": "before"}, {"drop": "after"}, {"delay": 1.0}])
def test_passing_trouble_with_the_token_means_gmail_was_not_asked(gmail, file, monkeypatch, trouble):
    monkeypatch.setattr(TokenSource, "TIMEOUT", 0.3)
    client = GmailClient(TokenSource(file, file), gmail.url)
    gmail.fail("/token", **trouble)
    with pytest.raises(Unreachable):
        client.send(b"To: alice@example.com\r\n\r\nHi", "t")
    assert gmail.paths() == ["/token"] and not gmail.sent()


# -- Pub/Sub -------------------------------------------------------------------


def settings(mode, file=None):
    return SimpleNamespace(pubsub_mode=mode, pubsub_file=file)


def test_an_authorized_user_file_without_a_type(tmp_path):
    pytest.importorskip("google.oauth2")
    file = tmp_path / "pubsub.json"
    file.write_text(json.dumps({"refresh_token": "r", "client_id": "c", "client_secret": "s"}))
    before = file.read_bytes(), file.stat().st_mtime_ns
    found = pubsub_credentials(settings("authorized_user", file))
    assert found.refresh_token == "r" and found.scopes == ["https://www.googleapis.com/auth/pubsub"]
    assert not found.valid and (file.read_bytes(), file.stat().st_mtime_ns) == before


def test_a_service_account_file(tmp_path):
    pytest.importorskip("google.oauth2")
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    file = tmp_path / "service.json"
    file.write_text(json.dumps({"type": "service_account", "client_email": "robot@example.com", "private_key": key,
                                "token_uri": "http://127.0.0.1:9/token"}))
    assert pubsub_credentials(settings("service_account", file)).service_account_email == "robot@example.com"


def test_default_credentials_are_left_to_the_library():
    assert pubsub_credentials(settings("adc")) is None


@pytest.mark.parametrize("mode", ["authorized_user", "service_account"])
@pytest.mark.parametrize("content", [None, "", "[]", "{}", '{"client_id": "private-id"}'])
def test_a_bad_pubsub_file(tmp_path, mode, content):
    pytest.importorskip("google.oauth2")
    file = tmp_path / "pubsub.json"
    if content is not None:
        file.write_text(content)
    with pytest.raises(AuthFailed) as error:
        pubsub_credentials(settings(mode, file))
    assert "private-id" not in str(error.value) and str(file) not in str(error.value)
