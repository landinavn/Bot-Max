"""Explicit application factory: no global app, config reads, migrations or network IO."""
import time
import logging
import re
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from starlette.middleware.cors import CORSMiddleware
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from urllib.parse import urlsplit

from accounts.errors import AccountError, AccountStorageError, AccountStoreBusy, SchemaCompatibilityError
from auth.errors import InvalidCode, InvalidSession, RateLimited
from auth.service import AuthService
from auth.settings import AuthSettings
from safe_logging import get_logger, install_safe_logging
from .config import APISettings
from .schemas import ErrorResponse
from .security import APIError

STUDIO_IMPORT = re.compile(r'/api/v1/admin/fulfillment/[a-f0-9-]{36}/studio-import')


def error_response(status, code):
    return JSONResponse({'error':{'code':code}},status_code=status)


class Boundary:
    """Bound body bytes before FastAPI JSON parsing, including chunked bodies."""
    def __init__(self,app,settings):
        self.app,self.settings=app,settings
        if settings.web_postcard_upload_enabled:
            from .commerce.upload_storage import MIMES, RAW_LIMIT, UPLOAD_PATH, OPERATOR_RESULT_PATH

            self.upload = (UPLOAD_PATH, RAW_LIMIT, MIMES)
            self.result = (OPERATOR_RESULT_PATH, 32 * 1024**2, ('image/webp', 'video/mp4'))
        else:
            self.upload = None
            self.result = None

    async def __call__(self,scope,receive,send):
        if scope['type']!='http':
            return await self.app(scope,receive,send)
        s=self.settings
        started=False;finished=False
        async def safe_send(message):
            nonlocal started,finished
            if message['type']=='http.response.start':
                started=True
                headers=[(k,v) for k,v in message.get('headers',[]) if k.lower()!=b'cache-control']
                headers.extend([(b'cache-control',b'no-store'),(b'x-content-type-options',b'nosniff'),
                                (b'x-robots-tag',b'noindex, nofollow')])
                message={**message,'headers':headers}
            if message['type']=='http.response.body' and not message.get('more_body',False):finished=True
            await send(message)
        async def reject(status,code):
            await error_response(status,code)(scope,receive,safe_send)
        raw=scope.get('headers',[])
        def values(key):return [v.decode('latin1') for k,v in raw if k.lower()==key]
        hosts=values(b'host')
        if len(hosts)!=1 or hosts[0] not in {urlsplit(o).netloc for o in s.origins}:
            return await reject(400,'host_denied')
        origins=values(b'origin')
        if len(origins)>1 or (origins and origins[0] not in s.origins) or (scope['method'] not in ('GET','HEAD','OPTIONS') and not origins):
            return await reject(403,'origin_denied')
        if 'cross-site' in values(b'sec-fetch-site'):
            return await reject(403,'origin_denied')
        # Reject duplicate protected cookies rather than guessing which one authenticates.
        cookie_parts=';'.join(values(b'cookie')).split(';')
        for name in (s.session_cookie,s.preauth_cookie):
            if sum(p.strip().split('=',1)[0]==name for p in cookie_parts)>1:
                return await reject(400,'invalid_request')
        lengths=values(b'content-length')
        if len(lengths)>1 or (lengths and (not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0])>10)):
            return await reject(400,'invalid_request')
        upload = next((rule for rule in (self.upload, self.result) if rule and scope['method'] == 'POST'
                       and rule[0].fullmatch(scope['path'])), None)
        maximum = upload[1] if upload else s.body_limit
        if s.article_database and scope['method'] == 'POST' and scope['path'] == '/api/v1/admin/articles':
            from .routes.articles import BODY_LIMIT

            maximum = BODY_LIMIT
        if s.fulfillment_operators and scope['method'] == 'POST' and STUDIO_IMPORT.fullmatch(scope['path']):
            maximum = 25_000
        if lengths and int(lengths[0]) > maximum:
            return await reject(413, 'upload_too_large' if upload else 'body_too_large')
        if upload:
            # The route authenticates and checks consent before consuming any ASGI body events.
            types = values(b'content-type')
            if len(types) != 1 or types[0] not in upload[2] or values(b'content-encoding'):
                return await reject(415, 'unsupported_image')
            buffered = receive
        else:
            chunks=[];size=0
            while True:
                message=await receive()
                if message['type']=='http.disconnect':return
                chunk=message.get('body',b'');size+=len(chunk)
                if size>maximum:return await reject(413,'body_too_large')
                chunks.append(chunk)
                if not message.get('more_body'):break
            if scope['method']=='POST':
                content_types=values(b'content-type')
                if len(content_types)!=1 or content_types[0].split(';')[0].strip().lower()!='application/json':
                    return await reject(415,'json_required')
            delivered=False
            async def buffered():
                nonlocal delivered
                if not delivered:
                    delivered=True
                    return {'type':'http.request','body':b''.join(chunks),'more_body':False}
                return await receive()
        try:
            await self.app(scope,buffered,safe_send)
        except Exception:
            # Stop Starlette's outer error middleware from re-raising sensitive exceptions
            # into Uvicorn's traceback logger. Only a constant diagnostic is emitted.
            get_logger(__name__).event('request_failed', level=logging.WARNING, stage='web_boundary')
            if not started:
                await error_response(503,'service_unavailable')(scope,receive,safe_send)
            elif not finished:
                await safe_send({'type':'http.response.body','body':b'','more_body':False})


