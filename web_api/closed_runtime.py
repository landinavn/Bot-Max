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
    from privacy.repository import WorkingPrivacyRepository
    from .commerce.working import WorkingCommerce, WorkingProfile
    from .privacy_backend import WorkingWebPrivacy

    if not approved:
        raise ValueError('Closed commerce requires an approved account email list')
    privacy = WorkingWebPrivacy(WorkingPrivacyRepository(settings.web_privacy_registry))
    profile = WorkingProfile.from_env()
    if profile.public_registration and not mail:
        raise ValueError('Public signup requires an approved SMTP transport')
    from account_linking.ipc import configured_image_wallet

    finance = configured_image_wallet(cohort=os.getenv('WEB_IMAGE_AUTHORITY_COHORT') if profile.image_routes is not None else None)
    if profile.image_routes is not None and (finance is None or finance.cohort is None):
        raise ValueError('Web images require the pinned common wallet cohort')
    commerce = WorkingCommerce(settings, privacy, finance, profile, approved_emails=approved)
    if profile.image_routes is not None:
        from dataclasses import replace
        from pathlib import Path
        from .owner_cabinet import OwnerCabinet, _addresses

        cabinet_settings = replace(settings, working_commerce=False, web_commerce_enabled=False,
            web_account_data_enabled=False, web_postcard_upload_enabled=False, web_postcard_ai_enabled=False,
            web_postcard_private_media_enabled=False, web_prodamus_enabled=False, payment_receipt_enforcement=False,
            max_linking_enabled=False, admin_accounts=(), article_database=None, article_editors=(),
            public_stats_database=None, public_stats_readers=(), fulfillment_operators=())
        commerce.cabinet = OwnerCabinet(cabinet_settings, Path(os.environ['BOTMAX_OWNER_DATA_ROOT']),
            approved, _addresses('BOTMAX_CLOSED_ADMIN_EMAILS'),
            account_reader_gid=int(os.environ['BOTMAX_OWNER_ACCOUNT_READER_GID']))
        if mail is not None:
            from auth.email_sender import LoginEmail
            from safe_logging import get_logger
            from time import monotonic
            from .commerce.working import WEB_GENERATION_OWNER

            until = 0.0

            async def alert_provider(code):
                nonlocal until
                now = monotonic()
                if (WEB_GENERATION_OWNER not in commerce.cabinet.administrators
                        or now < until or code not in {'provider_billing', 'provider_quota'}):
                    return
                until = now + 900
                try:
                    await sender.send(LoginEmail(
                        WEB_GENERATION_OWNER, 'Нейрофото · проверьте лимиты генерации Web',
                        'Запрос генерации отклонён из-за баланса или квоты. Проверьте проект OpenAI для Web.',
                        'web-provider-alert'))
                except Exception as error:
                    get_logger(__name__).event('request_failed', stage='web_provider_alert', error=error)

            commerce.postcards.provider_alert = alert_provider
        if commerce.cabinet.shared_accounts_gid is None:
            raise ValueError('Web images require the prepared shared read-only accounts layout')
        if profile.public_registration:
            sender = mail
    return create_app(settings, sender=sender, privacy_backend=privacy, account_data_backend=commerce.data,
                      commerce_backend=commerce, editor_backend=commerce.worker)
