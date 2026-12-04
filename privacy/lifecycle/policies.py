"""Versioned retention proposals. Eligibility is available only in TEST."""
from calendar import monthrange
from dataclasses import dataclass
from datetime import timedelta, timezone
from enum import StrEnum
import re

from privacy.errors import InvalidPrivacyInput
from privacy.models import utc_timestamp

from .models import Anchor, Category, OrderState, PHOTOS, Reason, WORKS


class PolicyStatus(StrEnum):
    DRAFT = 'draft'
    APPROVED = 'approved'
    ACTIVE = 'active'
    RETIRED = 'retired'


class ExpiryAction(StrEnum):
    REVIEW = 'review_before_any_action'
    PLAN_ONLY = 'plan_only'


OPEN_ORDERS = frozenset(set(OrderState) - {OrderState.NONE, OrderState.COMPLETED})


@dataclass(frozen=True)
class Rule:
    categories: frozenset[Category]
    purpose: str
    anchor: Anchor
    days: int = 0
    months: int = 0
    action: ExpiryAction = ExpiryAction.PLAN_ONLY
    exceptions: frozenset[Reason] = frozenset({Reason.OPEN_ORDER, Reason.PAID_RIGHT})
    extensions: frozenset[Reason] = frozenset({Reason.ESTABLISHED_HOLD, Reason.EXTERNAL_POST_UNKNOWN})

    def __post_init__(self):
        if (not isinstance(self.categories, frozenset) or not self.categories
                or any(not isinstance(value, Category) for value in self.categories)
                or not isinstance(self.purpose, str) or not self.purpose.strip()
                or not isinstance(self.anchor, Anchor) or not isinstance(self.action, ExpiryAction)
                or type(self.days) is not int or type(self.months) is not int
                or not (0 <= self.days <= 3650 and 0 <= self.months <= 120)
                or bool(self.days) == bool(self.months)):
            raise InvalidPrivacyInput('Invalid retention rule.')

    def deadline(self, start):
        utc_timestamp(start)
        start = start.astimezone(timezone.utc)
        if self.days:
            return start + timedelta(days=self.days)
        year, month = divmod(start.year * 12 + start.month - 1 + self.months, 12)
        return start.replace(year=year, month=month + 1,
                             day=min(start.day, monthrange(year, month + 1)[1]))


@dataclass(frozen=True)
class Policy:
    version: str
    status: PolicyStatus
    rules: tuple[Rule, ...]
    environment: str = 'DRAFT'

    def __post_init__(self):
        if (not isinstance(self.version, str) or not re.fullmatch(r'[A-Za-z0-9._-]{1,64}', self.version)
                or not isinstance(self.status, PolicyStatus) or self.environment not in ('DRAFT', 'TEST')
                or (self.status is not PolicyStatus.DRAFT and self.environment != 'TEST')
                or not isinstance(self.rules, tuple)):
            raise InvalidPrivacyInput('Invalid or non-synthetic retention policy.')
        categories = set()
        for rule in self.rules:
            if not isinstance(rule, Rule) or rule.categories & categories:
                raise InvalidPrivacyInput('Overlapping or invalid retention rules.')
            categories.update(rule.categories)

    def rule_for(self, category):
        return next((rule for rule in self.rules if category in rule.categories), None)

    @property
    def allows_planning(self):
        return self.environment == 'TEST' and self.status is PolicyStatus.ACTIVE


PROPOSED = Policy('privacy-1.1A-draft-1', PolicyStatus.DRAFT, (
    Rule(frozenset({Category.TEMPORARY}), 'Retry and finalize processing', Anchor.PROCESSING_FINISHED, days=1),
    Rule(PHOTOS, 'Fulfil and verify the order', Anchor.ORDER_COMPLETED, days=30),
    Rule(frozenset({Category.DRAFT}), 'Resume preparation', Anchor.LAST_DRAFT_ACTIVITY, days=7),
    Rule(WORKS, 'Download or redeliver a completed work', Anchor.WORK_COMPLETED, months=12),
))
