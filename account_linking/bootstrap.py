"""Optional bot wiring. Disabled path imports no adapter and opens no database."""


def configure(dispatcher,config):
    if not config.max_linking_enabled:
        return None
    import os
    from database import DATABASE_PATH
    from .service import LinkingService
    from .settings import LinkingSettings
    from .max_adapter import create_router
    from entitlements.image_ipc import max_client, socket_endpoint
    from .ipc import MaxLinkClient

    shared_wallet = max_client() is not None
    if shared_wallet:
        service = MaxLinkClient(socket_endpoint(os.environ['BOTMAX_WEB_LINK_SOCKET'],
                                                int(os.environ['BOTMAX_WEB_LINK_UID'])))
    else:
        service = LinkingService(DATABASE_PATH, LinkingSettings(secret=os.environ['ACCOUNT_LINKING_SECRET'].encode()))
    dispatcher.include_routers(create_router(service, shared_wallet=shared_wallet))
    return service
