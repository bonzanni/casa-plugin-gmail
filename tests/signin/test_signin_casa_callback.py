import hashlib
import json
import os
import pytest
import sys
import types
from pathlib import Path

from casa_google_signin.casa_callback import CallbackUnavailable, CasaCallback, attempt_order
from casa_google_signin import errors


def write_index(spool_root: Path, plugin_root: Path, payload: dict) -> None:
    key = hashlib.sha256(os.path.realpath(str(plugin_root)).encode()).hexdigest()
    index = spool_root / ".index"
    index.mkdir(parents=True, exist_ok=True)
    (index / f"{key}.json").write_text(json.dumps(payload))


def good_payload(effective="plg-gmail--oauth"):
    return {
        "v": 1,
        "base_url": "https://casa.example.com",
        "plugin_dir": "gmail",
        "callbacks": {
            "oauth": {
                "effective": effective,
                "redirect_uri": f"https://casa.example.com/callback/{effective}",
            }
        },
    }


def make_cb(spool_root, plugin_root, product="Example"):
    return CasaCallback(str(plugin_root), product=product, spool_root=str(spool_root))


def test_resolve_returns_route_from_index(tmp_path):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())

    route = make_cb(spool, root).resolve()
    assert route.effective == "plg-gmail--oauth"
    assert route.redirect_uri == "https://casa.example.com/callback/plg-gmail--oauth"
    assert route.spool_dir == spool / "gmail"


def test_resolve_reads_scoped_effective_name_verbatim(tmp_path):
    """The redirect URI is READ, never derived from the plugin name."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload("plg-fin.gmail--oauth"))

    route = make_cb(spool, root).resolve()
    assert route.effective == "plg-fin.gmail--oauth"
    assert route.redirect_uri.endswith("/callback/plg-fin.gmail--oauth")


def test_resolve_missing_index_raises_unavailable(tmp_path):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    with pytest.raises(CallbackUnavailable):
        make_cb(spool, root).resolve()


def test_resolve_unavailable_message_is_neutral(tmp_path):
    """Must not guess a cause: casa has five, and the plugin cannot tell them apart."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    with pytest.raises(CallbackUnavailable) as exc:
        make_cb(spool, root).resolve()
    msg = str(exc.value)
    for reason in ("callback_pending_ack", "callback_base_url_invalid",
                   "callback_no_target", "callback_invalid", "callback_spool_error"):
        assert reason in msg


def test_the_reasons_the_route_can_be_closed_are_public_and_named_in_the_text(tmp_path):
    """A plugin's README lists them for the user: it reads them here."""
    from casa_google_signin import casa_callback
    assert casa_callback.REASONS.split(", ") == [
        "callback_pending_ack", "callback_base_url_invalid", "callback_no_target",
        "callback_invalid", "callback_spool_error"]
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    with pytest.raises(CallbackUnavailable) as exc:
        make_cb(spool, root).resolve()
    assert casa_callback.REASONS in str(exc.value)


@pytest.mark.parametrize("payload", [
    {"v": 2, "plugin_dir": "gmail", "callbacks": {}},
    {"v": 1, "plugin_dir": "gmail", "callbacks": {}},
    {"v": 1, "callbacks": {"oauth": {"effective": "e", "redirect_uri": "u"}}},
    {"not": "a payload"},
])
def test_resolve_malformed_index_raises_unavailable(tmp_path, payload):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, payload)
    with pytest.raises(CallbackUnavailable):
        make_cb(spool, root).resolve()


def install_stub_protocol(monkeypatch, tmp_path, calls):
    """Stand in for casa's callback_spool / callback_attempts under lib_dir."""
    spool = types.ModuleType("callback_spool")
    attempts = types.ModuleType("callback_attempts")

    def _validate(obj, expect_hash=None):
        if not isinstance(obj, dict):
            return None
        if obj.get("state_hash") != expect_hash:
            return None
        if obj.get("status") not in ("awaiting_redirect", "result_ready", "done"):
            return None
        if (obj.get("outcome") is not None) != (obj.get("status") == "done"):
            return None
        return obj

    attempts.validate_attempt = _validate
    spool.state_hash = lambda s: hashlib.sha256(s.encode()).hexdigest()
    spool.mint = lambda d, state, meta=None: calls.append(("mint", str(d), state, meta))
    spool.ack = lambda d, h: calls.append(("ack", str(d), h))

    def _collect(d, h):
        calls.append(("collect", str(d), h))
        path = Path(d) / "results" / f"{h}.json"
        rec = json.loads(path.read_text())
        held = Path(d) / "results" / f".collect-{h}-deadbeef"
        path.rename(held)
        return rec, held

    spool.collect = _collect
    monkeypatch.setitem(sys.modules, "callback_spool", spool)
    monkeypatch.setitem(sys.modules, "callback_attempts", attempts)


