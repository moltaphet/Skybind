"""Fees for Plaudit writes (Consensus v0.6: every deploy and write carries fees).

`judge` (when it accepts) and `close_quest` send GEN with `Account.emit_transfer`, an external
message paid from the transaction's message budget. Each recipient needs an allocation, or the VM
stops with `fee below_minimum`. For `judge` the only possible recipient is the member; for
`close_quest`, `close_plan(quest_id)` lists them. An unused allocation is refunded.
"""
from genlayer_py.transactions.fees import encode_external_message_fee_params

FEE_KEYS = ("distribution", "messageAllocations", "feeValue")
TRANSFER_GAS = 100_000          # a plain value send, with room; the unused part is refunded


def generic(client) -> dict:
    e = client.estimate_transaction_fees()
    return {k: e[k] for k in FEE_KEYS if k in e}


def transfer_fees(client, recipients: list) -> dict:
    policy = client.estimate_transaction_fees()["policy"]
    price = int(policy["receiptGasPrice"]) * 12 // 10      # 20% headroom over the live price
    budget = TRANSFER_GAS * price
    allocations = [{
        "messageType": "external", "onAcceptance": False, "recipient": r, "budget": budget,
        "feeParams": encode_external_message_fee_params({"gasLimit": TRANSFER_GAS, "maxGasPrice": price}),
    } for r in recipients]
    e = client.estimate_transaction_fees({"totalMessageFees": budget * len(recipients), "messageAllocations": allocations})
    return {k: e[k] for k in FEE_KEYS if k in e}
