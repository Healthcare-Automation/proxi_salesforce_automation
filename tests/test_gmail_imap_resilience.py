"""
July 10 regression: Gmail's 15-simultaneous-IMAP-connection cap rejected the
cron's login ("[ALERT] Too many simultaneous connections.") and the whole tick
failed on the first attempt. Login must retry through the transient cap, close
rejected sockets (they count against the cap), and always log out the session.
"""
import imaplib

import pytest

from utils import gmail
from utils.gmail import _login_with_retry, scrape_emails_from_sender

_CAP_ERROR = imaplib.IMAP4.error(b"[ALERT] Too many simultaneous connections. (Failure)")


class _FakeIMAP:
    """Scripted IMAP4_SSL stand-in: fails login N times, then succeeds."""

    instances: list = []
    login_failures_remaining = 0

    def __init__(self, host, timeout=None):
        self.host = host
        self.timeout = timeout
        self.shutdown_called = False
        self.logout_called = False
        _FakeIMAP.instances.append(self)

    def login(self, user, password):
        if _FakeIMAP.login_failures_remaining > 0:
            _FakeIMAP.login_failures_remaining -= 1
            raise _CAP_ERROR

    def shutdown(self):
        self.shutdown_called = True

    def logout(self):
        self.logout_called = True

    def select(self, mailbox):
        return "OK", [b"1"]

    def search(self, charset, criteria):
        return "OK", [b""]


@pytest.fixture
def fake_imap(monkeypatch):
    _FakeIMAP.instances = []
    _FakeIMAP.login_failures_remaining = 0
    # Tests override login/search at class level — undo it after each test.
    monkeypatch.setattr(_FakeIMAP, "login", _FakeIMAP.login)
    monkeypatch.setattr(_FakeIMAP, "search", _FakeIMAP.search)
    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", _FakeIMAP)
    monkeypatch.setattr(gmail.time, "sleep", lambda s: None)
    return _FakeIMAP


def test_login_retries_through_transient_cap(fake_imap):
    fake_imap.login_failures_remaining = 2
    mail = _login_with_retry("imap.test", "a@b.com", "pw")
    assert isinstance(mail, _FakeIMAP)
    assert len(fake_imap.instances) == 3
    # Every rejected connection's socket was closed, not left dangling.
    assert all(m.shutdown_called for m in fake_imap.instances[:-1])
    assert not fake_imap.instances[-1].shutdown_called


def test_login_gives_up_after_max_attempts(fake_imap):
    fake_imap.login_failures_remaining = 99
    with pytest.raises(imaplib.IMAP4.error):
        _login_with_retry("imap.test", "a@b.com", "pw")
    assert len(fake_imap.instances) == 3


def test_non_transient_login_error_raises_immediately(fake_imap):
    def bad_credentials(self, user, password):
        raise imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)")

    fake_imap.login_failures_remaining = 0
    fake_imap.login = bad_credentials
    with pytest.raises(imaplib.IMAP4.error):
        _login_with_retry("imap.test", "a@b.com", "pw")
    assert len(fake_imap.instances) == 1


def test_scrape_always_logs_out_even_when_search_raises(fake_imap):
    def boom(self, charset, criteria):
        raise imaplib.IMAP4.error(b"transient search failure")

    fake_imap.search = boom
    with pytest.raises(imaplib.IMAP4.error):
        scrape_emails_from_sender("a@b.com", "pw", "sender@x.com", imap_server="imap.test")
    assert fake_imap.instances[-1].logout_called


def test_scrape_logs_out_on_empty_result(fake_imap):
    result = scrape_emails_from_sender("a@b.com", "pw", "sender@x.com", imap_server="imap.test")
    assert result == []
    assert fake_imap.instances[-1].logout_called


