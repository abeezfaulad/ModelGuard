"""Workspace-scoped encrypted webhook outbox and supervised delivery worker."""
from __future__ import annotations
import base64
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import socket
import ssl
import signal
import threading
import sqlite3
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timezone
from urllib.parse import urlsplit
try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except ImportError:
    AESGCM = None

def now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

class NotificationConfigurationError(ValueError):
    pass


class WebhookResponseTooLargeError(RuntimeError):
    """Raised when a webhook response exceeds the bounded read limit."""


def safe_transport_error_category(error: BaseException) -> str:
    """Return a bounded diagnostic code without serializing exception details."""
    while isinstance(error, urllib.error.URLError) and error.reason is not None:
        error = error.reason
    if isinstance(error, socket.gaierror):
        return "dns_resolution_failed"
    if isinstance(error, ssl.SSLCertVerificationError):
        return "tls_verification_failed"
    if isinstance(error, ssl.SSLError):
        return "tls_handshake_failed"
    if isinstance(error, ConnectionRefusedError):
        return "connection_refused"
    if isinstance(error, (TimeoutError, socket.timeout)):
        return "connection_timeout"
    if isinstance(error, WebhookResponseTooLargeError):
        return "response_size_exceeded"
    if isinstance(error, ConnectionError):
        return "connection_failed"
    return "internal_delivery_error"


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS connection that dials a vetted IP without resolving the hostname again."""

    def __init__(self, host, *, pinned_family, pinned_sockaddr, **kwargs):
        super().__init__(host, **kwargs)
        self._pinned_family = pinned_family
        self._pinned_sockaddr = pinned_sockaddr

    def connect(self):
        if self._tunnel_host:
            raise OSError("proxy tunneling is disabled for webhook delivery")
        sock = socket.socket(self._pinned_family, socket.SOCK_STREAM)
        try:
            if self.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                sock.settimeout(self.timeout)
            if self.source_address:
                sock.bind(self.source_address)
            sock.connect(self._pinned_sockaddr)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class NotificationService:
    def __init__(self, database, encryption_key=None, allowed_hosts=None):
        self.key = encryption_key or os.getenv("MODELGUARD_NOTIFICATION_ENCRYPTION_KEY")
        hosts = allowed_hosts if allowed_hosts is not None else os.getenv("MODELGUARD_WEBHOOK_ALLOWED_HOSTS", "")
        self.allowed_hosts = frozenset(x.strip().lower().rstrip(".") for x in hosts.split(",") if x.strip())
        self.db = sqlite3.connect(database, timeout=5, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS notification_destinations(
          destination_id TEXT NOT NULL, workspace_id TEXT NOT NULL, name TEXT NOT NULL,
          endpoint_url TEXT NOT NULL, secret_ciphertext TEXT NOT NULL,
          enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
          minimum_severity TEXT NOT NULL CHECK(minimum_severity IN ('warning','degraded')),
          max_attempts INTEGER NOT NULL, backoff_seconds INTEGER NOT NULL,
          created_at TEXT NOT NULL, created_by TEXT NOT NULL, updated_at TEXT NOT NULL,
          PRIMARY KEY(workspace_id,destination_id));
        CREATE INDEX IF NOT EXISTS idx_notify_dest_workspace ON notification_destinations(workspace_id,enabled);
        CREATE TABLE IF NOT EXISTS notification_outbox(
          delivery_id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, destination_id TEXT NOT NULL,
          alert_id TEXT NOT NULL, payload_json TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('pending','sending','delivered','failed')),
          attempt_count INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL,
          backoff_seconds INTEGER NOT NULL, available_at REAL NOT NULL, lease_until REAL, lease_token TEXT,
          created_at TEXT NOT NULL, updated_at TEXT NOT NULL, delivered_at TEXT,
          receipt_id TEXT, response_status INTEGER, last_error TEXT,
          UNIQUE(workspace_id,destination_id,alert_id),
          FOREIGN KEY(workspace_id,destination_id) REFERENCES notification_destinations(workspace_id,destination_id));
        CREATE INDEX IF NOT EXISTS idx_notify_due ON notification_outbox(status,available_at,lease_until);
        """)
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(notification_outbox)")}
        if "lease_token" not in columns:
            self.db.execute("ALTER TABLE notification_outbox ADD COLUMN lease_token TEXT")
        self.db.commit()

    def _cipher(self):
        if AESGCM is None:
            raise RuntimeError("cryptography is required for encrypted webhook credentials")
        if not self.key:
            raise RuntimeError("MODELGUARD_NOTIFICATION_ENCRYPTION_KEY is required")
        try:
            key = base64.urlsafe_b64decode(self.key.encode("ascii"))
        except Exception as exc:
            raise RuntimeError("notification key must be URL-safe base64") from exc
        if len(key) != 32:
            raise RuntimeError("notification key must decode to exactly 32 bytes")
        return AESGCM(key)

    def _encrypt(self, value):
        nonce = os.urandom(12)
        encrypted = self._cipher().encrypt(nonce, value.encode(), b"modelguard:webhook:v1")
        return base64.urlsafe_b64encode(nonce + encrypted).decode()

    def _decrypt(self, value):
        raw = base64.urlsafe_b64decode(value.encode())
        return self._cipher().decrypt(raw[:12], raw[12:], b"modelguard:webhook:v1").decode()

    def _validated_endpoint(self, url):
        try:
            parsed = urlsplit(url)
            port = parsed.port
            host = parsed.hostname
        except ValueError as exc:
            raise NotificationConfigurationError("invalid webhook endpoint URL") from exc
        if (parsed.scheme != "https" or not host or parsed.username or parsed.password
                or port not in (None, 443) or parsed.query or parsed.fragment):
            raise NotificationConfigurationError(
                "endpoint must be HTTPS on port 443 without embedded credentials, query, or fragment"
            )
        host = host.lower().rstrip(".")
        if host not in self.allowed_hosts:
            raise NotificationConfigurationError("webhook host is not in MODELGUARD_WEBHOOK_ALLOWED_HOSTS")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise NotificationConfigurationError("IP-literal webhook hosts are not allowed")
        try:
            answers = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise NotificationConfigurationError("webhook DNS lookup failed") from exc
        vetted = []
        seen = set()
        for family, socktype, proto, _canonname, sockaddr in answers:
            if family not in (socket.AF_INET, socket.AF_INET6) or socktype != socket.SOCK_STREAM:
                raise NotificationConfigurationError("webhook DNS returned an unsupported address")
            try:
                address = ipaddress.ip_address(sockaddr[0])
            except (ValueError, IndexError, TypeError) as exc:
                raise NotificationConfigurationError("webhook DNS returned an invalid address") from exc
            # Reject mapped IPv6 explicitly; accepting it can blur IPv4 policy checks.
            if (family == socket.AF_INET6 and address.version == 6 and address.ipv4_mapped is not None):
                raise NotificationConfigurationError("webhook host must not resolve to mapped IPv6 addresses")
            if (not address.is_global or address.is_private or address.is_loopback
                    or address.is_link_local or address.is_unspecified
                    or address.is_multicast or address.is_reserved):
                raise NotificationConfigurationError("webhook host must resolve only to public IP addresses")
            key = (family, sockaddr)
            if key not in seen:
                seen.add(key)
                vetted.append((family, sockaddr))
        if not vetted:
            raise NotificationConfigurationError("webhook host has no usable public IP addresses")
        return host, tuple(vetted)

    def validate_url(self, url):
        host, _addresses = self._validated_endpoint(url)
        return host

    def create_destination(self, workspace_id, destination_id, name, endpoint_url, secret,
                           enabled=True, minimum_severity="warning", max_attempts=5, backoff_seconds=30, actor=""):
        self.validate_url(endpoint_url)
        if not all(isinstance(x,str) and x.strip() for x in (workspace_id,destination_id,name,secret,actor)):
            raise NotificationConfigurationError("destination identity, name, secret and actor are required")
        if len(secret)>4096 or len(name)>120 or len(destination_id)>100:
            raise NotificationConfigurationError("destination field exceeds maximum length")
        if type(enabled) is not bool or minimum_severity not in ("warning","degraded"):
            raise NotificationConfigurationError("invalid enabled state or severity")
        if type(max_attempts) is not int or not 1<=max_attempts<=20:
            raise NotificationConfigurationError("max_attempts must be between 1 and 20")
        if type(backoff_seconds) is not int or not 1<=backoff_seconds<=3600:
            raise NotificationConfigurationError("backoff_seconds must be between 1 and 3600")
        stamp=now()
        with self.db:
            self.db.execute("INSERT INTO notification_destinations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (destination_id,workspace_id,name,endpoint_url,self._encrypt(secret),int(enabled),
                 minimum_severity,max_attempts,backoff_seconds,stamp,actor,stamp))

    def list_destinations(self, workspace_id):
        # A destination whose secret has been erased is permanently retired.
        rows=self.db.execute("""SELECT destination_id,name,endpoint_url,enabled,minimum_severity,
            max_attempts,backoff_seconds,created_at,updated_at FROM notification_destinations
            WHERE workspace_id=? AND secret_ciphertext<>'' ORDER BY created_at""",
            (workspace_id,)).fetchall()
        destinations = []
        for row in rows:
            item = dict(row)
            parsed = urlsplit(item["endpoint_url"])
            # Paths may contain provider tokens. Expose only the non-sensitive origin.
            item["endpoint_url"] = f"{parsed.scheme}://{parsed.hostname}"
            destinations.append(item)
        return destinations

    def update_destination(self, workspace_id, destination_id, enabled, minimum_severity, max_attempts, backoff_seconds):
        if type(enabled) is not bool or minimum_severity not in ("warning","degraded"):
            raise NotificationConfigurationError("invalid enabled state or severity")
        if type(max_attempts) is not int or not 1<=max_attempts<=20 or type(backoff_seconds) is not int or not 1<=backoff_seconds<=3600:
            raise NotificationConfigurationError("retry settings are outside allowed bounds")
        with self.db:
            # Secret erasure is terminal; reactivation requires a newly provisioned ID.
            cur=self.db.execute("""UPDATE notification_destinations SET enabled=?,minimum_severity=?,
                max_attempts=?,backoff_seconds=?,updated_at=?
                WHERE workspace_id=? AND destination_id=? AND secret_ciphertext<>''""",
                (int(enabled),minimum_severity,max_attempts,backoff_seconds,now(),workspace_id,destination_id))
        return cur.rowcount==1

    def delete_destination(self, workspace_id, destination_id):
        with self.db:
            cur=self.db.execute("UPDATE notification_destinations SET enabled=0,secret_ciphertext='',updated_at=? WHERE workspace_id=? AND destination_id=?",
                                (now(),workspace_id,destination_id))
        return cur.rowcount==1

    def enqueue_alert(self, workspace_id, alert):
        if alert.get("severity") not in ("warning","degraded"):
            raise NotificationConfigurationError("unsupported alert severity")
        payload=json.dumps(alert,sort_keys=True,separators=(",",":"),allow_nan=False)
        rows=self.db.execute("""SELECT * FROM notification_destinations
            WHERE workspace_id=? AND enabled=1 AND secret_ciphertext<>''""",
            (workspace_id,)).fetchall()
        stamp=now(); created=0
        with self.db:
            for row in rows:
                if row["minimum_severity"]=="degraded" and alert["severity"]!="degraded":
                    continue
                did=str(uuid.uuid5(uuid.NAMESPACE_URL,f"modelguard:{workspace_id}:{row['destination_id']}:{alert['alert_id']}"))
                cur=self.db.execute("""INSERT OR IGNORE INTO notification_outbox
                    (delivery_id,workspace_id,destination_id,alert_id,payload_json,status,attempt_count,
                     max_attempts,backoff_seconds,available_at,created_at,updated_at)
                    VALUES(?,?,?,?,?,'pending',0,?,?,?,?,?)""",
                    (did,workspace_id,row["destination_id"],alert["alert_id"],payload,
                     row["max_attempts"],row["backoff_seconds"],time.time(),stamp,stamp))
                created+=cur.rowcount
        return created

    def list_deliveries(self, workspace_id, limit=100):
        if not 1<=limit<=500: raise ValueError("limit must be between 1 and 500")
        rows=self.db.execute("""SELECT delivery_id,destination_id,alert_id,status,attempt_count,max_attempts,
            created_at,updated_at,delivered_at,receipt_id,response_status,last_error,available_at
            FROM notification_outbox WHERE workspace_id=? ORDER BY created_at DESC LIMIT ?""",
            (workspace_id,limit)).fetchall()
        return [dict(x) for x in rows]

    def retry_delivery(self, workspace_id, delivery_id):
        with self.db:
            cur=self.db.execute("""UPDATE notification_outbox SET status='pending',attempt_count=0,
                available_at=?,lease_until=NULL,last_error=NULL,updated_at=?
                WHERE workspace_id=? AND delivery_id=? AND status='failed'
                AND EXISTS (
                    SELECT 1 FROM notification_destinations AS destination
                    WHERE destination.workspace_id=notification_outbox.workspace_id
                      AND destination.destination_id=notification_outbox.destination_id
                      AND destination.enabled=1 AND destination.secret_ciphertext<>''
                )""",
                (time.time(),now(),workspace_id,delivery_id))
        return cur.rowcount==1

    def _send(self, url, secret, payload, delivery_id):
        # Resolve once for this attempt, reject the whole answer set if any address
        # is non-global, and connect directly to a vetted numeric address.
        # The HTTPS connection still uses the original hostname for SNI and
        # certificate verification; urllib retains it for the HTTP Host header.
        addresses = self._validated_endpoint(url)[1]
        family, sockaddr = addresses[0]
        stamp=str(int(time.time()))
        sig=hmac.new(secret.encode(),f"{stamp}.{payload}".encode(),hashlib.sha256).hexdigest()
        req=urllib.request.Request(url,data=payload.encode(),method="POST",headers={
            "Content-Type":"application/json","User-Agent":"ModelGuard-Webhook/1",
            "X-ModelGuard-Delivery":delivery_id,"X-ModelGuard-Timestamp":stamp,
            "X-ModelGuard-Signature":f"sha256={sig}"})
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self,*args): return None
        class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
            def https_open(handler, request):
                def connection_factory(request_host, **kwargs):
                    return _PinnedHTTPSConnection(
                        request_host, pinned_family=family, pinned_sockaddr=sockaddr, **kwargs
                    )
                return handler.do_open(
                    connection_factory, request, context=handler._context,
                )
        opener=urllib.request.build_opener(
            urllib.request.ProxyHandler({}), NoRedirect(), PinnedHTTPSHandler()
        )
        try:
            with opener.open(req,timeout=8) as response:
                if len(response.read(4097))>4096: raise WebhookResponseTooLargeError("webhook response exceeded the configured limit")
                return response.status,response.headers.get("X-Request-Id") or response.headers.get("X-Delivery-Id")
        except urllib.error.HTTPError as exc:
            return exc.code,None

    def _finish(self,row,success,status,receipt,error,lease_token,terminal=False):
        attempts=row["attempt_count"]+1
        delay=min(3600,row["backoff_seconds"]*(2**min(attempts-1,10)))
        stamp=now()
        with self.db:
            cur = self.db.execute("""UPDATE notification_outbox SET status=?,attempt_count=?,available_at=?,
                lease_until=NULL,lease_token=NULL,updated_at=?,delivered_at=?,receipt_id=?,response_status=?,last_error=?
                WHERE delivery_id=? AND status='sending' AND lease_token=?""",
                ("delivered" if success else "failed" if terminal else "pending",attempts,
                 time.time()+delay,stamp,stamp if success else None,receipt,status,error,row["delivery_id"],lease_token))
        return cur.rowcount == 1

    def deliver_pending(self,limit=10):
        if not 1<=limit<=100: raise ValueError("limit must be between 1 and 100")
        counts={"delivered":0,"retried":0,"failed":0}
        for _ in range(limit):
            instant=time.time()
            lease_token = uuid.uuid4().hex
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                row=self.db.execute("""SELECT * FROM notification_outbox
                    WHERE (status='pending' AND available_at<=?) OR (status='sending' AND lease_until<?)
                    ORDER BY available_at,created_at LIMIT 1""",(instant,instant)).fetchone()
                if row is None: break
                claimed = self.db.execute("UPDATE notification_outbox SET status='sending',lease_until=?,lease_token=?,updated_at=? WHERE delivery_id=?",
                                           (instant+30,lease_token,now(),row["delivery_id"]))
                if claimed.rowcount != 1:
                    continue
                dest=self.db.execute("""SELECT endpoint_url,secret_ciphertext FROM notification_destinations
                    WHERE workspace_id=? AND destination_id=? AND enabled=1""",
                    (row["workspace_id"],row["destination_id"])).fetchone()
            if dest is None:
                if self._finish(row,False,None,None,"destination disabled or deleted",lease_token,True):
                    counts["failed"]+=1
                continue
            try:
                status,receipt=self._send(dest["endpoint_url"],self._decrypt(dest["secret_ciphertext"]),
                                          row["payload_json"],row["delivery_id"])
                if 200<=status<300:
                    if self._finish(row,True,status,receipt,None,lease_token):
                        counts["delivered"]+=1
                else:
                    terminal=row["attempt_count"]+1>=row["max_attempts"]
                    if self._finish(row,False,status,receipt,f"webhook returned HTTP {status}",lease_token,terminal):
                        counts["failed" if terminal else "retried"]+=1
            except Exception as exc:
                terminal=row["attempt_count"]+1>=row["max_attempts"]
                # Persist only a bounded category; never stringify exception details.
                if self._finish(row,False,None,None,safe_transport_error_category(exc),lease_token,terminal):
                    counts["failed" if terminal else "retried"]+=1
        return counts

    def close(self):
        self.db.close()

def worker_main():
    service = NotificationService(os.getenv("MODELGUARD_DATABASE", "modelguard.db"))
    stop = threading.Event()
    previous_handlers = {}

    def request_shutdown(_signum, _frame):
        stop.set()

    try:
        # SIGTERM is the normal container-orchestrator shutdown path. Finish the
        # current bounded delivery attempt, then stop polling and close cleanly.
        for signum in (signal.SIGINT, signal.SIGTERM):
            previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, request_shutdown)
        interval = max(1, int(os.getenv("MODELGUARD_NOTIFICATION_POLL_SECONDS", "3")))
        while not stop.is_set():
            service.deliver_pending(25)
            stop.wait(interval)
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
        service.close()
