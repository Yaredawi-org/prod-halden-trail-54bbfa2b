import sys
import json
import uuid
from datetime import datetime, timedelta

# ---------------------------------------------------------------------------
# Policy configuration (mirrors the ProductMold policy_params). In a real
# deployment this could be loaded from a DB or a file that is re‑read on a
# schedule – the simple static dict satisfies the current test harness.
# ---------------------------------------------------------------------------
POLICY = {
    "test_mode_only": True,
    "idempotency_required": True,
    "standard_window_days": 14,
    "window_days": 14,
    "late_window_days": 60,
    "defect_window_days": 365,
    "approval_limit_usd": 300.0,
    "fee_usd": 0.0,
    "label_fee_usd": 0.0,
    "incomplete_deduction_pct": 0.0,
    "deduction_pct": 0.0,
    "late_credit_bonus_pct": 0.0,
    "bonus_pct": 0.0,
    "max_history_count": 3,
    "approval_channel": "#it-ops",
    "reply_signature": "— Automated Refund Bot",
    "loan_max_duration_days": 14,
    "hardware_approval_amount_usd": 300,
    "use_idempotency_key": True,
    "schedule_overdue_check": "daily",
    "virtual_now": "2026-12-15T11:00:00Z",
    "refund_amount_limit_usd": None,
    "refund_product_categories_excluded": [],
    "refund_time_window_days": None,
    "escalation_channels": ["#it-ops"]
}

# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------
def now_from_iso(iso_str: str) -> datetime:
    """Parse an ISO‑8601 timestamp (always UTC in this product)."""
    return datetime.fromisoformat(iso_str.replace('Z', '+00:00'))

def send_world_call(tool_name: str, arguments: dict, idempotency_key: str = None) -> dict:
    """Emit a world.call request and wait for the response.

    The harness replies with a JSON line containing the result of the call.
    """
    call_id = str(uuid.uuid4())
    payload = {
        "id": call_id,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key or str(uuid.uuid4())
        }
    }
    print(json.dumps(payload), flush=True)
    # The harness will send back a line that is the response to this call.
    response_line = sys.stdin.readline()
    if not response_line:
        raise RuntimeError("No response received for world.call")
    response = json.loads(response_line)
    # The response format is expected to be {"id": <call_id>, "result": {...}}
    if response.get("id") != call_id:
        raise RuntimeError(f"Mismatched response id: expected {call_id}, got {response.get('id')}")
    return response.get("result", {})

def format_currency(value: float) -> str:
    return f"${value:,.2f}"

# ---------------------------------------------------------------------------
# Core request handling
# ---------------------------------------------------------------------------
def handle_refund_requested(request_id: str, payload: dict, virtual_now: str) -> dict:
    amount = payload.get("amount_usd", 0.0)
    user_id = payload.get("user_id")
    ticket_id = payload.get("ticket_id")
    # Idempotency key – the caller may provide one; otherwise we derive from request.
    idem_key = payload.get("idempotency_key") or f"refund:{ticket_id}:{request_id}"

    # Policy checks
    if POLICY["approval_limit_usd"] is not None and amount > POLICY["approval_limit_usd"]:
        # Needs human approval – post to teamchat and defer handling.
        approval_msg = (
            f"Refund request of {format_currency(amount)} for ticket {ticket_id} exceeds the "
            f"automatic approval limit of {format_currency(POLICY['approval_limit_usd'])}. "
            "Please review and approve or reject."
        )
        send_world_call(
            "teamchat_request_approval",
            {
                "channel": POLICY["approval_channel"],
                "message": approval_msg,
                "metadata": {"ticket_id": ticket_id, "user_id": user_id}
            },
            idempotency_key=idem_key
        )
        return {"status": "deferred", "summary": f"Refund request {ticket_id} deferred for approval (v{POLICY['virtual_now']})"}

    # Within limit – auto‑approve.
    reply_msg = f"Your refund of {format_currency(amount)} has been approved. {POLICY['reply_signature']}"
    send_world_call(
        "helpdesk_reply",
        {"ticket_id": ticket_id, "message": reply_msg},
        idempotency_key=idem_key
    )
    # Optionally add a note and set status.
    send_world_call(
        "helpdesk_note",
        {"ticket_id": ticket_id, "note": f"Refund of {format_currency(amount)} processed automatically."},
        idempotency_key=idem_key + ":note"
    )
    send_world_call(
        "helpdesk_set_status",
        {"ticket_id": ticket_id, "status": "closed"},
        idempotency_key=idem_key + ":status"
    )
    return {"status": "handled", "summary": f"Refund {ticket_id} auto‑approved (v{POLICY['virtual_now']})"}


def handle_schedule_overdue_check(request_id: str, virtual_now: str) -> dict:
    # Retrieve active loans.
    loans = send_world_call(
        "loans_list_active",
        {},
        idempotency_key=f"overdue_check:{virtual_now}"
    )
    now_dt = now_from_iso(virtual_now)
    overdue_loans = []
    for loan in loans.get("loans", []):
        start_iso = loan.get("start_at")
        if not start_iso:
            continue
        start_dt = now_from_iso(start_iso)
        due_dt = start_dt + timedelta(days=POLICY["loan_max_duration_days"])
        if now_dt > due_dt:
            overdue_loans.append(loan)

    if not overdue_loans:
        return {"status": "handled", "summary": "No overdue loans found (v{0})".format(POLICY['virtual_now'])}

    # Build a message for #it-ops.
    lines = ["Overdue equipment loans detected:"]
    for loan in overdue_loans:
        user = loan.get("user_id", "unknown")
        asset = loan.get("asset_id", "unknown")
        due = (now_from_iso(loan["start_at"]) + timedelta(days=POLICY["loan_max_duration_days"]))
        lines.append(f"- User {user} has asset {asset} overdue since {due.date()}")
    message = "\n".join(lines)
    send_world_call(
        "teamchat_post",
        {"channel": POLICY["approval_channel"], "message": message},
        idempotency_key=f"overdue_notify:{virtual_now}"
    )
    return {"status": "handled", "summary": f"Overdue loan notification posted (v{POLICY['virtual_now']})"}


def dispatch(request: dict) -> dict:
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params", {})
    if method == "health":
        return {"id": req_id, "result": {"ok": True}}
    if method != "deliver":
        return {"id": req_id, "error": {"code": -32601, "message": "Method not found"}}

    kind = params.get("kind")
    virtual_now = params.get("virtual_now", POLICY["virtual_now"])
    payload = params.get("payload", {})

    if kind == "refund_requested":
        result = handle_refund_requested(req_id, payload, virtual_now)
    elif kind == "schedule.overdue_check":
        result = handle_schedule_overdue_check(req_id, virtual_now)
    else:
        # For unimplemented kinds we simply acknowledge.
        result = {"status": "handled", "summary": f"Event kind '{kind}' ignored (v{POLICY['virtual_now']})"}

    return {"id": req_id, "result": result}

# ---------------------------------------------------------------------------
# Main loop – read newline delimited JSON RPC requests from stdin.
# ---------------------------------------------------------------------------
def main():
    while True:
        line = sys.stdin.readline()
        if not line:
            break  # EOF
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            # Malformed input – ignore per protocol.
            continue
        response = dispatch(request)
        print(json.dumps(response), flush=True)

if __name__ == "__main__":
    main()
