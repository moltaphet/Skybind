"""A small, careful Studio client shared by the live scripts.

Lessons from earlier live runs are built in: studio-dev limits each IP to 30 requests a minute
and 500 an hour, so waits sleep on the local clock (Studio's clock tracks real time) instead of
polling; dropped sends are resent only after checking the chain; transient errors back off 60 s.
"""
import time

from genlayer_py import create_client
from genlayer_py.chains import studio_devnet, studionet
from genlayer_py.transactions import is_successful

from fees import generic, transfer_fees

GEN = 10**18
TRANSIENT = ("Rate limit", "rate limit", "Internal error", "Connection", "timed out", "Max retries",
             "RemoteDisconnected", "429", "502", "503")
CHAINS = {"studio-dev": studio_devnet, "studionet": studionet}


class Studio:
    def __init__(self, network: str, account, address: str | None = None):
        self.c = create_client(chain=CHAINS[network], account=account)
        self.account = account
        self.address = address

    def retry(self, fn, tries=60):
        for i in range(tries):
            try:
                return fn()
            except Exception as e:
                if i == tries - 1 or not any(w in str(e) for w in TRANSIENT):
                    raise
                print("  waiting 60 s:", str(e)[:100], flush=True)
                time.sleep(60)

    def view(self, fn, *args):
        return self.retry(lambda: self.c.read_contract(address=self.address, function_name=fn, args=list(args),
                                                       account=self.account))

    def balance(self, who) -> int:
        w3 = self.c.w3
        return int(self.retry(lambda: w3.eth.get_balance(w3.to_checksum_address(who))))

    def fund(self, who, amount: int) -> None:
        self.retry(lambda: self.c.fund_account(who, amount))

    def deploy(self, code: str) -> str:
        tx = self.retry(lambda: self.c.deploy_contract(account=self.account, code=code, args=[],
                                                       fees=self.retry(lambda: generic(self.c))))
        r = self.retry(lambda: self.c.wait_for_transaction_receipt(transaction_hash=tx, interval=8000, retries=120))
        self.address = r["data"]["contract_address"]
        return self.address

    def fees_generic(self):
        return self.retry(lambda: generic(self.c))

    def fees_transfer(self, recipients):
        return self.retry(lambda: transfer_fees(self.c, recipients))

    def send(self, who, fn, args, value=0, fees=None, landed=None, wait="decided"):
        """Write with fees. Returns the receipt when it succeeded, else None. A dropped connection
        is resent only if `landed()` says the first send did not land."""
        tx = None
        for attempt in range(5):
            f = fees() if fees else self.fees_generic()
            try:
                tx = self.c.write_contract(account=who, address=self.address, function_name=fn, args=args,
                                           value=value, fees=f)
                break
            except Exception as e:
                if landed is None or not any(w in str(e) for w in TRANSIENT) or attempt == 4:
                    raise
                print(fn, "send dropped, checking chain:", str(e)[:120], flush=True)
                time.sleep(90)
                if self.retry(landed):
                    print(fn, args[:2], "landed on the first send", flush=True)
                    return {"landed": True}
        r = self.retry(lambda: self.c.wait_for_transaction_receipt(transaction_hash=tx, wait_until=wait,
                                                                   interval=10000, retries=180))
        ok = is_successful(r)
        print(fn, args[:2], tx, "OK" if ok else f"FAILED {result_name(r)}", flush=True)
        return r if ok else None

    def until(self, ts: int) -> None:
        time.sleep(max(0, ts - time.time()) + 5)
        while self.view("get_time") <= ts:
            time.sleep(30)


def result_name(receipt) -> str:
    try:
        return str(receipt.get("result_name") or receipt.get("data", {}).get("result_name") or receipt.get("status_name"))
    except Exception:
        return "?"
