# v0.4.0
# { "Depends": "py-genlayer:kzybg95x1gn21dw72m7hyg0maaap04n4nx55j9yt6fkdqxtz6bz0" }

"""
Skybind: a Bluesky identity and post oracle for GenLayer contracts.

Two primitives other contracts can build on:

1. Account binding. A wallet asks for its challenge code (`challenge`), posts it on Bluesky
   from the account it wants to link, and calls `bind(post_url)`. Validators fetch the post and
   bind the wallet to the post author's DID only if the post carries that wallet's current code.
   The code changes after every bind or unbind, so a proof post can never be replayed.
   Contracts then ask `did_of(wallet)` / `wallet_of(did)`: one DID per wallet and one wallet per
   DID, so "one reward per Bluesky account" becomes a single lookup.

2. Post attestation. `attest(post_url)` stores a content-addressed snapshot of any public post:
   author DID, AT URI, CID, text, creation time. Bluesky posts are signed, immutable records, so
   the CID pins exactly what was attested, and other contracts can rely on it after the post is
   deleted.

Consensus: every validator fetches the post itself (public AppView, else the author's own PDS:
both serve the same signed record with the same CID) and must agree on the identical normalized
post. "Not found" is a fact only when every provider says so. No LLM is involved: the value of
the oracle is that it is exact.

Design notes: README.md.
"""

import datetime
import json
import re
from dataclasses import dataclass

import genlayer as gl
from genlayer.types import *
from genlayer.types import Keccak256
from genlayer.storage import DynArray, TreeMap


ERROR_EXPECTED = "[EXPECTED]"
ERROR_EXTERNAL = "[EXTERNAL]"
ERROR_TRANSIENT = "[TRANSIENT]"
ERROR_LLM = "[LLM_ERROR]"

MAX_RESPONSE_BYTES = 2_000_000
MAX_TEXT = 3_000
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; Skybind/1; +https://github.com/moltaphet/Skybind)"}
APPVIEW = "https://public.api.bsky.app/xrpc"
ENTRYWAY = "https://bsky.social/xrpc"
PLC = "https://plc.directory"
POST_COLLECTION = "app.bsky.feed.post"
NOT_FOUND_ERRORS = ("NotFound", "RecordNotFound", "HandleNotFound")

HANDLE_RE = re.compile(r"^(?=.{3,253}$)[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
DID_RE = re.compile(r"^did:(plc:[a-z2-7]{24}|web:[a-z0-9.-]{3,253})$")
RKEY_RE = re.compile(r"^[A-Za-z0-9._:~-]{1,64}$")
URL_RE = re.compile(r"^https://(?:www\.)?bsky\.app/profile/([^/?#]+)/post/([^/?#]+)/?(?:[?#].*)?$")
AT_RE = re.compile(r"^at://([^/]+)/app\.bsky\.feed\.post/([^/?#]+)$")

KIND_MISSING = "missing"
KIND_FOUND = "found"


@gl.storage.allow
@dataclass
class Binding:
    wallet: Address
    did: str
    handle: str                    # as linked; handles can change, the DID cannot
    proof_uri: str
    proof_cid: str
    bound_at: u256


@gl.storage.allow
@dataclass
class Attestation:
    uri: str
    cid: str
    did: str
    text: str
    text_hash: str
    created_at: str                # as the author's record says
    attested_at: u256
    attested_by: Address


def _now() -> int:
    """Transaction time in unix seconds from `gl.message.raw["datetime"]`."""
    raw = str(gl.message.raw["datetime"]).strip().replace("Z", "+00:00")
    dt = datetime.datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return int(dt.timestamp())


def _expect(cond: bool, msg: str) -> None:
    if not cond:
        raise gl.vm.UserError(f"{ERROR_EXPECTED} {msg}")


def _error_text(err) -> str:
    if isinstance(err, gl.vm.UserError):
        return err.data if isinstance(err.data, str) else str(err.data)
    if isinstance(err, gl.vm.VMError):
        return err.message
    return ""


def _addr_hex(addr: Address) -> str:
    return addr.as_hex.lower()


def parse_post_url(url: str) -> tuple:
    """(actor, rkey) from a bsky.app post link or an at:// URI. The actor is a handle or a DID."""
    url = str(url or "").strip()
    m = URL_RE.match(url) or AT_RE.match(url)
    _expect(m is not None, "link must look like https://bsky.app/profile/<handle>/post/<id>")
    actor, rkey = m.group(1).lower(), m.group(2)
    if actor.startswith("did:"):
        actor = m.group(1)  # DIDs keep their case
        _expect(bool(DID_RE.match(actor)), "unsupported DID in the link")
    else:
        _expect(bool(HANDLE_RE.match(actor)), "invalid handle in the link")
    _expect(bool(RKEY_RE.match(rkey)), "invalid post id in the link")
    return actor, rkey


def post_from_record(uri: str, cid: str, record) -> dict:
    """Normalize one app.bsky.feed.post record. Both providers serve the same record, so this
    is identical for every validator whichever provider it reached."""
    if not isinstance(record, dict):
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} post record missing")
    links, tags = set(), set()
    for facet in record.get("facets") or []:
        for f in (facet or {}).get("features") or []:
            kind = str((f or {}).get("$type", ""))
            if kind.endswith("#link") and f.get("uri"):
                links.add(str(f["uri"])[:300])
            elif kind.endswith("#tag") and f.get("tag"):
                tags.add(str(f["tag"]).lower()[:64])
    for t in record.get("tags") or []:
        tags.add(str(t).lower()[:64])
    embed = record.get("embed") or {}
    for e in (embed, embed.get("media") or {}):
        ext = (e or {}).get("external") or {}
        if isinstance(ext, dict) and ext.get("uri"):
            links.add(str(ext["uri"])[:300])
    parent = ((record.get("reply") or {}).get("parent") or {}).get("uri", "")
    return {
        "uri": str(uri), "cid": str(cid), "text": str(record.get("text", ""))[:3_000],
        "created_at": str(record.get("createdAt", ""))[:40],
        "links": sorted(links), "tags": sorted(tags), "parent": str(parent),
    }


