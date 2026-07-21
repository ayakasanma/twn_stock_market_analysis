#!/usr/bin/env python3
import os
import smtplib
import sys
from email.message import EmailMessage


def main() -> int:
    host = os.getenv("ALERT_SMTP_HOST", "")
    sender = os.getenv("ALERT_FROM", "")
    recipient = os.getenv("ALERT_TO", "")
    if not host or not sender or not recipient:
        return 0
    unit = sys.argv[1] if len(sys.argv) > 1 else "unknown"
    message = EmailMessage()
    message["Subject"] = f"[twn-stock] systemd failure: {unit}"
    message["From"] = sender
    message["To"] = recipient
    message.set_content(f"Unit {unit} failed on the OCI production host. Check journalctl -u {unit}.")
    with smtplib.SMTP(host, int(os.getenv("ALERT_SMTP_PORT", "587")), timeout=30) as smtp:
        smtp.starttls()
        user = os.getenv("ALERT_SMTP_USER", "")
        password = os.getenv("ALERT_SMTP_PASSWORD", "")
        if user:
            smtp.login(user, password)
        smtp.send_message(message)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
