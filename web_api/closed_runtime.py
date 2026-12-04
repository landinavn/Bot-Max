"""Closed account entrypoint with no commerce routes or automatic outbound email."""

import os

from accounts.models import normalize_email
from auth.errors import DeliveryFailed
from auth.smtp import SMTPEmailSender, SMTPSettings

from .app import create_app
from .config import APISettings


class ClosedSender:
    def __init__(self, approved, mail):
        self.approved, self.mail = approved, mail

    async def send(self, message):
        if self.mail is None or normalize_email(message.recipient) not in self.approved:
            raise DeliveryFailed
        await self.mail.send(message)


def closed_app():
    settings = APISettings.from_env()
    if (settings.environment != 'production' or not settings.web_privacy_enabled
            or settings.web_account_data_enabled or settings.web_commerce_enabled):
        raise ValueError('Closed account requires the working privacy profile with commerce disabled')
    approved = frozenset(normalize_email(address.strip()) for address in
                         os.getenv('BOTMAX_CLOSED_SMTP_RECIPIENTS', '').split(',') if address.strip())
    enabled = os.getenv('BOTMAX_CLOSED_SMTP_APPROVED', 'false')
    if enabled not in ('true', 'false') or len(approved) > 10 or (enabled == 'true' and not approved):
        raise ValueError('Closed account SMTP requires an explicitly approved recipient list')
    mail = SMTPEmailSender(SMTPSettings.from_env()) if enabled == 'true' else None
    return create_app(settings, sender=ClosedSender(approved, mail))