class _NotFound(Exception):
    pass


def _get_json(url: str, label: str):
    try:
        res = gl.nondet.web.get(url, headers=HEADERS)
    except gl.vm.UserError:
        raise
    except Exception:
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} {label} unreachable")
    body = res.body or b""
    if len(body) > MAX_RESPONSE_BYTES:
        raise gl.vm.UserError(f"{ERROR_EXTERNAL} {label} response too large")
    if res.status in (404, 410):
        raise _NotFound(f"{label} returned {res.status}")
    try:
        data = json.loads(body.decode("utf-8")) if body else {}
    except (ValueError, UnicodeDecodeError):
        data = None
    if res.status == 400 and isinstance(data, dict):
        err, msg = str(data.get("error", "")), str(data.get("message", ""))
        if err in NOT_FOUND_ERRORS or "Unable to resolve handle" in msg:
            raise _NotFound(f"{label}: {err or msg}")
    if res.status != 200:
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} {label} returned {res.status}")
    if not isinstance(data, dict):
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} {label} returned malformed JSON")
    return data


def _first_answer(attempts: list, what: str):
    """attempts: [(host, fn)]. The first provider that answers wins. "Not found" from EVERY
    provider is a fact; not found from one and an outage at another stays [TRANSIENT]."""
    failures, missing = [], 0
    for host, fn in attempts:
        try:
            return fn(), host
        except _NotFound as e:
            missing += 1
            failures.append(f"{host}: {e}")
        except gl.vm.UserError as e:
            text = _error_text(e)
            if not (text.startswith(ERROR_TRANSIENT) or text.startswith(ERROR_EXTERNAL)):
                raise
            failures.append(f"{host}: {text.split('] ', 1)[-1]}")
    if missing == len(attempts):
        raise _NotFound(f"{what} not found")
    raise gl.vm.UserError(f"{ERROR_TRANSIENT} {what}: every provider failed ({'; '.join(failures)})"[:300])


def _resolve_did(actor: str) -> tuple:
    if actor.startswith("did:"):
        return actor, "link"

    def via(base: str):
        did = str(_get_json(f"{base}/com.atproto.identity.resolveHandle?handle={actor}", "handle").get("did", ""))
        if not DID_RE.match(did):
            raise gl.vm.UserError(f"{ERROR_TRANSIENT} handle resolved to an invalid DID")
        return did

    return _first_answer([("public.api.bsky.app", lambda: via(APPVIEW)),
                          ("bsky.social", lambda: via(ENTRYWAY))], "Bluesky account")


def _at_uri(did: str, rkey: str) -> str:
    return f"at://{did}/{POST_COLLECTION}/{rkey}"


def _pds_endpoint(did: str) -> str:
    if did.startswith("did:plc:"):
        doc = _get_json(f"{PLC}/{did}", "plc directory")
    else:
        doc = _get_json(f"https://{did.removeprefix('did:web:')}/.well-known/did.json", "did:web document")
    for svc in doc.get("service") or []:
        if isinstance(svc, dict) and str(svc.get("id", "")).endswith("#atproto_pds"):
            endpoint = str(svc.get("serviceEndpoint", "")).rstrip("/")
            if endpoint.startswith("https://"):
                return endpoint
    raise gl.vm.UserError(f"{ERROR_TRANSIENT} no PDS listed for {did}")


