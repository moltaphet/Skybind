"""Skybind direct-mode test helpers (genlayer-test 0.30.x).

Bluesky is mocked with the response shapes captured from the live services: getPosts answers
{"posts": []} for a missing post, a PDS answers HTTP 400 RecordNotFound, handle resolution
answers HTTP 400 with "Unable to resolve handle".
"""
import datetime
import hashlib
import json
import re

import pytest

CONTRACT = "contracts/skybind.py"
T0_TS = int(datetime.datetime(2026, 12, 1, tzinfo=datetime.timezone.utc).timestamp())
PDS = "https://pds.example.host.bsky.network"


def iso(ts: int) -> str:
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def warp(vm, timestamp: str) -> None:
    import sys
    vm.warp(timestamp)
    msg = sys.modules.get("genlayer.message")
    if msg is not None and isinstance(getattr(msg, "raw", None), dict):
        msg.raw["datetime"] = timestamp


def did_for(handle: str) -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz234567"
    return "did:plc:" + "".join(alphabet[b % 32] for b in hashlib.sha256(handle.encode()).digest()[:24])


def make_post(handle: str, rkey: str, text: str) -> dict:
    did = did_for(handle)
    uri = f"at://{did}/app.bsky.feed.post/{rkey}"
    record = {"$type": "app.bsky.feed.post", "createdAt": iso(T0_TS + 60), "langs": ["en"], "text": text}
    return {"handle": handle, "did": did, "rkey": rkey, "uri": uri,
            "cid": "bafyrei" + hashlib.sha256((uri + text).encode()).hexdigest()[:52], "record": record}


def url_of(post: dict, use_did: bool = False) -> str:
    return f"https://bsky.app/profile/{post['did'] if use_did else post['handle']}/post/{post['rkey']}"


def _err(name: str, message: str) -> dict:
    return {"status": 400, "body": json.dumps({"error": name, "message": message})}


def mock_post(vm, post: dict, appview: str = "ok", pds: str = "ok", resolve: bool = True) -> None:
    """appview/pds: "ok", "missing" or "down"."""
    h, did = re.escape(post["handle"]), post["did"]
    resolved = {"status": 200, "body": json.dumps({"did": did})} if resolve else _err("InvalidRequest", "Unable to resolve handle")
    vm.mock_web(rf".*public\.api\.bsky\.app/xrpc/com\.atproto\.identity\.resolveHandle\?handle={h}$", resolved)
    vm.mock_web(rf".*bsky\.social/xrpc/com\.atproto\.identity\.resolveHandle\?handle={h}$",
                resolved if resolve else _err("HandleNotFound", "Unable to resolve handle"))
    vm.mock_web(rf".*plc\.directory/{re.escape(did)}$", {"status": 200, "body": json.dumps(
        {"id": did, "service": [{"id": "#atproto_pds", "type": "AtprotoPersonalDataServer", "serviceEndpoint": PDS}]})})
    view = {"uri": post["uri"], "cid": post["cid"], "author": {"did": did, "handle": post["handle"]},
            "record": post["record"], "likeCount": 3, "indexedAt": post["record"]["createdAt"], "labels": []}
    vm.mock_web(rf".*public\.api\.bsky\.app/xrpc/app\.bsky\.feed\.getPosts\?uris={re.escape(post['uri'])}$",
                {"ok": {"status": 200, "body": json.dumps({"posts": [view]})},
                 "missing": {"status": 200, "body": json.dumps({"posts": []})},
                 "down": {"status": 502, "body": "bad gateway"}}[appview])
    vm.mock_web(rf".*{re.escape(PDS)}/xrpc/com\.atproto\.repo\.getRecord\?repo={re.escape(did)}&collection=app\.bsky\.feed\.post&rkey={post['rkey']}$",
                {"ok": {"status": 200, "body": json.dumps({"uri": post["uri"], "cid": post["cid"], "value": post["record"]})},
                 "missing": _err("RecordNotFound", f"Could not locate record: {post['uri']}"),
                 "down": {"status": 503, "body": "down"}}[pds])


@pytest.fixture
def contract(direct_vm, direct_deploy):
    direct_vm.warp(iso(T0_TS))
    c = direct_deploy(CONTRACT)
    warp(direct_vm, iso(T0_TS))
    return c


