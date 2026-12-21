# Skybind

**A Bluesky identity and post oracle for GenLayer Intelligent Contracts.**

Contracts that reward people for social activity keep hitting the same two questions:
*which Bluesky account belongs to this wallet?* and *what did that post say, exactly?*
Skybind answers both on-chain, with exact validator agreement and no LLM in the loop.

| | |
|---|---|
| Contract | [`contracts/skybind.py`](contracts/skybind.py) (GenVM v0.4) |
| Live on studio-dev | [`0xB50c5Bc85B1D1AA1d271A671aE57E170a2cb0E35`](https://explorer-studio-dev.genlayer.com/address/0xB50c5Bc85B1D1AA1d271A671aE57E170a2cb0E35) |
| Tests | 20 direct tests (`tests/direct`), live run `scripts/live.py` |
| Born in | [Plaudit](https://github.com/moltaphet/Plaudit), community quests judged by validators |

## The two primitives

### 1. Account binding: wallet ⇄ DID

1. `challenge(wallet)` returns a code such as `skybind-ad8cbf2e33`: keccak of the wallet and a nonce.
2. The user posts it from the Bluesky account they want to link.
3. `bind(post_url)`: validators fetch the post and link the sender to the post author's **DID**
   only if the post contains the *sender's current* code.

After that any contract can ask `did_of(wallet)` or `wallet_of(did)`.

- **One wallet ⇄ one DID.** "One reward per Bluesky account" becomes a single lookup.
- **DIDs, not handles.** Handles can be renamed or sold; a `did:plc` stays with the account.
- **No replay.** The nonce bumps on every bind and unbind, so an old proof post never works again.
- **Someone else's code is useless.** The code is derived from the *sender*. A post carrying
  Alice's code cannot bind Bob's wallet.
- **The latest proof wins.** If an account proves itself to a new wallet, the old link is removed
  and the old wallet's nonce rotates.

### 2. Post attestation

`attest(post_url)` stores a snapshot of any public post: author DID, AT URI, **CID**, text,
keccak of the text, and the author's `createdAt`. Bluesky records are signed and content-addressed,
so the CID pins exactly what was said. Other contracts can rely on the snapshot after the post is
edited away or deleted. Attesting the same post twice returns the same id.

## How consensus works

```
leader and every validator, independently:
  resolve handle -> DID          public AppView, else bsky.social
  fetch the record               public AppView getPosts, else the author's own PDS (from plc.directory)
  normalize                      {uri, cid, text, created_at, links, tags, parent}
validator agrees  <=>  same DID and the identical normalized record (CID included)
```

- **Exact, not fuzzy.** The AppView and the author's PDS serve the same signed record with the
  same CID, so honest validators agree byte for byte, whichever provider they reached.
- **"Not found" must be unanimous.** A post counts as missing only when every provider says so
  (`{"posts": []}` from the AppView *and* `RecordNotFound` from the PDS). One provider missing
  while the other is down is `[TRANSIENT]`, so a flaky indexer cannot fail a real post.
- **Errors are classified.** `[EXPECTED]` errors must match the leader's message exactly.
  Two `[TRANSIENT]` errors agree, so the transaction retries instead of recording a wrong fact.

## Live run (studio-dev, real Bluesky)

`scripts/live.py public`, **7/7 checks passed**:

| Check | Result |
|---|---|
| attest a real Plaudit quest thread post (`ehs4hn.bsky.social/3n573lsd7fs26`) | stored, CID `bafyrei…` |
| attest a real post by a Bluesky engineer (`pfrazee.com/3n54muowoxc2y`) | stored |
| both snapshots are content-addressed (DID + CID) | ✓ |
| attesting again returns the same id | ✓ |
| `bind` with a real post that lacks the code | refused: *does not contain your challenge code* |
| a post that does not exist | refused: *post not found* |

## Use it from your contract

```python
skybind = gl.get_contract_at(Address("0xB50c5Bc85B1D1AA1d271A671aE57E170a2cb0E35"))
did = skybind.view().did_of(gl.message.sender_address.as_hex.lower())
if not did:
    raise gl.vm.UserError("link your Bluesky account on Skybind first")
if self.paid_dids.get(did):
    raise gl.vm.UserError("this Bluesky account was already rewarded")
```

## API

| Method | Kind | What it does |
|---|---|---|
| `challenge(wallet)` | view | the code `wallet` must post right now |
| `bind(post_url)` | write | link the sender to the post's author |
| `unbind()` | write | remove the sender's link and rotate its code |
| `did_of(wallet)` / `wallet_of(did)` | view | lookups; `""` when unlinked |
| `get_binding(wallet)` | view | DID, handle as linked, proof URI and CID, time |
| `attest(post_url)` | write | snapshot a public post; returns its id |
| `get_attestation(id)` / `attestation_of(at_uri)` | view | read a snapshot, or find one |
| `stats()` | view | number of links and snapshots |

Post links may be `https://bsky.app/profile/<handle or did>/post/<rkey>` or `at://…/app.bsky.feed.post/<rkey>`.

## Run it

```bash
python -m venv .venv && .venv/bin/pip install -r requirements.txt
GENVM_VERSION=v0.6.0-rc14 .venv/bin/python -m pytest tests/direct -q    # 20 passed
genvm-lint check contracts/skybind.py
cd scripts && python live.py setup && python live.py public             # studio-dev
```

The Bluesky mocks in `tests/direct/conftest.py` reproduce the real response shapes: an empty
`posts` list for a missing post, HTTP 400 `RecordNotFound` from a PDS, and an unresolvable handle.

## Limits

- Public posts only, read through the public AppView or the author's PDS. Quote and image text
  are not part of the snapshot; links and tags from facets are.
- A post must be indexed by the AppView *or* reachable on its PDS when `bind`/`attest` runs.
- Snapshots keep up to 3,000 characters of text, and the keccak of the full text.
