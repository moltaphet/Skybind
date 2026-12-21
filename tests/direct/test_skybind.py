import pytest

from conftest import did_for, make_post, mock_post, url_of

ALICE, BOB = "alice.bsky.social", "bob.example.com"


def code_for(vm, contract, sender) -> str:
    """The sender's current challenge, read through a helper bind attempt's own message."""
    vm.sender = sender
    return contract.challenge(_hex(sender))


def _hex(account) -> str:
    raw = getattr(account, "as_hex", None) or (account if isinstance(account, str) else "0x" + bytes(account).hex())
    return raw.lower()


def bind(vm, contract, sender, handle, rkey="3lproof", extra="", **mock):
    code = code_for(vm, contract, sender)
    post = make_post(handle, rkey, f"Linking my wallet to Bluesky: {code} {extra}")
    vm.clear_mocks()
    mock_post(vm, post, **mock)
    vm.sender = sender
    return contract.bind(url_of(post)), post


def test_bind_links_wallet_and_did(contract, direct_vm, direct_alice):
    did, post = bind(direct_vm, contract, direct_alice, ALICE)
    me = _hex(direct_alice)
    assert did == did_for(ALICE)
    assert contract.did_of(me) == did and contract.wallet_of(did) == me
    b = contract.get_binding(me)
    assert b["handle"] == ALICE and b["proof_uri"] == post["uri"] and b["proof_cid"] == post["cid"]
    assert contract.stats() == {"bindings": 1, "attestations": 0}


def test_challenge_rotates_so_a_proof_cannot_be_replayed(contract, direct_vm, direct_alice):
    first = code_for(direct_vm, contract, direct_alice)
    _, post = bind(direct_vm, contract, direct_alice, ALICE)
    assert code_for(direct_vm, contract, direct_alice) != first
    direct_vm.sender = direct_alice
    contract.unbind()
    # The same proof post again: it carries the old code.
    direct_vm.clear_mocks()
    mock_post(direct_vm, post)
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("does not contain your challenge code"):
        contract.bind(url_of(post))


def test_post_without_the_code_is_refused(contract, direct_vm, direct_alice):
    post = make_post(ALICE, "3lx", "just a normal post")
    mock_post(direct_vm, post)
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("does not contain your challenge code"):
        contract.bind(url_of(post))
    assert contract.did_of(_hex(direct_alice)) == ""


def test_someone_elses_code_does_not_bind_you(contract, direct_vm, direct_alice, direct_bob):
    """Bob cannot bind Alice's account with a post that carries Alice's code."""
    code = code_for(direct_vm, contract, direct_alice)
    post = make_post(ALICE, "3lalice", f"proof {code}")
    mock_post(direct_vm, post)
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("does not contain your challenge code"):
        contract.bind(url_of(post))


def test_account_moves_to_the_wallet_that_proves_it_last(contract, direct_vm, direct_alice, direct_bob):
    bind(direct_vm, contract, direct_alice, ALICE)
    did, _ = bind(direct_vm, contract, direct_bob, ALICE, rkey="3lproof2")
    assert contract.wallet_of(did) == _hex(direct_bob)
    assert contract.did_of(_hex(direct_alice)) == ""
    assert contract.stats()["bindings"] == 1


def test_rebinding_a_wallet_to_another_account_frees_the_old_one(contract, direct_vm, direct_alice):
    old, _ = bind(direct_vm, contract, direct_alice, ALICE)
    new, _ = bind(direct_vm, contract, direct_alice, BOB, rkey="3lbob")
    assert contract.did_of(_hex(direct_alice)) == new
    assert contract.wallet_of(old) == ""
    assert contract.stats()["bindings"] == 1


def test_unbind(contract, direct_vm, direct_alice):
    did, _ = bind(direct_vm, contract, direct_alice, ALICE)
    direct_vm.sender = direct_alice
    contract.unbind()
    assert contract.did_of(_hex(direct_alice)) == "" and contract.wallet_of(did) == ""
    with direct_vm.expect_revert("not linked"):
        contract.unbind()


def test_bind_through_the_pds_when_the_appview_is_down(contract, direct_vm, direct_alice):
    did, _ = bind(direct_vm, contract, direct_alice, ALICE, appview="down")
    assert did == did_for(ALICE)


def test_did_links_skip_handle_resolution(contract, direct_vm, direct_alice):
    code = code_for(direct_vm, contract, direct_alice)
    post = make_post(ALICE, "3ldid", f"proof {code}")
    mock_post(direct_vm, post, resolve=False)
    direct_vm.sender = direct_alice
    assert contract.bind(url_of(post, use_did=True)) == did_for(ALICE)
    assert contract.get_binding(_hex(direct_alice))["handle"] == ""


# ------------------------------------------------------------------ attest

def test_attest_stores_a_content_addressed_snapshot(contract, direct_vm, direct_bob):
    post = make_post(ALICE, "3lnews", "GenLayer validators agree on non-deterministic results.")
    mock_post(direct_vm, post)
    direct_vm.sender = direct_bob
    aid = contract.attest(url_of(post))
    a = contract.get_attestation(aid)
    assert a["uri"] == post["uri"] and a["cid"] == post["cid"] and a["did"] == did_for(ALICE)
    assert a["text"] == post["record"]["text"] and a["text_hash"].startswith("0x") and len(a["text_hash"]) == 66
    assert a["created_at"] == post["record"]["createdAt"]
    assert contract.attestation_of(post["uri"]) == aid
    assert contract.attest(url_of(post)) == aid          # idempotent
    assert contract.stats()["attestations"] == 1


@pytest.mark.parametrize("appview", ["ok", "down", "missing"])
def test_attest_is_identical_through_either_provider(contract, direct_vm, direct_bob, appview):
    """Both providers serve the same signed record: the stored snapshot must not depend on which
    one a validator reached (an AppView that has not indexed the post yet falls through)."""
    post = make_post(ALICE, "3lsame", "same record, same CID")
    mock_post(direct_vm, post, appview=appview)
    direct_vm.sender = direct_bob
    a = contract.get_attestation(contract.attest(url_of(post)))
    assert (a["uri"], a["cid"], a["text"]) == (post["uri"], post["cid"], post["record"]["text"])


def test_missing_post_is_refused(contract, direct_vm, direct_bob):
    post = make_post(ALICE, "3lgone", "x")
    mock_post(direct_vm, post, appview="missing", pds="missing")
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("post not found"):
        contract.attest(url_of(post))


def test_unknown_account_is_refused(contract, direct_vm, direct_bob):
    post = make_post(ALICE, "3lx", "x")
    mock_post(direct_vm, post, resolve=False)
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("account not found"):
        contract.attest(url_of(post))


def test_missing_on_one_provider_and_down_on_the_other_is_transient(contract, direct_vm, direct_bob):
    post = make_post(ALICE, "3lhalf", "x")
    mock_post(direct_vm, post, appview="missing", pds="down")
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("[TRANSIENT]"):
        contract.attest(url_of(post))


@pytest.mark.parametrize("link, msg", [
    ("https://x.com/a/status/1", "must look like"),
    ("https://bsky.app/profile/nodot/post/3lx", "invalid handle"),
    ("https://bsky.app/profile/did:plc:short/post/3lx", "unsupported DID"),
])
def test_bad_links(contract, direct_vm, direct_bob, link, msg):
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert(msg):
        contract.attest(link)


def test_unknown_attestation(contract):
    import pytest as _p
    from genlayer.vm import UserError  # noqa: F401  (SDK is importable after deploy)
    with _p.raises(Exception):
        contract.get_attestation(5)