def write_attempt(spool_dir: Path, h: str, **over):
    rec = {"state_hash": h, "minted_ts": 100.0, "status": "result_ready",
           "outcome": None, "claimed": False, "meta": None}
    rec.update(over)
    d = spool_dir / "attempts"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{h}.json").write_text(json.dumps(rec))


H1 = "1" * 64
H2 = "2" * 64
H3 = "3" * 64


def test_attempts_skips_ack_tokens_and_invalid(tmp_path, monkeypatch):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    sd = spool / "gmail"
    write_attempt(sd, H1)
    (sd / "attempts" / f".ack-{H2}").write_text("")
    (sd / "attempts" / f"{H3}.json").write_text("{not json")

    got = make_cb(spool, root).attempts()
    assert [r["state_hash"] for r in got] == [H1]


def test_attempts_skips_schema_invalid_record(tmp_path, monkeypatch):
    """Parseable is not valid: hash must bind to the filename."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    write_attempt(spool / "gmail", H1, state_hash=H2)   # mismatched hash

    assert make_cb(spool, root).attempts() == []


def test_attempts_orders_newest_first_null_oldest_hash_breaks_ties(tmp_path, monkeypatch):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    sd = spool / "gmail"
    write_attempt(sd, H1, minted_ts=None)
    write_attempt(sd, H2, minted_ts=500.0)
    write_attempt(sd, H3, minted_ts=500.0)

    got = [r["state_hash"] for r in make_cb(spool, root).attempts()]
    assert got == [H3, H2, H1]      # 500/H3 > 500/H2 > None(0.0)/H1


def test_mint_and_ack_delegate_to_casa(tmp_path, monkeypatch):
    calls = []
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, calls)

    cb = make_cb(spool, root)
    cb.mint("state-xyz", {"kind": "gmail-oauth", "v": 1})
    cb.ack(H1)
    assert ("mint", str(spool / "gmail"), "state-xyz", {"kind": "gmail-oauth", "v": 1}) in calls
    assert ("ack", str(spool / "gmail"), H1) in calls


def test_held_reads_surviving_collect_journal(tmp_path, monkeypatch):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    results = spool / "gmail" / "results"
    results.mkdir(parents=True)
    (results / f".collect-{H1}-abc").write_text(json.dumps({"query": [["code", "c1"]]}))

    assert make_cb(spool, root).held(H1) == {"query": [["code", "c1"]]}


def test_held_returns_none_when_absent(tmp_path, monkeypatch):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    (spool / "gmail" / "results").mkdir(parents=True)

    assert make_cb(spool, root).held(H1) is None


def test_held_never_returns_another_flows_journal(tmp_path, monkeypatch):
    """A journal is bound to its state hash: another flow's code is never
    handed back, whether or not this flow has a journal of its own."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    results = spool / "gmail" / "results"
    results.mkdir(parents=True)
    (results / f".collect-{H1}-abc").write_text(json.dumps({"query": [["code", "c1"]]}))
    cb = make_cb(spool, root)

    assert cb.held(H2) is None
    (results / f".collect-{H2}-abc").write_text(json.dumps({"query": [["code", "c2"]]}))
    assert cb.held(H2) == {"query": [["code", "c2"]]}
    assert cb.held(H1) == {"query": [["code", "c1"]]}


def test_the_unavailable_text_names_the_product(tmp_path):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    for product in ("Google Calendar", "Gmail"):
        with pytest.raises(CallbackUnavailable) as exc:
            make_cb(spool, root, product=product).resolve()
        assert str(exc.value).startswith(
            f"The {product} authorization callback route is not open.")


def test_callback_unavailable_is_the_errors_module_type():
    assert CallbackUnavailable is errors.CallbackUnavailable


def test_the_product_is_a_required_keyword(tmp_path):
    with pytest.raises(TypeError):
        CasaCallback(str(tmp_path))
    with pytest.raises(TypeError):
        CasaCallback(str(tmp_path), "Example")


