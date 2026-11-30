"""Recoverable execution of explicitly injected synthetic postcard providers."""

from enum import StrEnum
from time import time

from .dispatch import DispatchJournal, Operation, State
from .models import Product
from .postcard_settlement import SettlementState
from .requirements import Stage
from .registry_executor import run_synthetic


class Progress(StrEnum):
    READY = 'ready'
    BLOCKED = 'blocked'
    HOLD = 'hold'
    NO_ENTITLEMENT = 'no_entitlement'
    DELIVERABLE = 'deliverable'


class PostcardWorkflow:
    def __init__(self, repository, drafts, finance, correct_text, provider):
        self.journal = DispatchJournal(repository)
        self.drafts = drafts
        self.finance = finance
        self.correct_text = correct_text
        self.provider = provider

    @staticmethod
    def operations(draft, gate):
        policy = tuple(sorted((stage, sorted(values)) for stage, values in gate.approval.rules))
        common = (draft.peer.actor.subject.namespace, draft.peer.actor.subject.identifier, Product.POSTCARDS,
                  draft.scope.order_id, draft.scope.material_id, draft.material, draft.choice, policy)
        return (
            Operation.create('provider', draft.text_operation, *common, 'mock-text', 'correct-text'),
            Operation.create('provider', draft.image_operation, *common, 'mock-postcards', 'generate'),
        )

    async def run(self, draft, gate, context, *, allow_new):
        # Durable state and provider contracts decide every transition. An explicit
        # continuation can start a never-sent step. Passive recovery never does.
        text_operation, image_operation = self.operations(draft, gate)
        result = await run_synthetic(self.drafts.artifact, draft, 'result')
        if result is not None:
            return await run_synthetic(self._settle, draft, gate, context, image_operation, result[1])

        image_state = await run_synthetic(self.journal.state, image_operation)
        corrected = await run_synthetic(self.drafts.artifact, draft, 'corrected')
        text_state = await run_synthetic(self.journal.state, text_operation)
        unknown = (State.STARTED, State.SUBMITTED, State.UNCERTAIN, State.COMPLETED)
        if image_state in unknown or (corrected is None and text_state in unknown):
            return Progress.HOLD
        if corrected is not None and not await run_synthetic(self.journal.record_saved, text_operation, corrected[1], completed=True):
            return Progress.HOLD
        if time() >= draft.expires:
            return await run_synthetic(self._block_unsent, draft, text_operation, image_operation)
        if not allow_new:
            return Progress.READY

        paid = context(draft, Stage.BEFORE_PAID_OPERATION)
        image = context(draft, Stage.BEFORE_PROVIDER)
        text = context(draft, Stage.BEFORE_TEXT_PROVIDER)

        def preflight():
            return gate.allows(paid) and gate.allows(image) and (corrected is not None or gate.allows(text))

        if not await run_synthetic(preflight):
            return await run_synthetic(self._block_unsent, draft, text_operation, image_operation)
        if not await run_synthetic(self.finance.reserve, draft):
            return Progress.NO_ENTITLEMENT

        def can_send(request):
            def permits(db):
                return (time() < draft.expires and gate.allows_in_transaction(db, request)
                        and gate.allows_in_transaction(db, paid))
            return permits

        if corrected is None:
            wish = await run_synthetic(self.drafts.artifact, draft, 'wish')
            if wish is None:
                return await run_synthetic(self._block_unsent, draft, text_operation, image_operation)
            progress = await self._send(draft, text_operation, can_send(text), 'corrected',
                                        self.correct_text, wish[0])
            if progress is Progress.BLOCKED:
                return await run_synthetic(self._block_unsent, draft, text_operation, image_operation)
            if progress is not Progress.READY:
                return progress
            corrected = await run_synthetic(self.drafts.artifact, draft, 'corrected')
            if not await run_synthetic(self.journal.record_saved, text_operation, corrected[1], completed=True):
                return Progress.HOLD

        photo = await run_synthetic(self.drafts.artifact, draft, 'photo')
        if photo is None:
            return await run_synthetic(self._block_unsent, draft, text_operation, image_operation)
        progress = await self._send(draft, image_operation, can_send(image), 'result',
                                    self.provider, photo[0], corrected[0])
        if progress is Progress.BLOCKED:
            return await run_synthetic(self._block_unsent, draft, text_operation, image_operation)
        if progress is not Progress.READY:
            return progress
        result = await run_synthetic(self.drafts.artifact, draft, 'result')
        return await run_synthetic(self._settle, draft, gate, context, image_operation, result[1])

    async def _send(self, draft, operation, permits, slot, provider, *args):
        claim = await run_synthetic(self.journal.claim, operation, permits)
        if not claim or not await run_synthetic(self.journal.begin, claim, permits):
            return Progress.BLOCKED if await run_synthetic(self.journal.state, operation) is State.BLOCKED else Progress.HOLD
        try:
            payload = await provider(*args)
            if slot == 'corrected' and (type(payload) is not str or not 1 <= len(payload) <= 300):
                raise ValueError('Invalid fixture correction.')
            await run_synthetic(self.drafts.save_outcome, draft, slot, payload)
        except Exception:
            await run_synthetic(self.journal.finish, claim, State.UNCERTAIN)
            await run_synthetic(self.finance.hold, draft)
            return Progress.HOLD
        return Progress.READY

    def _block_unsent(self, draft, text, image):
        status = self.finance.status(draft)
        if status is None:
            return Progress.BLOCKED
        # Do not release an entitlement when either request might still be running.
        text_state = self.journal.state(text)
        text_safe = text_state is State.COMPLETED or self.journal.cancel(text)
        if text_safe and self.journal.cancel(image):
            self.finance.release_unsent(draft)
            return Progress.BLOCKED
        return Progress.HOLD

    def _settle(self, draft, gate, context, operation, proof):
        if (self.journal.state(operation) is State.COMPLETED
                and self.finance.status(draft) is not SettlementState.CHARGED):
            # A restored fixture ledger must not re-charge a completed dispatch.
            return Progress.HOLD
        if not self.journal.record_saved(operation, proof):
            return Progress.HOLD
        if self.finance.status(draft) is not SettlementState.CHARGED:
            if not gate.allows(context(draft, Stage.BEFORE_PAID_OPERATION)):
                self.finance.hold(draft)
                return Progress.HOLD
            if not self.finance.confirm_result(draft, proof) or not self.finance.settle(draft, proof):
                return Progress.HOLD
        # Recheck the bound charge evidence, including the crash-after-debit path.
        if not self.finance.settle(draft, proof):
            return Progress.HOLD
        return (Progress.DELIVERABLE if self.journal.record_saved(operation, proof, completed=True)
                else Progress.HOLD)