def test_login_retries_through_socket_eof(fake_imap):
    """Dec 26 regression: Gmail dropped the socket mid-LOGIN (IMAP4.abort
    'socket error: EOF') and the tick failed instead of retrying."""
    calls = {"n": 0}

    def drop_once(self, user, password):
        calls["n"] += 1
        if calls["n"] == 1:
            raise imaplib.IMAP4.abort("command: LOGIN => socket error: EOF")

    fake_imap.login = drop_once
    mail = _login_with_retry("imap.test", "a@b.com", "pw")
    assert isinstance(mail, _FakeIMAP)
    assert len(fake_imap.instances) == 2
    assert fake_imap.instances[0].shutdown_called


def test_login_retries_when_connect_drops(fake_imap, monkeypatch):
    attempts = {"n": 0}
    real = gmail.imaplib.IMAP4_SSL

    def flaky_connect(host, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise ConnectionResetError("reset during handshake")
        return real(host, **kwargs)

    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", flaky_connect)
    mail = _login_with_retry("imap.test", "a@b.com", "pw")
    assert isinstance(mail, _FakeIMAP)
    assert attempts["n"] == 2


def test_persistent_socket_eof_raises_abort_after_max_attempts(fake_imap):
    def always_drop(self, user, password):
        raise imaplib.IMAP4.abort("socket error: EOF")

    fake_imap.login = always_drop
    with pytest.raises(imaplib.IMAP4.abort):
        _login_with_retry("imap.test", "a@b.com", "pw")
    assert len(fake_imap.instances) == 3


def test_connect_retries_when_greeting_hits_eof(fake_imap, monkeypatch):
    """imaplib raises abort (not OSError) if the socket dies before the greeting."""
    attempts = {"n": 0}
    real = gmail.imaplib.IMAP4_SSL

    def eof_connect(host, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise imaplib.IMAP4.abort("socket error: EOF")
        return real(host, **kwargs)

    monkeypatch.setattr(gmail.imaplib, "IMAP4_SSL", eof_connect)
    assert isinstance(_login_with_retry("imap.test", "a@b.com", "pw"), _FakeIMAP)
    assert attempts["n"] == 2


def test_connection_has_a_timeout(fake_imap):
    """Without one, a hung socket runs into Modal's 600s kill."""
    assert _login_with_retry("imap.test", "a@b.com", "pw").timeout


def test_login_retries_gmail_temporary_system_error(fake_imap):
    calls = {"n": 0}

    def flaky(self, user, password):
        calls["n"] += 1
        if calls["n"] == 1:
            raise imaplib.IMAP4.error(b"[UNAVAILABLE] Temporary System Error (Failure)")

    fake_imap.login = flaky
    _login_with_retry("imap.test", "a@b.com", "pw")
    assert calls["n"] == 2


def test_drop_after_login_retries_on_a_fresh_session(fake_imap):
    calls = {"n": 0}

    def drop_once(self, charset, criteria):
        calls["n"] += 1
        if calls["n"] == 1:
            raise imaplib.IMAP4.abort("command: SEARCH => socket error: EOF")
        return "OK", [b""]

    fake_imap.search = drop_once
    assert scrape_emails_from_sender("a@b.com", "pw", "s@x.com", imap_server="imap.test") == []
    assert len(fake_imap.instances) == 2
    assert fake_imap.instances[0].logout_called


def test_failed_select_surfaces_the_server_reason(fake_imap, monkeypatch):
    monkeypatch.setattr(_FakeIMAP, "select", lambda self, m: ("NO", [b"[NONEXISTENT] Unknown Mailbox"]))
    with pytest.raises(imaplib.IMAP4.error, match="Unknown Mailbox"):
        scrape_emails_from_sender("a@b.com", "pw", "s@x.com", imap_server="imap.test")
    assert len(fake_imap.instances) == 1


def test_transient_classification_keeps_real_failures_loud():
    t = gmail.is_transient_imap_error
    assert t(imaplib.IMAP4.abort("socket error: EOF"))
    assert t(TimeoutError("timed out"))
    assert t(_CAP_ERROR)
    assert t(imaplib.IMAP4.error(b"[UNAVAILABLE] Temporary System Error (Failure)"))
    assert not t(imaplib.IMAP4.error(b"[AUTHENTICATIONFAILED] Invalid credentials (Failure)"))
    assert not t(ValueError("bug"))