def test_collect_returns_the_record_and_leaves_the_journal(tmp_path, monkeypatch):
    calls = []
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, calls)
    results = spool / "gmail" / "results"
    results.mkdir(parents=True)
    (results / f"{H1}.json").write_text(json.dumps({"query": [["code", "c1"]]}))

    cb = make_cb(spool, root)
    assert cb.collect(H1) == {"query": [["code", "c1"]]}
    assert ("collect", str(spool / "gmail"), H1) in calls
    assert cb.held(H1) == {"query": [["code", "c1"]]}


def test_collect_lets_a_missing_result_through(tmp_path, monkeypatch):
    """Casa publishes the attempt a moment before the result lands, so a
    missing result is retryable, never ackable: the caller must see it."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    (spool / "gmail" / "results").mkdir(parents=True)

    with pytest.raises(FileNotFoundError):
        make_cb(spool, root).collect(H1)


def test_attempt_order_sorts_a_missing_mint_time_oldest():
    assert attempt_order({"minted_ts": None, "state_hash": H2}) == (0.0, H2)
    assert attempt_order({"minted_ts": 5, "state_hash": H1}) == (5, H1)
    assert attempt_order({}) == (0.0, "")


def test_casa_lib_dir_is_appended_to_the_path_never_put_first(tmp_path, monkeypatch):
    """/opt/casa holds modules that would shadow the plugin's own `auth` and
    `server` if they came first on the path."""
    install_stub_protocol(monkeypatch, tmp_path, [])
    monkeypatch.setattr(sys, "path", list(sys.path))
    first = sys.path[0]
    lib = str(tmp_path / "casa-lib")
    CasaCallback(str(tmp_path), product="Example", spool_root=str(tmp_path), lib_dir=lib)._protocol()
    assert sys.path[-1] == lib
    assert sys.path[0] == first


def test_resolve_refuses_an_index_of_another_version(tmp_path):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, {**good_payload(), "v": 2})
    with pytest.raises(CallbackUnavailable):
        make_cb(spool, root).resolve()


@pytest.mark.parametrize("field", ["effective", "redirect_uri"])
def test_resolve_refuses_an_empty_callback_name_or_uri(tmp_path, field):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    payload = good_payload()
    payload["callbacks"]["oauth"][field] = ""
    write_index(spool, root, payload)
    with pytest.raises(CallbackUnavailable):
        make_cb(spool, root).resolve()


def test_resolve_refuses_an_empty_plugin_dir(tmp_path):
    """An empty plugin_dir would make the spool root itself the plugin's spool."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, {**good_payload(), "plugin_dir": ""})
    with pytest.raises(CallbackUnavailable):
        make_cb(spool, root).resolve()


@pytest.mark.parametrize("field", ["effective", "redirect_uri"])
@pytest.mark.parametrize("value", [7, ["plg-gmail--oauth"], {"x": 1}])
def test_resolve_refuses_a_callback_name_or_uri_that_is_not_text(tmp_path, field, value):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    payload = good_payload()
    payload["callbacks"]["oauth"][field] = value
    write_index(spool, root, payload)
    with pytest.raises(CallbackUnavailable):
        make_cb(spool, root).resolve()


def test_attempts_never_reads_a_hidden_file(tmp_path, monkeypatch):
    """A hidden name is never an attempt record, whatever its suffix."""
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    install_stub_protocol(monkeypatch, tmp_path, [])
    attempts_mod = sys.modules["callback_attempts"]
    seen = []
    real = attempts_mod.validate_attempt
    attempts_mod.validate_attempt = lambda obj, expect_hash=None: (
        seen.append(expect_hash), real(obj, expect_hash=expect_hash))[1]
    sd = spool / "gmail"
    write_attempt(sd, H1)
    (sd / "attempts" / f".{H2}.json").write_text(json.dumps({"state_hash": H2}))

    assert [r["state_hash"] for r in make_cb(spool, root).attempts()] == [H1]
    assert seen == [H1]


def test_the_spool_root_comes_from_the_environment_when_not_given(tmp_path, monkeypatch):
    spool, root = tmp_path / "spool", tmp_path / "plugin"
    root.mkdir()
    write_index(spool, root, good_payload())
    monkeypatch.setenv("CASA_CALLBACK_SPOOL_ROOT", str(spool))
    route = CasaCallback(str(root), product="Example").resolve()
    assert route.spool_dir == spool / "gmail"
