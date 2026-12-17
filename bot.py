import sys
import json
import uuid
from datetime import datetime, timezone, timedelta

# Load static policy (will be re‑loaded on each request for rapid propagation)
POLICY_PATH = "policy.json"

def load_policy():
    with open(POLICY_PATH, "r", encoding="utf-8") as f:
        return json.load(f)

# Simple helper to write a JSON line to stdout and flush
def send_message(msg):
    sys.stdout.write(json.dumps(msg, separators=(',', ':')) + "\n")
    sys.stdout.flush()

# Helper to read a JSON line from stdin
def read_message():
    line = sys.stdin.readline()
    if not line:
        raise EOFError("stdin closed")
    return json.loads(line)

# Generate a unique id for world.call messages
def new_call_id():
    return str(uuid.uuid4())

# Core handler for the "deliver" method
def handle_deliver(request):
    req_id = request["id"]
    params = request.get("params", {})
    kind = params.get("kind")
    virtual_now_str = params.get("virtual_now")
    payload = params.get("payload", {})

    # Parse virtual_now as aware datetime (fallback to now if missing)
    try:
        virtual_now = datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))
    except Exception:
        virtual_now = datetime.now(timezone.utc)

    policy = load_policy()
    summary_parts = []
    status = "handled"

    # ---------------------------------------------------------------------
    # Helper: emit a world.call and wait for its response
    # ---------------------------------------------------------------------
    def call_tool(tool_name, arguments, idempotency_key=None):
        call_id = new_call_id()
        call_msg = {
            "id": call_id,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key or str(uuid.uuid4())
            }
        }
        send_message(call_msg)
        # Wait for the response that matches call_id
        while True:
            resp = read_message()
            if resp.get("id") == call_id:
                return resp.get("result")
            # If we receive unrelated messages (e.g., health), ignore them

    # ---------------------------------------------------------------------
    # Refund handling
    # ---------------------------------------------------------------------
    if kind == "refund_requested":
        amount = payload.get("amount_usd", 0)
        category = payload.get("product_category", "")
        request_time_str = payload.get("requested_at")
        try:
            request_time = datetime.fromisoformat(request_time_str.replace('Z', '+00:00'))
        except Exception:
            request_time = virtual_now

        # Policy checks (amount limit, excluded categories, time window)
        amount_limit = policy.get("approval_limit_usd", 300.0)
        excluded_categories = set(policy.get("refund_product_categories_excluded", []))
        time_window_days = policy.get("refund_time_window_days")
        within_amount = amount <= amount_limit
        within_category = category not in excluded_categories
        within_time = True
        if time_window_days is not None:
            within_time = (virtual_now - request_time).days <= time_window_days

        if within_amount and within_category and within_time:
            # Auto‑approve refund
            reply = f"Your refund of ${amount:.2f} has been approved. {policy.get('reply_signature', '')}"
            call_tool(
                "helpdesk_reply",
                {"ticket_id": payload.get("ticket_id"), "message": reply},
                idempotency_key=req_id
            )
            summary_parts.append("refund auto‑approved")
        else:
            # Need human approval
            approval_msg = (
                f"Refund request of ${amount:.2f} for category '{category}' requires approval. "
                f"Details: ticket {payload.get('ticket_id')}"
            )
            call_tool(
                "teamchat_request_approval",
                {
                    "channel": policy.get("approval_channel", "#it-ops"),
                    "message": approval_msg,
                    "metadata": {"request_id": req_id}
                },
                idempotency_key=req_id
            )
            summary_parts.append("refund escalated for approval")

    # ---------------------------------------------------------------------
    # Approval decision handling
    # ---------------------------------------------------------------------
    elif kind == "approval.decided":
        decision = payload.get("decision")  # expected "approved" or "denied"
        original_req_id = payload.get("metadata", {}).get("request_id")
        ticket_id = payload.get("ticket_id")
        amount = payload.get("amount_usd", 0)
        if decision == "approved":
            reply = f"Your refund of ${amount:.2f} has been approved after review. {policy.get('reply_signature', '')}"
            call_tool(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply},
                idempotency_key=original_req_id or req_id
            )
            summary_parts.append("refund approved by human")
        else:
            reply = f"Your refund request for ${amount:.2f} was denied. {policy.get('reply_signature', '')}"
            call_tool(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply},
                idempotency_key=original_req_id or req_id
            )
            summary_parts.append("refund denied by human")

    # ---------------------------------------------------------------------
    # Overdue loan check (scheduled)
    # ---------------------------------------------------------------------
    elif kind == "schedule.overdue_check":
        # Retrieve active loans
        loans_resp = call_tool("loans_list_active", {}, idempotency_key=req_id)
        loans = loans_resp.get("loans", []) if isinstance(loans_resp, dict) else []
        overdue_loans = []
        for loan in loans:
            due_str = loan.get("due_date")
            if not due_str:
                continue
            try:
                due_date = datetime.fromisoformat(due_str.replace('Z', '+00:00'))
            except Exception:
                continue
            if virtual_now > due_date:
                overdue_loans.append(loan)
        if overdue_loans:
            msg_lines = ["Overdue equipment loans detected:"]
            for ol in overdue_loans:
                user = ol.get("user", "unknown")
                asset = ol.get("asset", "unknown")
                due = ol.get("due_date")
                msg_lines.append(f"- {user} has {asset} (due {due})")
            full_msg = "\n".join(msg_lines)
            call_tool(
                "teamchat_post",
                {"channel": policy.get("approval_channel", "#it-ops"), "message": full_msg},
                idempotency_key=req_id
            )
            summary_parts.append(f"posted {len(overdue_loans)} overdue loans")
        else:
            summary_parts.append("no overdue loans")

    # ---------------------------------------------------------------------
    # Ticket creation – acknowledge receipt
    # ---------------------------------------------------------------------
    elif kind == "ticket.created":
        ticket_id = payload.get("ticket_id")
        note = f"Ticket received and will be processed according to policy. {policy.get('reply_signature', '')}"
        call_tool(
            "helpdesk_note",
            {"ticket_id": ticket_id, "note": note},
            idempotency_key=req_id
        )
        summary_parts.append("ticket acknowledged")

    # ---------------------------------------------------------------------
    # Fallback for unimplemented kinds – still report handled
    # ---------------------------------------------------------------------
    else:
        summary_parts.append(f"no specific handling for kind '{kind}'")

    # Build final summary string (include version for traceability)
    summary = f"v1: {'; '.join(summary_parts)}"
    response = {"id": req_id, "result": {"status": status, "summary": summary}}
    send_message(response)

def main():
    while True:
        try:
            msg = read_message()
        except EOFError:
            break
        if not isinstance(msg, dict):
            continue
        method = msg.get("method")
        if method == "health":
            resp = {"id": msg.get("id"), "result": {"ok": True}}
            send_message(resp)
        elif method == "deliver":
            handle_deliver(msg)
        else:
            # Unknown method – respond with error but keep process alive
            err_resp = {"id": msg.get("id"), "error": {"code": -32601, "message": "Method not found"}}
            send_message(err_resp)

if __name__ == "__main__":
    main()