def create_app(settings: APISettings | None=None, *, sender=None, auth_settings=None, clock=time.time,
               privacy_backend=None, account_data_backend=None, commerce_backend=None, editor_backend=None,
               owner_cabinet=None):
    settings=settings or APISettings.from_env()
    if owner_cabinet is not None:
        from .owner_cabinet import OwnerCabinet

        if (type(owner_cabinet) is not OwnerCabinet or settings is not owner_cabinet.settings
                or any(backend is not None for backend in (account_data_backend, commerce_backend, editor_backend))):
            raise ValueError('The isolated owner cabinet cannot connect commercial authorities.')
    if settings.working_commerce:
        from .commerce.working import WorkingCommerce

        if (type(commerce_backend) is not WorkingCommerce or account_data_backend is not commerce_backend.data
                or privacy_backend is not commerce_backend.web_privacy or editor_backend is not commerce_backend.worker
                or settings.database != commerce_backend.store.path):
            raise ValueError('Working commerce requires the complete configured private cabinet')
    else:
        if account_data_backend is not None:
            from .account_data.service import SyntheticAccountData

            if (settings.environment != 'test' or not settings.web_account_data_enabled
                    or type(account_data_backend) is not SyntheticAccountData
                    or settings.database != account_data_backend.snapshot.path):
                raise ValueError('Only an explicitly enabled TEST account data backend may be injected.')
        if commerce_backend is not None:
            from .commerce.service import SyntheticCommerce

            if (settings.environment != 'test' or not settings.web_commerce_enabled
                    or not settings.web_privacy_enabled or type(commerce_backend) is not SyntheticCommerce
                    or account_data_backend is not commerce_backend.data or privacy_backend is not commerce_backend.web_privacy):
                raise ValueError('Only explicitly enabled and co-located TEST commerce authorities may be injected.')
        if settings.web_postcard_upload_enabled or editor_backend is not None:
            from .commerce.editor import Editor
            from .commerce.worker import PostcardWorker

            if (not settings.web_postcard_upload_enabled or commerce_backend is None
                    or type(editor_backend) is not PostcardWorker or type(editor_backend.editor) is not Editor
                    or editor_backend.editor.postcards is not commerce_backend.postcards):
                raise ValueError('An explicitly injected TEST postcard worker is required.')
            postcards = commerce_backend.postcards
            if settings.web_postcard_provider_mock:
                from .commerce.provider import MockOpenAI
                from .commerce.private_adapter import PrivatePostcardMedia

                if (type(postcards.editor_provider) is not MockOpenAI or type(postcards.private_media) is not PrivatePostcardMedia
                        or editor_backend.editor.private_media is not postcards.private_media
                        or account_data_backend.private_postcards is not postcards.private_media):
                    raise ValueError('Explicitly linked TEST postcard provider and media adapters are required.')
            elif postcards.editor_provider is not None or postcards.private_media is not None:
                raise ValueError('Postcard provider fixture requires its explicit local setting.')
        if bool(commerce_backend) != (settings.web_prodamus_enabled and settings.payment_receipt_enforcement):
            raise ValueError('Commerce requires the canonical receipt-enforced TEST scope')
    if sender is None:
        from auth.smtp import SMTPEmailSender, SMTPSettings
        sender=SMTPEmailSender(SMTPSettings.from_env())
    auth_settings=auth_settings or AuthSettings(secret=settings.secret,environment=settings.environment,
                                              service_name='Открытки и Карта желаний | Нейрофото')
    if auth_settings.secret!=settings.secret or auth_settings.environment!=settings.environment:
        raise ValueError('Inconsistent auth settings')
    if auth_settings.code_digits!=6 or auth_settings.code_ttl>900:
        raise ValueError('HTTP contract requires six digit codes and a code TTL at most 900 seconds')
    app=FastAPI(title='Wish browser auth API',version='1.2B',debug=False,
                docs_url=None if settings.environment=='production' else '/docs',redoc_url=None,
                openapi_url=None if settings.environment=='production' else '/openapi.json',
                lifespan=commerce_backend.running if settings.working_commerce else
                owner_cabinet.running if owner_cabinet is not None else None,
                responses={status:{'model':ErrorResponse} for status in (400,401,403,409,413,415,422,429,503)})
    app.state.settings=settings
    app.state.owner_cabinet = owner_cabinet
    app.state.auth=AuthService(settings.database,auth_settings,sender,clock=clock,timeout=settings.database_timeout,
                               approved_emails=owner_cabinet.approved if owner_cabinet is not None else
                               commerce_backend.approved_emails if settings.working_commerce else None)
    app.state.linking=None
    app.state.image_wallet = None
    if settings.environment == 'production':
        if owner_cabinet is not None:
            app.state.image_wallet = owner_cabinet.wallet
        else:
            from account_linking.ipc import configured_image_wallet

            app.state.image_wallet = commerce_backend.finance if settings.working_commerce else configured_image_wallet()
        if app.state.image_wallet is not None:
            from .routes import image_balance

            app.include_router(image_balance.router)
    if settings.max_linking_enabled:
        from account_linking import LinkingService, LinkingSettings
        from account_linking.errors import LinkingError
        from account_linking.ipc import configured_lookup, registration_lookup

        if owner_cabinet is not None:
            verifier = registration_lookup(owner_cabinet.wallet.endpoint, cohort=owner_cabinet.wallet.cohort)
        elif settings.working_commerce and commerce_backend.image_routes is not None:
            verifier = registration_lookup(commerce_backend.finance.endpoint, cohort=commerce_backend.finance.cohort)
        else:
            verifier = configured_lookup() if settings.environment == 'production' else None
        async def current_linking_terms():
            from privacy.documents import DocumentRegistry, LinkingDocumentKind
            from privacy.repository import WorkingPrivacyRepository

            privacy = getattr(app.state, "privacy", None)
            if privacy is None or not isinstance(privacy.repository, WorkingPrivacyRepository):
                return None
            documents = DocumentRegistry(privacy.repository)
            return await privacy.run(lambda: documents.current(LinkingDocumentKind.TERMS))

        terms = current_linking_terms if settings.environment == 'production' else None
        app.state.linking=LinkingService(settings.database,LinkingSettings(secret=settings.linking_secret),
                                        clock=clock,timeout=settings.database_timeout,verify_max=verifier,terms=terms)
        @app.exception_handler(LinkingError)
        async def link_error(request,error):
            return error_response(error.status,error.code)
    if settings.development_origins:
        app.add_middleware(CORSMiddleware,allow_origins=list(settings.development_origins),
            allow_credentials=True,allow_methods=['GET','POST'],allow_headers=['Content-Type','X-CSRF-Token'],max_age=600)
    app.add_middleware(Boundary,settings=settings)

    @app.exception_handler(APIError)
    async def api_error(request,error):return error_response(error.status,error.code)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request,error):return error_response(422,'invalid_request')

    @app.exception_handler(HTTPException)
    async def http_error(request,error):return error_response(error.status_code,'not_found' if error.status_code==404 else 'request_denied')

    for exception,status,code in ((InvalidCode,400,'invalid_code'),(InvalidSession,401,'unauthenticated'),
        (RateLimited,429,'rate_limited'),(AccountStoreBusy,503,'store_unavailable'),
        (AccountStorageError,503,'store_unavailable'),(SchemaCompatibilityError,503,'not_ready'),
        (AccountError,422,'invalid_request')):
        async def handler(request,error,_status=status,_code=code):return error_response(_status,_code)
        app.add_exception_handler(exception,handler)

    @app.exception_handler(Exception)
    async def unexpected(request,error):
        # Never serialize/log raw exception text, request bodies or credentials.
        return JSONResponse({'error':{'code':'service_unavailable'}},status_code=503,headers={'Cache-Control':'no-store'})

    from .routes import auth, account, health, linking
    for router in (health.router,auth.router,account.router,linking.router):app.include_router(router)
    if settings.public_stats_database:
        from .routes import public_stats

        app.include_router(public_stats.router)
    if settings.article_database:
        from .articles import ArticleStore
        from .routes import articles

        app.state.article_store = ArticleStore(settings.article_database)
        app.include_router(articles.router)
    if settings.web_privacy_enabled:
        from .privacy_backend import SyntheticWebPrivacy, WorkingWebPrivacy
        from .routes import privacy

        if settings.environment == 'production':
            from privacy.repository import WorkingPrivacyRepository

            if privacy_backend is None:
                if settings.web_privacy_registry is None:
                    raise ValueError('Production consent requires a private registry.')
                privacy_backend = WorkingWebPrivacy(WorkingPrivacyRepository(settings.web_privacy_registry))
            if type(privacy_backend) is not WorkingWebPrivacy:
                raise ValueError('Production consent requires a working authority.')
        elif privacy_backend is not None and (settings.environment != 'test'
                                              or type(privacy_backend) is not SyntheticWebPrivacy):
            raise ValueError('Expected the Web Privacy fixture.')
        install_safe_logging()
        app.state.privacy = privacy_backend
        app.include_router(privacy.router)
    if owner_cabinet is not None:
        from .routes import owner_cabinet as owner_routes

        account_data_backend = owner_cabinet.data
        app.include_router(owner_routes.router)
    elif settings.working_commerce and commerce_backend.cabinet is not None:
        from .routes import owner_cabinet as owner_routes

        app.include_router(owner_routes.router)
    if account_data_backend is not None:
        from .routes import account_data

        app.state.account_data = account_data_backend
        app.include_router(account_data.router)
    if commerce_backend is not None:
        from .routes import commerce

        app.state.commerce = commerce_backend
        app.include_router(commerce.router)
        if commerce_backend.service_orders is not None:
            from .routes import service_orders

            app.include_router(service_orders.router)
        if settings.admin_accounts:
            from .routes import admin

            app.include_router(admin.router)
        if commerce_backend.fulfillment is not None:
            from .routes import fulfillment

            app.include_router(fulfillment.router)
            if settings.fulfillment_operators:
                app.include_router(fulfillment.operator_router)
        if settings.web_postcard_generation_enabled or settings.working_commerce:
            app.include_router(commerce.trials)
        if settings.web_postcard_generation_enabled:
            app.include_router(commerce.generation)
    if editor_backend is not None:
        from .routes import postcard_editor

        app.state.postcard_worker = editor_backend
        app.include_router(postcard_editor.router)
    def contract():
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema=get_openapi(title=app.title,version=app.version,routes=app.routes)
        schema['components']['securitySchemes']={
            'sessionCookie':{'type':'apiKey','in':'cookie','name':settings.session_cookie},
            'preauthCookie':{'type':'apiKey','in':'cookie','name':settings.preauth_cookie},
            'csrfHeader':{'type':'apiKey','in':'header','name':'X-CSRF-Token'},
        }
        for path, operations in schema['paths'].items():
            for method, operation in operations.items():
                if method=='post':
                    operation.setdefault('parameters',[]).append({'name':'Origin','in':'header','required':True,
                        'schema':{'type':'string'},'description':'Exact configured origin; absent Origin is rejected.'})
                    session=path.endswith('/logout') or path.endswith('/logout-all') or path.startswith(('/api/v1/account/', '/api/v1/commerce/', '/api/v1/admin/'))
                    operation['security']=[{'sessionCookie' if session else 'preauthCookie':[], 'csrfHeader':[]}]
                elif path=='/api/v1/me' or path.startswith(('/api/v1/account/', '/api/v1/commerce/', '/api/v1/admin/')):
                    operation['security']=[{'sessionCookie':[]}]
        app.openapi_schema=schema
        return schema
    app.openapi=contract
    return app
