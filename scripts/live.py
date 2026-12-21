"""Skybind live run on studio-dev, against real Bluesky.

  setup         deploy (or reuse runs/live.json), print the owner's challenge code
  public        attest real posts, refuse a post without the code, refuse a missing post
  bind URL      bind the owner wallet with a real post that carries its challenge code,
                then check the code rotated and the old proof can no longer be replayed

The owner key lives in .env as SKYBIND_DEMO_KEY (git-ignored); state in runs/live.json.
"""
import json
import pathlib
import sys

from genlayer_py import create_account

from studio import GEN, Studio

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATE = ROOT / "runs" / "live.json"
ENV = ROOT / ".env"
NETWORK = "studio-dev"

# Real public posts: a Plaudit quest thread and a post by a Bluesky engineer.
ATTEST = [
    "https://bsky.app/profile/ehs4hn.bsky.social/post/3n573lsd7fs26",
    "https://bsky.app/profile/pfrazee.com/post/3n54muowoxc2y",
]
MISSING = "https://bsky.app/profile/pfrazee.com/post/3zzzzzzzzzzzz"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print("CHECK", name, "PASS" if ok else "FAIL", detail, flush=True)


def owner_key() -> str:
    lines = ENV.read_text().splitlines() if ENV.exists() else []
    for line in lines:
        if line.startswith("SKYBIND_DEMO_KEY="):
            return line.split("=", 1)[1].strip()
    key = create_account().key.hex()
    ENV.write_text("\n".join([*lines, f"SKYBIND_DEMO_KEY={key}"]) + "\n")
    return key


owner = create_account(owner_key())
state = json.loads(STATE.read_text()) if STATE.exists() else {}
s = Studio(NETWORK, owner, state.get("contract"))
me = owner.address.lower()


def save():
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2))


def reverted(fn, args, want: str) -> bool:
    """A refused write: the transaction runs but ends in a UserError containing `want`."""
    r = s.c.wait_for_transaction_receipt(
        transaction_hash=s.retry(lambda: s.c.write_contract(account=owner, address=s.address, function_name=fn,
                                                            args=args, fees=s.fees_generic())),
        wait_until="decided", interval=10000, retries=180)
    text = json.dumps(r, default=str)
    return want in text


def phase_setup():
    if not state.get("contract"):
        if s.balance(owner.address) < 5 * GEN:
            s.fund(owner.address, 20 * GEN)
        state["contract"] = s.deploy((ROOT / "contracts" / "skybind.py").read_text())
        save()
    print("contract", state["contract"])
    print("owner", owner.address)
    print("challenge", s.view("challenge", me))


def phase_public():
    for url in ATTEST:
        r = s.send(owner, "attest", [url])
        check(f"attest {url.split('/')[-1]}", r is not None)
    a1, a2 = s.view("get_attestation", 1), s.view("get_attestation", 2)
    check("snapshot 1 is content-addressed", a1["cid"].startswith("baf") and a1["did"].startswith("did:plc:"), a1["uri"])
    check("snapshot 2 is content-addressed", a2["cid"].startswith("baf"), a2["uri"])
    again = s.send(owner, "attest", [ATTEST[0]])
    check("attest is idempotent", again is not None and s.view("stats")["attestations"] == 2)
    check("bind refuses a post without the code", reverted("bind", [ATTEST[1]], "does not contain your challenge code"))
    check("missing post is refused", reverted("attest", [MISSING], "post not found"))
    state["public"] = {"a1": a1, "a2": a2}
    save()


def phase_bind(url: str):
    code = s.view("challenge", me)
    r = s.send(owner, "bind", [url])
    check("bind with the real proof post", r is not None)
    b = s.view("get_binding", me)
    check("wallet -> DID", b.get("did", "").startswith("did:plc:"), b.get("did"))
    check("DID -> wallet", s.view("wallet_of", b.get("did", "")).lower() == me)
    new = s.view("challenge", me)
    check("challenge rotated", new != code, f"{code} -> {new}")
    s.send(owner, "unbind", [])
    check("unbind clears the link", s.view("did_of", me) == "")
    check("the old proof cannot be replayed", reverted("bind", [url], "does not contain your challenge code"))
    state["bind"] = {"url": url, "binding": b, "code": code}
    save()


if __name__ == "__main__":
    phase = sys.argv[1]
    if phase != "setup" and not state.get("contract"):
        sys.exit("run setup first")
    {"setup": phase_setup, "public": phase_public}.get(phase, lambda: phase_bind(sys.argv[2]))()
    if results:
        print(f"{sum(ok for _, ok in results)}/{len(results)} checks passed")
