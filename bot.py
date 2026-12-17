import sys, json, uuid, datetime, os

# ---------------------------------------------------------------------------
# Policy configuration (mirrors the ProductMold policy_params)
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
    "reply_signature": "\u2014 Automated Refund Bot",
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
def now_virtual():
    # Returns a timezone‑aware datetime representing the virtual "now".
    return datetime.datetime.fromisoformat(POLICY["virtual_now"].replace("Z", "+00:00"))

def emit_world_call(tool_name: str, arguments: dict, idempotency_key: str):
    """Emit a world.call JSON‑RPC request and wait for its response.

    The caller must read a single line from stdin that contains the response.
    """
    call_id = str(uuid.uuid4())
    request = {
        "id": call_id,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    sys.stdout.write(json.dumps(request) + "\n")
    sys.stdout.flush()
    # Block until a line is received – the surrounding harness supplies the reply.
    line = sys.stdin.readline()
    if not line:
        return None
    try:
        response = json.loads(line)
    except json.JSONDecodeError:
        return None
    return response

def make_idempotency_key(prefix: str, unique: str) -> str:
    return f"{prefix}:{unique}" if POLICY.get("use_idempotency_key") else None

# ---------------------------------------------------------------------------
# Core request handling
# ---------------------------------------------------------------------------
def handle_health(request: dict) -> dict:
    return {"id": request["id"], "result": {"ok": True}}

def handle_deliver(request: dict) -> dict:
    params = request.get("params", {})
    kind = params.get("kind")
    payload = params.get("payload", {})
    req_id = request["id"]

    # Default response – will be overwritten by each branch as needed.
    response = {"status": "handled", "summary": f"Processed {kind}"}

    if kind == "refund_requested":
        amount = payload.get("amount_usd", 0)
        request_id = payload.get("request_id", str(uuid.uuid4()))
        ticket_id = payload.get("ticket_id")
        # Rule R1 – enforce amount limit.
        if amount > POLICY["approval_limit_usd"]:
            # Needs human approval – Rule R2 (hardware purchase style) uses teamchat.
            msg = f"Refund request {request_id} for ${amount:,.2f} exceeds the automatic limit and requires approval."
            args = {"channel": POLICY["approval_channel"], "message": msg}
            emit_world_call(
                "teamchat_request_approval",
                args,
                make_idempotency_key("refund_approval", request_id)
            )
            response = {"status": "deferred", "summary": f"Escalated refund {request_id} for approval"}
        else:
            # Auto‑approve – send reply and close ticket.
            reply_msg = f"Your refund of ${amount:,.2f} has been approved. {POLICY["reply_signature"]}"
            emit_world_call(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply_msg},
                make_idempotency_key("refund_reply", request_id)
            )
            emit_world_call(
                "helpdesk_set_status",
                {"ticket_id": ticket_id, "status": "closed"},
                make_idempotency_key("refund_status", request_id)
            )
            response = {"status": "handled", "summary": f"Refund {request_id} auto‑approved"}

    elif kind == "loan_assigned":
        # Record the loan start date in a simple in‑memory store.
        loan_id = payload.get("loan_id")
        asset_id = payload.get("asset_id")
        assignee = payload.get("assignee")
        start = now_virtual().isoformat()
        # Store via a mutable global – in a real system this would be persisted.
        LOANS[loan_id] = {"asset_id": asset_id, "assignee": assignee, "start": start}
        response = {"status": "handled", "summary": f"Recorded loan {loan_id}"}

    elif kind == "schedule.overdue_check":
        # Pull active loans, flag overdue ones, and post to #it-ops.
        loans_resp = emit_world_call(
            "loans_list_active",
            {},
            make_idempotency_key("list_loans", "overdue_check")
        )
        overdue = []
        if loans_resp and loans_resp.get("result"):
            for loan in loans_resp["result"].get("loans", []):
                start_str = loan.get("start")
                if not start_str:
                    continue
                start_dt = datetime.datetime.fromisoformat(start_str.replace("Z", "+00:00"))
                age = (now_virtual() - start_dt).days
                if age > POLICY["loan_max_duration_days"]:
                    overdue.append(loan)
        if overdue:
            msgs = [f"Loan {l[\"loan_id\"]} for asset {l[\"asset_id\"]} is overdue by { (now_virtual() - datetime.datetime.fromisoformat(l[\"start\"].replace('Z','+00:00'))).days } days." for l in overdue]
            body = "\n".join(msgs)
            emit_world_call(
                "teamchat_post",
                {"channel": POLICY["approval_channel"], "message": body},
                make_idempotency_key("overdue_post", "schedule")
            )
        response = {"status": "handled", "summary": f"Overdue check completed, {len(overdue)} overdue loans"}

    elif kind == "approval_requested":
        # Generic approval request – forward to teamchat.
        request_id = payload.get("request_id", str(uuid.uuid4()))
        channel = payload.get("channel", POLICY["approval_channel"])
        message = payload.get("message", f"Approval needed for request {request_id}")
        emit_world_call(
            "teamchat_request_approval",
            {"channel": channel, "message": message},
            make_idempotency_key("generic_approval", request_id)
        )
        response = {"status": "deferred", "summary": f"Posted approval request {request_id}"}

    # Additional kinds can be added here following the same pattern.

    return {"id": req_id, "result": response}

# ---------------------------------------------------------------------------
# In‑memory loan store (used only for the overdue check example).
# ---------------------------------------------------------------------------
LOANS = {}

# ---------------------------------------------------------------------------
# Main event loop – reads newline‑delimited JSON RPC requests from stdin.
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
            # Malformed request – ignore or optionally write an error response.
            continue
        method = request.get("method")
        if method == "health":
            resp = handle_health(request)
        elif method == "deliver":
            resp = handle_deliver(request)
        else:
            # Unknown method – respond with an error result.
            resp = {"id": request.get("id"), "error": {"code": -32601, "message": "Method not found"}}
        sys.stdout.write(json.dumps(resp) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
