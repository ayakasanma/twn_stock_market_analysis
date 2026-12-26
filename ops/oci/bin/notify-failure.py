#!/usr/bin/env python3
import os
import smtplib
import ssl
import sys
from email.message import EmailMessage


def send_failure_alert(unit: str) -> int:
    host = os.getenv("ALERT_SMTP_HOST", "").strip()
    sender = os.getenv("ALERT_FROM", "").strip()
    recipient = os.getenv("ALERT_TO", "").strip()
    if not host or not sender or not recipient:
        return 0
    port = int((os.getenv("ALERT_SMTP_PORT") or "587").strip() or "587")
    message = EmailMessage()
    message["Subject"] = f"[twn-stock] systemd failure: {unit}"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(
        f"Unit {unit} failed on the OCI production host. Check journalctl -u {unit}."
    )
    tls_context = ssl.create_default_context()
    user = os.getenv("ALERT_SMTP_USER", "")
    password = os.getenv("ALERT_SMTP_PASSWORD", "")
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30, context=tls_context) as smtp:
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.ehlo()
            smtp.starttls(context=tls_context)
            smtp.ehlo()
            if user:
                smtp.login(user, password)
            smtp.send_message(message)
    return 0


def main() -> int:
    unit = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    return send_failure_alert(unit)


if __name__ == "__main__":
    raise SystemExit(main())
