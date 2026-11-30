"""Projection of allowlisted order facts. Rows, receipts and URLs never become DTOs."""
from datetime import datetime

from entitlements.legacy_reader import PHOTO_SIZES

# The TEST snapshot mirrors these tables and only the source columns named here.
# The authoritative native owner is asserted independently by account_data_orders.
SOURCES = {
    'payment_orders': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt"),
    'photo_orders': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt",
                     'generation_status', 'tariff'),
    'audio_orders': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt",
                     'submit_started', "NULLIF(job_id,'') IS NOT NULL AS has_job", 'running', 'delivered',
                     'failed', 'free_access',
                     "CASE WHEN json_valid(tracks_json) THEN json_array_length(tracks_json)>0 ELSE 0 END AS has_result"),
    'musical_orders': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt",
                       'running', 'delivered', 'failed', 'input_ready', "NULLIF(result_url,'') IS NOT NULL AS has_result"),
    'animation_orders': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt",
                         'quantity', 'is_admin', 'promo_bonus'),
    'cartoon_orders': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt",
                       "NULLIF(result_url,'') IS NOT NULL AS has_result"),
    'ded_moroz_payments': ('status', 'paid_at', "NULLIF(provider_payment_id,'') IS NOT NULL AS receipt", 'claimed_id'),
}


SOURCE_PRODUCTS = {
    'payment_orders': {'postcards', 'vision-board'}, 'photo_orders': {'photosessions'},
    'audio_orders': {'songs'}, 'musical_orders': {'musical-postcards'}, 'animation_orders': {'animation'},
    'cartoon_orders': {'cartoons'}, 'ded_moroz_payments': {'ded-moroz'},
}


def paid_with_receipt(row):
    if not row['receipt'] or not row['paid_at']:
        return False
    try:
        datetime.fromisoformat(row['paid_at'])
    except (ValueError, TypeError):
        return False
    return True


def project_status(table, row, related=()):
    if row is None:
        return 'needs_review'
    status = row['status']
    if status == 'cancelled':
        return 'needs_review' if row['receipt'] or row['paid_at'] else 'cancelled'
    if status == 'pending':
        conflicting = (row['receipt'] or row['paid_at'] or
                       any(row.get(key) for key in ('delivered', 'running')) or
                       (table == 'photo_orders' and row['generation_status'] != 'awaiting_payment') or
                       (table == 'ded_moroz_payments' and row['claimed_id'] is not None) or
                       (table == 'animation_orders' and bool(related)))
        return 'needs_review' if conflicting else 'awaiting_payment'
    if table == 'animation_orders' and (row['is_admin'] or row['promo_bonus']):
        return 'needs_review'
    if (status not in {'paid', 'completed', 'manual'} or
            (table != 'cartoon_orders' and status != 'paid') or
            not paid_with_receipt(row)):
        return 'needs_review'

    if table == 'payment_orders':
        return 'paid'
    if table == 'photo_orders':
        state = row['generation_status']
        expected = PHOTO_SIZES.get(row['tariff'])
        if (expected is None or len(related) > expected
                or any(type(item['slot']) is not int or not 1 <= item['slot'] <= expected
                       or item['delivered'] not in (0, 1) for item in related)):
            return 'needs_review'
        if state == 'completed':
            if len(related) != expected:
                return 'needs_review'
            return 'delivered' if all(item['delivered'] == 1 for item in related) else 'ready'
        if state in ('generating', 'running', 'processing') or (state == 'queued' and related):
            return 'running'
        return 'queued' if state == 'queued' else 'needs_review'

    if table in ('audio_orders', 'musical_orders'):
        if row['failed'] or (row.get('submit_started') and not row.get('has_job')):
            return 'needs_review'
        if table == 'audio_orders' and row['free_access']:
            return 'needs_review'
        if row['delivered']:
            return 'needs_review' if row['running'] or not row['has_result'] else 'delivered'
        if row.get('has_result'):
            return 'ready'
        if row['running'] or row.get('has_job'):
            return 'running'
        return 'queued' if table == 'audio_orders' or row['input_ready'] else 'paid'

    if table == 'cartoon_orders':
        if status == 'completed':
            return 'ready' if row['has_result'] else 'needs_review'
        return 'needs_review' if status == 'manual' or row['has_result'] else 'queued'

    if table == 'animation_orders':
        states = {item['status'] for item in related}
        if (row['quantity'] < 1 or len(related) > row['quantity'] or
                states - {'queued', 'creating', 'processing', 'ready', 'delivered'} or
                any(not item['matches_owner'] or type(item['slot']) is not int
                    or not 1 <= item['slot'] <= row['quantity']
                    or (item['status'] == 'creating' and not item['has_task']) for item in related)):
            return 'needs_review'
        if len(related) == row['quantity'] and states == {'delivered'}:
            return 'delivered'
        if len(related) == row['quantity'] and states <= {'ready', 'delivered'}:
            return 'ready'
        return 'running' if states - {'queued'} else ('queued' if related else 'paid')

    if not row['claimed_id']:
        return 'needs_review'
    if len(related) != 1:
        return 'needs_review'
    item = related[0]
    state = item['status']
    if state == 'done' and item['has_result']:
        return 'delivered' if item['notified'] else 'ready'
    if state == 'cancelled':
        return 'cancelled'
    if state in ('audio_queued', 'video_queued'):
        return 'queued'
    if state in ('audio_publish', 'audio_ready', 'editing', 'polling', 'download', 'render'):
        return 'running'
    return 'paid' if state == 'input' else 'needs_review'
