"""Outbox dispatcher: turns pending outbox_events rows into signed webhooks.

Every state change writes its event row in the same SQLite transaction as the
change itself (transactional outbox). Delivery uses outbox.WebhookSender, so
retries reuse the same X-Idempotency-Key and body for receiver-side dedupe.
"""
import json

from outbox import WebhookSender

from .store import default_store


class EventDispatcher:
    def __init__(self, sender, store=None):
        self.sender = sender
        self._store = store

    @property
    def store(self):
        return self._store or default_store()

    def deliver_pending(self, limit=100):
        results = []
        for row in self.store.pending_events(limit):
            event = json.loads(row["payload"])
            res = self.sender.send(event, idempotency_key=row["idempotency_key"])
            self.store.mark_event(row["id"], res)
            results.append({
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "ok": res["ok"],
                "status": res["status"],
                "attempts": res["attempts"],
                "idempotency_key": res["idempotency_key"],
            })
        return results


def make_dispatcher(url, secret, store=None, client=None, **sender_kw):
    sender = WebhookSender(url=url, secret=secret, client=client, **sender_kw)
    return EventDispatcher(sender, store=store)


def main():
    """CLI: deliver pending outbox events once. Env: CLAW_WEBHOOK_URL, CLAW_WEBHOOK_SECRET."""
    import os
    import sys

    url = os.environ.get("CLAW_WEBHOOK_URL")
    secret = os.environ.get("CLAW_WEBHOOK_SECRET")
    if not url or not secret:
        print("CLAW_WEBHOOK_URL and CLAW_WEBHOOK_SECRET are required", file=sys.stderr)
        return 2
    disp = make_dispatcher(url, secret)
    results = disp.deliver_pending()
    print(json.dumps({"dispatched": len(results), "results": results}, ensure_ascii=False))
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    import sys
    sys.exit(main())