def _validator_on_leader_error(leaders_res, leader_fn) -> bool:
    leader_msg = _error_text(leaders_res)
    try:
        leader_fn()
        return False
    except gl.vm.UserError as e:
        mine = _error_text(e)
        if mine.startswith(ERROR_EXPECTED) or mine.startswith(ERROR_EXTERNAL):
            return mine == leader_msg
        if mine.startswith(ERROR_TRANSIENT) and leader_msg.startswith(ERROR_TRANSIENT):
            return True
        return False
    except Exception:
        return False


def _post_appview(did: str, rkey: str) -> dict:
    data = _get_json(f"{APPVIEW}/app.bsky.feed.getPosts?uris={_at_uri(did, rkey)}", "appview post")
    posts = data.get("posts")
    if not isinstance(posts, list):
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} appview answered without posts")
    if not posts:
        raise _NotFound("appview has no such post")
    p = posts[0]
    if (p.get("author") or {}).get("did") != did:
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} appview returned another author")
    return post_from_record(p.get("uri", ""), p.get("cid", ""), p.get("record"))


def _post_pds(did: str, rkey: str) -> dict:
    data = _get_json(f"{_pds_endpoint(did)}/xrpc/com.atproto.repo.getRecord?repo={did}&collection={POST_COLLECTION}&rkey={rkey}",
                     "pds record")
    return post_from_record(data.get("uri", _at_uri(did, rkey)), data.get("cid", ""), data.get("value"))


def fetch_post(actor: str, rkey: str) -> tuple:
    """(outcome, providers). outcome: {"kind": "missing", "reason"} or {"kind": "found", "did", "post"}."""
    used = {}
    try:
        did, used["account"] = _resolve_did(actor)
        post, used["post"] = _first_answer([
            ("public.api.bsky.app", lambda: _post_appview(did, rkey)),
            ("author's PDS", lambda: _post_pds(did, rkey)),
        ], "post")
    except _NotFound as e:
        return {"kind": KIND_MISSING, "reason": "account not found" if "account" in str(e) else "post not found"}, used
    if not post["cid"].startswith("baf"):
        raise gl.vm.UserError(f"{ERROR_TRANSIENT} post served without a CID")
    return {"kind": KIND_FOUND, "did": did, "post": post}, used


def same_outcome(leader, mine: dict) -> bool:
    """Exact equivalence: the same DID and the same normalized signed record (CID included)."""
    if not isinstance(leader, dict) or leader.get("kind") != mine["kind"]:
        return False
    if mine["kind"] == KIND_MISSING:
        return leader.get("reason") == mine["reason"]
    return leader.get("did") == mine["did"] and leader.get("post") == mine["post"]


def text_hash(text: str) -> str:
    h = Keccak256()
    h.update(text.encode("utf-8"))
    return "0x" + h.digest().hex()


def challenge_code(wallet_hex: str, nonce: int) -> str:
    h = Keccak256()
    h.update(f"skybind:{wallet_hex.lower()}:{int(nonce)}".encode())
    return "skybind-" + h.digest().hex()[:10]


def _observe(actor: str, rkey: str) -> dict:
    """Run the fetch under consensus and return the agreed outcome."""
    def leader_fn() -> dict:
        outcome, used = fetch_post(actor, rkey)
        return {**outcome, "providers": used}

    def validator_fn(leaders_res) -> bool:
        if not isinstance(leaders_res, gl.vm.Return):
            return _validator_on_leader_error(leaders_res, leader_fn)
        mine, _ = fetch_post(actor, rkey)
        return same_outcome(leaders_res.calldata, mine)

    return gl.vm.run_nondet(leader_fn, validator_fn)


