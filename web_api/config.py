"""Explicit web-only settings; never imports the MAX configuration."""
from dataclasses import dataclass, field
import ipaddress
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from auth.settings import AuthSettings


@dataclass(frozen=True)
class APISettings:
    database: Path
    secret: bytes = field(repr=False)
    environment: str = 'production'
    origin: str = 'https://app.wish-bot.ru'
    development_origins: tuple[str, ...] = ()
    trusted_proxies: tuple[str, ...] = ()
    secure_cookies: bool = True
    body_limit: int = 4096
    database_timeout: float = 1
    max_linking_enabled: bool = False
    linking_secret: bytes | None = field(default=None,repr=False)
    web_privacy_enabled: bool = False
    web_account_data_enabled: bool = False
    web_commerce_enabled: bool = False
    working_commerce: bool = False
    web_postcard_generation_enabled: bool = False
    web_postcard_upload_enabled: bool = False
    web_postcard_provider_mock: bool = False
    web_postcard_ai_enabled: bool = False
    web_postcard_private_media_enabled: bool = False
    web_prodamus_enabled: bool = False
    payment_receipt_enforcement: bool = False
    admin_accounts: tuple[str, ...] = ()
    fulfillment_operators: tuple[str, ...] = ()
    web_privacy_registry: Path | None = None
    article_database: Path | None = None
    article_editors: tuple[str, ...] = ()
    public_stats_database: Path | None = None
    public_stats_readers: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, 'database', Path(self.database).expanduser().resolve())
        AuthSettings(secret=self.secret, environment=self.environment)
        if (bool(self.article_database) != bool(self.article_editors) or len(self.article_editors) > 10
                or len(set(self.article_editors)) != len(self.article_editors)
                or any(str(UUID(actor)) != actor for actor in self.article_editors)
                or self.article_database is not None and self.article_database.resolve() in (self.database, self.web_privacy_registry)):
            raise ValueError('The article editor requires a separate private database and explicit editors')

        if (not isinstance(self.admin_accounts, tuple) or len(self.admin_accounts) > 20
                or len(set(self.admin_accounts)) != len(self.admin_accounts)
                or any(not isinstance(value, str) or str(UUID(value)) != value for value in self.admin_accounts)):
            raise ValueError('Invalid operator configuration')
        if self.admin_accounts and not self.web_commerce_enabled:
            raise ValueError('Reporting requires a configured commerce authority')
        stats = self.public_stats_database
        if (len(self.public_stats_readers) > 20
                or len(set(self.public_stats_readers)) != len(self.public_stats_readers)
                or any(str(UUID(actor)) != actor for actor in self.public_stats_readers)
                or self.public_stats_readers and stats is None
                or stats is not None and (not (self.public_stats_readers or self.admin_accounts)
                    or not stats.is_absolute() or stats != stats.resolve()
                    or stats in (self.database, self.web_privacy_registry,
                                 self.article_database.resolve() if self.article_database else None))):
            raise ValueError('Site statistics require a separate absolute database and named readers')
        if (not isinstance(self.fulfillment_operators, tuple) or len(set(self.fulfillment_operators)) != len(self.fulfillment_operators)
                or not set(self.fulfillment_operators) <= set(self.admin_accounts)
                or self.fulfillment_operators and not self.web_postcard_upload_enabled):
            raise ValueError('Fulfillment operators require the authenticated media workspace')
        if type(self.max_linking_enabled) is not bool:
            raise ValueError('Linking flag must be boolean')
        if type(self.web_privacy_enabled) is not bool:
            raise ValueError('Web Privacy flag must be boolean')
        registry = self.web_privacy_registry
        if registry is not None and (
                self.environment != 'production' or not self.web_privacy_enabled or not registry.is_absolute()
                or registry != registry.resolve() or registry == self.database):
            raise ValueError('Use a separate absolute working consent registry')
        if type(self.web_account_data_enabled) is not bool:
            raise ValueError('Account data flag must be boolean')
        if type(self.web_commerce_enabled) is not bool or type(self.web_postcard_generation_enabled) is not bool:
            raise ValueError('Commerce and generation flags must be boolean')
        if type(self.web_postcard_upload_enabled) is not bool:
            raise ValueError('Postcard upload flag must be boolean')
        if (type(self.web_postcard_provider_mock) is not bool
                or self.web_postcard_provider_mock and not self.web_postcard_upload_enabled):
            raise ValueError('Postcard provider rehearsal requires the loopback TEST editor')
        if type(self.working_commerce) is not bool:
            raise ValueError('Invalid working commerce flag')
        if type(self.web_prodamus_enabled) is not bool or type(self.payment_receipt_enforcement) is not bool:
            raise ValueError('Invalid payment feature flags')
        if self.working_commerce:
            if (self.environment != 'production' or self.web_postcard_provider_mock
                    or not all((self.web_privacy_enabled, self.web_privacy_registry, self.web_account_data_enabled,
                                self.web_commerce_enabled, self.web_postcard_upload_enabled, self.web_postcard_ai_enabled,
                                self.web_postcard_private_media_enabled, self.web_prodamus_enabled,
                                self.payment_receipt_enforcement))
                    or self.web_postcard_generation_enabled):
                raise ValueError('Working Web requires the private editor and the split payment profile')
        else:
            if self.web_postcard_ai_enabled is not False or self.web_postcard_private_media_enabled is not False:
                raise ValueError('Live Web postcard adapters require the working commerce profile')
            if (self.web_prodamus_enabled or self.payment_receipt_enforcement) and (
                    self.environment != 'test' or any(urlsplit(origin).hostname not in ('127.0.0.1','::1') for origin in self.origins)):
                raise ValueError('Payment rehearsal requires loopback TEST')
            if self.web_prodamus_enabled and not all((self.payment_receipt_enforcement, self.web_commerce_enabled,
                                                      self.web_account_data_enabled, self.web_privacy_enabled)):
                raise ValueError('Web Prodamus requires the common receipt TEST authority')
            if self.web_postcard_upload_enabled and (
                    self.environment != 'test' or not all((self.web_commerce_enabled, self.web_postcard_generation_enabled,
                                                           self.web_privacy_enabled, self.web_account_data_enabled))
                    or any(urlsplit(origin).hostname not in ('127.0.0.1', '::1') for origin in self.origins)):
                raise ValueError('Postcard upload requires the complete loopback TEST scenario')
        if self.max_linking_enabled:
            from account_linking.settings import LinkingSettings
            LinkingSettings(secret=self.linking_secret)
            if self.linking_secret==self.secret:
                raise ValueError('Use a separate linking key, not the email authentication key')
        for origin in self.origins:
            u = urlsplit(origin)
            if (u.scheme not in ('http','https') or not u.hostname or u.username or u.password
                    or u.path or u.query or u.fragment or u.netloc != ('['+u.hostname+']' if ':' in u.hostname else u.hostname) + (':'+str(u.port) if u.port else '')):
                raise ValueError('Invalid API origin')
        if self.environment == 'production' and (self.origin != 'https://app.wish-bot.ru'
                or self.development_origins or not self.secure_cookies):
            raise ValueError('Unsafe production browser settings')
        if type(self.body_limit) is not int or not 256 <= self.body_limit <= 16384:
            raise ValueError('Invalid body limit')
        if isinstance(self.database_timeout,bool) or not 0 < self.database_timeout <= 5:
            raise ValueError('Invalid SQLite timeout')
        for value in self.trusted_proxies:
            network = ipaddress.ip_network(value, strict=True)
            if network.prefixlen != network.max_prefixlen or not network.network_address.is_loopback:
                raise ValueError('Only explicit loopback proxy addresses are supported')
        if not self.secure_cookies and self.environment != 'test':
            if any(not ipaddress.ip_address(urlsplit(o).hostname).is_loopback for o in self.origins):
                raise ValueError('HTTP cookies allowed only on explicit local development origins')

    @property
    def origins(self):
        return (self.origin, *self.development_origins)

    @property
    def session_cookie(self):
        return '__Host-wish_session' if self.secure_cookies else 'wish_dev_session'

    @property
    def preauth_cookie(self):
        return '__Host-wish_preauth' if self.secure_cookies else 'wish_dev_preauth'

    @classmethod
    def from_env(cls):
        return cls(database=Path(os.environ['WEB_API_DATABASE']),secret=os.environ['WEB_API_AUTH_SECRET'].encode(),
            environment=os.getenv('WEB_API_ENV','production'),origin=os.getenv('WEB_API_ORIGIN','https://app.wish-bot.ru'),
            development_origins=tuple(filter(None,os.getenv('WEB_API_DEV_ORIGINS','').split(','))),
            trusted_proxies=tuple(filter(None,os.getenv('WEB_API_TRUSTED_PROXIES','').split(','))),
            secure_cookies=os.getenv('WEB_API_SECURE_COOKIES','true')=='true',
            max_linking_enabled=os.getenv('WEB_MAX_LINKING_ENABLED','false')=='true',
            linking_secret=os.environ['ACCOUNT_LINKING_SECRET'].encode() if os.getenv('WEB_MAX_LINKING_ENABLED','false')=='true' else None,
            article_database=Path(os.environ['WEB_ARTICLE_DATABASE']) if os.getenv('WEB_ARTICLE_DATABASE') else None,
            article_editors=tuple(filter(None, (item.strip() for item in os.getenv('WEB_ARTICLE_EDITORS', '').split(',')))),
            public_stats_database=Path(os.environ['WISH_PUBLIC_STATS_DATABASE']) if os.getenv('WISH_PUBLIC_STATS_DATABASE') else None,
            public_stats_readers=tuple(filter(None, (item.strip() for item in os.getenv('WISH_PUBLIC_STATS_READERS', '').split(',')))),
            web_privacy_enabled=os.getenv('WEB_PRIVACY_ENABLED', 'false') == 'true',
            web_privacy_registry=Path(os.environ['WEB_PRIVACY_REGISTRY']) if os.getenv('WEB_PRIVACY_REGISTRY') else None,
            web_account_data_enabled=os.getenv('WEB_ACCOUNT_DATA_ENABLED', 'false') == 'true',
            web_commerce_enabled=os.getenv('WEB_COMMERCE_ENABLED', 'false') == 'true',
            working_commerce=os.getenv('WEB_WORKING_COMMERCE', 'false') == 'true',
            admin_accounts=tuple(filter(None, os.getenv('WEB_COMMERCE_ADMINS', '').split(','))),
            fulfillment_operators=tuple(filter(None, os.getenv('WEB_FULFILLMENT_OPERATORS', '').split(','))),
            web_postcard_generation_enabled=os.getenv('WEB_POSTCARD_GENERATION_ENABLED', 'false') == 'true',
            web_postcard_upload_enabled=os.getenv('WEB_POSTCARD_UPLOAD_ENABLED', 'false') == 'true',
            web_postcard_ai_enabled=os.getenv('WEB_POSTCARD_AI_ENABLED', 'false') == 'true',
            web_postcard_private_media_enabled=os.getenv('WEB_POSTCARD_PRIVATE_MEDIA_ENABLED', 'false') == 'true',
            web_prodamus_enabled=os.getenv('WEB_PRODAMUS_ENABLED', 'false') == 'true',
            payment_receipt_enforcement=os.getenv('PAYMENT_RECEIPT_ENFORCEMENT', 'false') == 'true')
