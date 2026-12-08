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
            or not settings.working_commerce and (settings.web_account_data_enabled or settings.web_commerce_enabled)):
        raise ValueError('Closed account requires its explicit working profile')
    approved = frozenset(normalize_email(address.strip()) for address in
                         os.getenv('BOTMAX_CLOSED_SMTP_RECIPIENTS', '').split(',') if address.strip())
    enabled = os.getenv('BOTMAX_CLOSED_SMTP_APPROVED', 'false')
    if enabled not in ('true', 'false') or len(approved) > 10 or (enabled == 'true' and not approved):
        raise ValueError('Closed account SMTP requires an explicitly approved recipient list')
    mail = SMTPEmailSender(SMTPSettings.from_env()) if enabled == 'true' else None
    sender = ClosedSender(approved, mail)
    if not settings.working_commerce:
        return create_app(settings, sender=sender)
    from account_linking.ipc import configured_image_wallet
    from privacy.repository import WorkingPrivacyRepository
    from .commerce.working import WorkingCommerce, WorkingProfile
    from .privacy_backend import WorkingWebPrivacy

    if not approved:
        raise ValueError('Closed commerce requires an approved account email list')
    privacy = WorkingWebPrivacy(WorkingPrivacyRepository(settings.web_privacy_registry))
    commerce = WorkingCommerce(settings, privacy, configured_image_wallet(), WorkingProfile.from_env(),
                               approved_emails=approved)
    return create_app(settings, sender=sender, privacy_backend=privacy, account_data_backend=commerce.data,
                      commerce_backend=commerce, editor_backend=commerce.worker)
