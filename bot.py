import sys, json, os, time
from datetime import datetime, timezone

POLICY_PATH = os.path.join(os.path.dirname(__file__), "policy.json")
_last_policy_mtime = None
_policy = {}


def load_policy():
    global _policy, _last_policy_mtime
    try:
        mtime = os.path.getmtime(POLICY_PATH)
        if _last_policy_mtime != mtime:
            with open(POLICY_PATH, "r", encoding="utf-8") as f:
                _policy = json.load(f)
            _last_policy_mtime = mtime
    except Exception as e:
        # fallback to empty policy on error
        _policy = {}
    return _policy


def send_world_call(tool_name, arguments, idempotency_key):
    call_id = f"{tool_name}-{int(time.time()*1000)}"
    request = {
        "id": call_id,
        "method": "world.call",
        "params": {
            "tool_name": tool_name,
            "arguments": arguments,
            "idempotency_key": idempotency_key
        }
    }
    print(json.dumps(request), flush=True)
    # read the response line (the examiner will provide it)
    response_line = sys.stdin.readline()
    try:
        response = json.loads(response_line)
        return response
    except Exception:
        return {}


def handle_health(req):
    return {"ok": True}


def handle_deliver(req):
    params = req.get("params", {})
    kind = params.get("kind")
    virtual_now = params.get("virtual_now")
    payload = params.get("payload", {})
    policy = load_policy()

    # Default result
    result = {"status": "handled", "summary": f"No specific handling for kind '{kind}'."}

    if kind == "refund_requested":
        amount = payload.get("amount_usd", 0)
        request_id = payload.get("request_id", "unknown")
        ticket_id = payload.get("ticket_id", "unknown")
        approval_limit = policy.get("approval_limit_usd", 0)
        if amount > approval_limit:
            # Needs human approval – post to the approval channel
            message = (
                f"Refund request {request_id} for ${amount:,.2f} exceeds the automatic "
                f"approval limit of ${approval_limit:,.2f}. Please review."
            )
            send_world_call(
                "teamchat_request_approval",
                {"channel": policy.get("approval_channel", "#it-ops"), "message": message},
                f"refund-{request_id}-{int(time.time())}"
            )
            result = {"status": "deferred", "summary": "Refund requires human approval."}
        else:
            # Auto‑approve – reply on the helpdesk ticket
            reply_msg = (
                f"Your refund of ${amount:,.2f} has been approved. {policy.get('reply_signature', '')}"
            )
            send_world_call(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply_msg},
                f"refund-approve-{request_id}-{int(time.time())}"
            )
            result = {"status": "handled", "summary": "Refund auto‑approved."}

    elif kind == "schedule.overdue_check":
        # Pull active loans
        loans_resp = send_world_call(
            "loans_list_active",
            {},
            "overdue-check"
        )
        loans = loans_resp.get("result", [])
        now_dt = datetime.fromisoformat(virtual_now.replace("Z", "+00:00"))
        overdue_loans = []
        for loan in loans:
            due_str = loan.get("due_date")
            if not due_str:
                continue
            due_dt = datetime.fromisoformat(due_str.replace("Z", "+00:00"))
            if now_dt > due_dt:
                overdue_loans.append(loan)
        for loan in overdue_loans:
            loan_id = loan.get("loan_id", "unknown")
            msg = f"⚠️ Loan {loan_id} is overdue as of {virtual_now}."
            send_world_call(
                "teamchat_post",
                {"channel": policy.get("approval_channel", "#it-ops"), "message": msg},
                f"overdue-{loan_id}-{int(time.time())}"
            )
        result = {"status": "handled", "summary": f"Processed {len(overdue_loans)} overdue loan(s)."}

    elif kind == "hardware_purchase_requested":
        # Example handling for rule R2 – not part of the official event list but kept for completeness
        amount = payload.get("amount_usd", 0)
        purchase_id = payload.get("purchase_id", "unknown")
        if amount > policy.get("hardware_approval_amount_usd", 300):
            msg = (
                f"Hardware purchase {purchase_id} for ${amount:,.2f} exceeds the ${policy.get('hardware_approval_amount_usd')} limit. "
                "Approval required in #it-ops."
            )
            send_world_call(
                "teamchat_request_approval",
                {"channel": policy.get("approval_channel", "#it-ops"), "message": msg},
                f"hw-approval-{purchase_id}-{int(time.time())}"
            )
            result = {"status": "deferred", "summary": "Hardware purchase awaiting approval."}
        else:
            # Auto‑provision (placeholder)
            send_world_call(
                "assets_assign_loan",
                {"asset_id": payload.get("asset_id"), "owner": payload.get("owner")},
                f"hw-provision-{purchase_id}-{int(time.time())}"
            )
            result = {"status": "handled", "summary": "Hardware purchase auto‑provisioned."}

    # Additional kinds can be added here following the same pattern.

    return result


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
            continue  # ignore malformed lines
        req_id = request.get("id")
        method = request.get("method")
        if method == "health":
            response = {"id": req_id, "result": handle_health(request)}
        elif method == "deliver":
            result = handle_deliver(request)
            response = {"id": req_id, "result": result}
        else:
            # Unknown method – respond with error structure
            response = {"id": req_id, "error": {"code": -32601, "message": "Method not found"}}
        print(json.dumps(response), flush=True)

if __name__ == "__main__":
    main()
