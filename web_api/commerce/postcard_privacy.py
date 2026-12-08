"""Bind exact consent documents and a scoped challenge to a verified TEST draft."""

from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from privacy.dispatch import DispatchJournal, Operation
from privacy.errors import ChallengeUnavailable, DocumentUnavailable, PrivacyAccessDenied
from privacy.models import Action, Actor, Permission, Product, Scope
from privacy.product_gate import ApprovedPolicy, ProductContext, ProductGate
from privacy.requirements import Input, Stage
from privacy.scope_mapping import MaterialSource, OrderSource, ScopeMapper
from web_api.privacy_backend import document_summary

PRODUCT = Product.POSTCARDS
REQUIRED = (Permission.PERSONAL_DATA, Permission.PHOTO, Permission.TERMS)
TEXT_INPUTS = frozenset({Input.USER_TEXT})
IMAGE_INPUTS = TEXT_INPUTS | {Input.OWN_PHOTO}
POLICY = ApprovedPolicy(PRODUCT, (
    (Stage.BEFORE_TEXT_PROVIDER, frozenset({Permission.PERSONAL_DATA})),
    (Stage.BEFORE_PROVIDER, frozenset({Permission.PERSONAL_DATA, Permission.PHOTO})),
    (Stage.BEFORE_PAID_OPERATION, frozenset(REQUIRED)),
), synthetic=True)


class PostcardPrivacy:
    def __init__(self, backend, key):
        self.backend = backend
        self.service = backend.service
        self.mapper = ScopeMapper(key)
        from web_api.privacy_backend import WorkingWebPrivacy

        policy = replace(POLICY, synthetic=False) if type(backend) is WorkingWebPrivacy else POLICY
        self.gate = ProductGate(self.service._repository, policy)
        self.vision_gate = ProductGate(self.service._repository, replace(policy, product=Product.VISION_BOARD))
        self.journal = DispatchJournal(self.service._repository)

    def product(self, row):
        return Product.VISION_BOARD if row.get('product') == 'vision_board' else PRODUCT

    def gate_for(self, row):
        return self.vision_gate if self.product(row) is Product.VISION_BOARD else self.gate

    def binding(self, row):
        actor = Actor.from_web(row['owner'])
        product = self.product(row)
        source = OrderSource.WEB_VISION_BOARD if product is Product.VISION_BOARD else OrderSource.WEB_POSTCARD
        order = self.mapper.order(actor.subject, product, source, UUID(row['id']).hex)
        material = self.mapper.material(actor.subject, order, MaterialSource.PRIVATE_MEDIA,
                                        UUID(row['material_id']).hex)
        return actor, material

    def context(self, row, stage):
        actor, material = self.binding(row)
        return ProductContext(actor, self.product(row), material.order_id, material,
                              TEXT_INPUTS if stage is Stage.BEFORE_TEXT_PROVIDER else IMAGE_INPUTS,
                              stage, True, True)

    def operation(self, row, lane):
        actor, scope = self.binding(row)
        material = (row['photo_sha256'], sha256(row['wish'].encode()).hexdigest(),
                    'TEST-postcard-editor-1') if row['editor'] else (row['photo'], row['wish'], 'TEST-postcard-privacy-1')
        if row.get('card_design'):
            material += (sha256(row['card_design'].encode()).hexdigest(),)
        return Operation.create('provider', f"web-postcard:{row['id']}:{lane}",
                                actor.subject.identifier, scope.order_id, scope.material_id,
                                row['theme'], *material, lane)

    async def terms(self, owner):
        return await self.backend.run(lambda: self.service.has_permission(
            Actor.from_web(owner), Permission.TERMS, Scope()))

    def permissions(self, row):
        actor, scope = self.binding(row)
        result = []
        for permission in REQUIRED:
            latest, active, allowed = self.service.consent_status(actor, permission, scope)
            document = self.service.current_document(permission) if active else None
            withdrawal = (self.service.material_withdrawal_document(actor, permission, scope)
                          if permission is not Permission.TERMS and latest and latest.action is Action.GRANT else None)
            result.append({
                'permission': permission, 'allowed': allowed,
                'last_action': latest.action if latest else None,
                'document': {**document_summary(document), 'text': document.text} if document else None,
                'withdrawal_document': ({**document_summary(withdrawal), 'text': withdrawal.text}
                                        if withdrawal else None),
            })
        return result

    def challenge(self, row, permission, action, reference):
        actor, scope = self.binding(row)
        allowed_actions = (Action.ACCEPT, Action.DECLINE) if permission is Permission.TERMS else (
            Action.GRANT, Action.DECLINE, Action.REVOKE)
        if permission not in REQUIRED or action not in allowed_actions:
            raise PrivacyAccessDenied('Invalid TEST postcard permission action.')
        document = (self.service.material_withdrawal_document(actor, permission, scope) if action is Action.REVOKE
                    else self.service.current_document(permission))
        if document is None or document.reference != reference:
            raise DocumentUnavailable('The exact TEST document changed.')
        result = self.service.issue_challenge(actor, permission, scope, reference, action,
                                              ttl_seconds=180, enforce_budget=True)
        return {'challenge': result.token, 'expires_at': result.expires_at}

    def decide(self, row, token, *, withdrawal):
        actor, scope = self.binding(row)
        result = self.service.consume_challenge_token(actor, token, permits=lambda permission, bound, action:
            permission in REQUIRED and bound == scope
            and (action is Action.REVOKE) == withdrawal
            and not (permission is Permission.TERMS and withdrawal))
        if result.event.scope != scope:
            raise ChallengeUnavailable('Unexpected consent scope.')
        return self.permissions(row)