class Skybind(gl.contract.Contract):
    bindings: TreeMap[str, Binding]          # wallet hex -> binding
    wallet_by_did: TreeMap[str, str]         # did -> wallet hex
    nonces: TreeMap[str, u256]               # wallet hex -> nonce (bumps on bind/unbind)
    attestations: TreeMap[u256, Attestation]
    attestation_by_uri: TreeMap[str, u256]
    next_attestation: u256
    binding_count: u256

    def __init__(self):
        self.next_attestation = u256(1)
        self.binding_count = u256(0)

    # ------------------------------------------------------------------ writes

    @gl.public.write
    def bind(self, post_url: str) -> str:
        """Link the sender to the author of `post_url`, which must contain the sender's current
        challenge code. Replaces any earlier link of this wallet or of that account."""
        actor, rkey = parse_post_url(post_url)
        wallet = _addr_hex(gl.message.sender_address)
        code = challenge_code(wallet, int(self.nonces.get(wallet, u256(0))))
        r = _observe(actor, rkey)
        _expect(r["kind"] == KIND_FOUND, r.get("reason", "post not found"))
        post = r["post"]
        _expect(code in post["text"], f"the post does not contain your challenge code {code}")
        did = str(r["did"])

        previous_wallet = self.wallet_by_did.get(did, "")
        if previous_wallet and previous_wallet != wallet:
            del self.bindings[previous_wallet]          # the account moves to the wallet that proved it now
            self._bump(previous_wallet)
            self.binding_count = u256(int(self.binding_count) - 1)
        old = self.bindings.get(wallet)
        if old is not None:
            if old.did != did:
                del self.wallet_by_did[old.did]
            self.binding_count = u256(int(self.binding_count) - 1)
        self.bindings[wallet] = Binding(wallet=gl.message.sender_address, did=did,
                                        handle="" if actor.startswith("did:") else actor,
                                        proof_uri=post["uri"], proof_cid=post["cid"], bound_at=u256(_now()))
        self.wallet_by_did[did] = wallet
        self.binding_count = u256(int(self.binding_count) + 1)
        self._bump(wallet)
        return did

    @gl.public.write
    def unbind(self) -> None:
        wallet = _addr_hex(gl.message.sender_address)
        old = self.bindings.get(wallet)
        _expect(old is not None, "this wallet is not linked")
        del self.wallet_by_did[old.did]
        del self.bindings[wallet]
        self.binding_count = u256(int(self.binding_count) - 1)
        self._bump(wallet)

    @gl.public.write
    def attest(self, post_url: str) -> int:
        """Store a content-addressed snapshot of a public post. Idempotent per post."""
        actor, rkey = parse_post_url(post_url)
        r = _observe(actor, rkey)
        _expect(r["kind"] == KIND_FOUND, r.get("reason", "post not found"))
        post = r["post"]
        existing = int(self.attestation_by_uri.get(post["uri"], u256(0)))
        if existing:
            return existing
        aid = int(self.next_attestation)
        self.next_attestation = u256(aid + 1)
        self.attestations[u256(aid)] = Attestation(
            uri=post["uri"], cid=post["cid"], did=str(r["did"]), text=post["text"][:MAX_TEXT],
            text_hash=text_hash(post["text"]), created_at=post["created_at"], attested_at=u256(_now()),
            attested_by=gl.message.sender_address,
        )
        self.attestation_by_uri[post["uri"]] = u256(aid)
        return aid

    def _bump(self, wallet: str) -> None:
        self.nonces[wallet] = u256(int(self.nonces.get(wallet, u256(0))) + 1)

    # ------------------------------------------------------------------ views

    @gl.public.view
    def challenge(self, wallet: str) -> str:
        """The code `wallet` must post to bind (or re-bind) an account right now."""
        w = str(wallet).lower()
        return challenge_code(w, int(self.nonces.get(w, u256(0))))

    @gl.public.view
    def did_of(self, wallet: str) -> str:
        b = self.bindings.get(str(wallet).lower())
        return b.did if b is not None else ""

    @gl.public.view
    def wallet_of(self, did: str) -> str:
        return self.wallet_by_did.get(str(did), "")

    @gl.public.view
    def get_binding(self, wallet: str) -> dict:
        b = self.bindings.get(str(wallet).lower())
        if b is None:
            return {}
        return {"wallet": b.wallet.as_hex, "did": b.did, "handle": b.handle, "proof_uri": b.proof_uri,
                "proof_cid": b.proof_cid, "bound_at": int(b.bound_at)}

    @gl.public.view
    def get_attestation(self, attestation_id: int) -> dict:
        _expect(0 < int(attestation_id) < int(self.next_attestation), "unknown attestation")
        a = self.attestations[u256(int(attestation_id))]
        return {"id": int(attestation_id), "uri": a.uri, "cid": a.cid, "did": a.did, "text": a.text,
                "text_hash": a.text_hash, "created_at": a.created_at, "attested_at": int(a.attested_at),
                "attested_by": a.attested_by.as_hex}

    @gl.public.view
    def attestation_of(self, at_uri: str) -> int:
        return int(self.attestation_by_uri.get(str(at_uri), u256(0)))

    @gl.public.view
    def stats(self) -> dict:
        return {"bindings": int(self.binding_count), "attestations": int(self.next_attestation) - 1}

    @gl.public.view
    def get_time(self) -> int:
        return _now()
