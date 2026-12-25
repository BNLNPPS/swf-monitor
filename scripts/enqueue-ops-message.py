#!/usr/bin/env python3
"""Send one message to the epicprod ops queue — the cron-friendly trigger.

The cron side of scheduled automation is deliberately trivial: this script
does nothing but enqueue a message for the prod-ops agent, which performs,
logs, and times the actual work (see docs/EPICPROD_OPS_AGENT.md, action-stream
logging). Uses the same ACTIVEMQ_* environment the agents use (source ~/.env).

Usage:
    enqueue-ops-message.py catalog_sync --created-by nightly_cron
    enqueue-ops-message.py association_sweep --created-by backfill --extra days=30
    enqueue-ops-message.py assess_refresh --queue /queue/canary.ops \
        --namespace canary --created-by hourly_cron
    enqueue-ops-message.py payload_canary --queue /queue/canary.ops \
        --namespace canary --extra task=<PCS task> --extra queue=<queue> \
        --extra payload_ref=<branch> --json switches='["EPICPROD_SWITCH_X=1"]'
"""

import argparse
import json
import os
import ssl
import sys
import threading
import time
import uuid

import stomp
from swf_common_lib.queue_routing import send_headers

OPS_QUEUE = os.environ.get("EPICPROD_OPS_QUEUE", "/queue/epicprod.ops")

# The broker's ssl-stomp acceptor closes a connection that sends no STOMP
# frame within 10 seconds (Artemis AMQ224088). stomp.py before 9.0 read and
# wrote one TLS 1.3 socket from two threads, and the CONNECT written while
# the broker's session tickets were being read was sometimes lost (about 4%
# of connects here); 9.0 does all TLS I/O on one thread. The retries remain
# for any transient broker fault, so a scheduled trigger does not silently
# miss its slot (the 2026-07-24 catalog_sync miss).
RETRY_DELAYS = (15, 30, 60)

# A send counts only once the broker's receipt for it has arrived. With
# stomp.py 9.0 a send returns before its frame is written, and a disconnect
# right after it could close the connection first: from 2026-10-21 12:23 ET
# every front_cycle trigger was printed as enqueued and never reached the
# queue, while the agent ran each cycle sent by hand with a receipt.
RECEIPT_TIMEOUT_S = 10


class _ReceiptListener(stomp.ConnectionListener):
    def __init__(self, receipt_id):
        self.receipt_id = receipt_id
        self.received = threading.Event()
        self.error = None

    def on_receipt(self, frame):
        if frame.headers.get('receipt-id') == self.receipt_id:
            self.received.set()

    def on_error(self, frame):
        self.error = frame.headers.get('message') or frame.body or 'ERROR frame'
        self.received.set()


def _connect_and_send(queue, body):
    host = os.getenv('ACTIVEMQ_HOST', 'localhost')
    port = int(os.getenv('ACTIVEMQ_PORT', '61612'))
    conn = stomp.Connection(host_and_ports=[(host, port)], vhost=host,
                            try_loopback_connect=False)
    if os.getenv('ACTIVEMQ_USE_SSL', 'False').lower() == 'true':
        conn.transport.set_ssl(
            for_hosts=[(host, port)],
            ca_certs=os.getenv('ACTIVEMQ_SSL_CA_CERTS') or None,
            ssl_version=ssl.PROTOCOL_TLS_CLIENT,
        )
    receipt_id = f"enqueue-{uuid.uuid4()}"
    listener = _ReceiptListener(receipt_id)
    conn.set_listener('receipt', listener)
    conn.connect(os.getenv('ACTIVEMQ_USER', 'admin'),
                 os.getenv('ACTIVEMQ_PASSWORD', 'admin'), wait=True)
    try:
        conn.send(destination=queue, body=body, receipt=receipt_id,
                  headers=send_headers(queue))
        if not listener.received.wait(RECEIPT_TIMEOUT_S):
            raise TimeoutError(f"no broker receipt within {RECEIPT_TIMEOUT_S} s")
        if listener.error:
            raise RuntimeError(f"broker refused the send: {listener.error}")
    finally:
        conn.disconnect()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('msg_type', help="ops message type, e.g. catalog_sync")
    parser.add_argument('--created-by', default='cron',
                        help="requester recorded in the action stream")
    parser.add_argument('--extra', action='append', default=[],
                        help="extra key=value message fields (int if numeric)")
    parser.add_argument('--json', action='append', default=[], dest='json_fields',
                        help="extra key=<JSON> message fields, for a list or an "
                             "object, e.g. switches='[\"EPICPROD_SWITCH_X=1\"]'")
    parser.add_argument('--queue', default=OPS_QUEUE,
                        help="destination queue (default: the epicprod ops queue)")
    parser.add_argument('--namespace', default='prodops',
                        help="agent namespace stamped on the message")
    args = parser.parse_args()

    msg = {'msg_type': args.msg_type, 'namespace': args.namespace,
           'created_by': args.created_by}
    for item in args.extra:
        key, _, value = item.partition('=')
        if not key or not value:
            sys.exit(f"bad --extra {item!r}, need key=value")
        msg[key] = int(value) if value.isdigit() else value
    for item in args.json_fields:
        key, _, value = item.partition('=')
        try:
            msg[key] = json.loads(value)
        except ValueError as e:
            sys.exit(f"bad --json {item!r}: {e}")
        if not key:
            sys.exit(f"bad --json {item!r}, need key=<JSON>")

    body = json.dumps(msg)
    for attempt, delay in enumerate(RETRY_DELAYS + (None,), start=1):
        try:
            _connect_and_send(args.queue, body)
            break
        except Exception as e:
            print(f"attempt {attempt}/{len(RETRY_DELAYS) + 1} failed: "
                  f"{type(e).__name__}: {e}", file=sys.stderr)
            if delay is None:
                sys.exit(f"giving up: could not enqueue {args.msg_type} "
                         f"to {args.queue}")
            time.sleep(delay)
    print(f"enqueued {args.msg_type} to {args.queue}")


if __name__ == '__main__':
    main()
