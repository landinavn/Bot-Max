"""One presentation policy for outgoing MAX keyboards; actions are never rewritten."""

import unicodedata

# Conservative width budget for one half of a narrow mobile message bubble.
MAX_PAIR_WIDTH = 18


def _get(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def label_width(text):
    """Approximate visible width; combining marks do not consume a separate cell."""
    return sum(
        0 if unicodedata.category(char) in {'Mn', 'Me', 'Cf'} else
        2 if unicodedata.east_asian_width(char) in {'W', 'F'} else 1
        for char in text
    )


def full_width(button):
    text = _get(button, 'text')
    if not isinstance(text, str):
        return True
    payload = _get(button, 'payload', '')
    label = text.strip().casefold()
    return ('\n' in text or label_width(text) > MAX_PAIR_WIDTH
            or text.lstrip().startswith(('🏠', '⬅', '🔙'))
            or label in {'назад', 'главное меню', 'главный экран', 'на главную'}
            or (isinstance(payload, str) and
                (payload.startswith('back_to_') or payload in {'open_main_menu', 'home', 'back'})))


def layout_rows(rows):
    """Keep exact flattened order; at most two short buttons share a row."""
    result, pending = [], []
    for row in rows:
        for button in row:
            if full_width(button):
                if pending:
                    result.append(pending)
                    pending = []
                result.append([button])
            else:
                pending.append(button)
                if len(pending) == 2:
                    result.append(pending)
                    pending = []
    if pending:
        result.append(pending)
    return result


def layout_attachments(attachments):
    """Copy only changed keyboard containers; leave media and caller data untouched."""
    if not attachments:
        return attachments
    result = []
    changed = False
    for attachment in attachments:
        kind = _get(attachment, 'type')
        if getattr(kind, 'value', kind) != 'inline_keyboard':
            result.append(attachment)
            continue
        payload = _get(attachment, 'payload')
        rows = _get(payload, 'buttons')
        if not isinstance(rows, (list, tuple)) or not all(isinstance(row, (list, tuple)) for row in rows):
            result.append(attachment)
            continue
        arranged = layout_rows(rows)
        if arranged == rows:
            result.append(attachment)
            continue
        if isinstance(attachment, dict) and isinstance(payload, dict):
            result.append({**attachment, 'payload': {**payload, 'buttons': arranged}})
        elif hasattr(attachment, 'model_copy') and hasattr(payload, 'model_copy'):
            result.append(attachment.model_copy(update={'payload': payload.model_copy(update={'buttons': arranged})}))
        else:
            result.append(attachment)
            continue
        changed = True
    return result if changed else attachments


def layout_call(args, kwargs, attachment_position):
    """Support both SDK positional and keyword calls without changing any other argument."""
    if 'attachments' in kwargs:
        # Preserve Python's duplicate-argument error, rather than silently accepting it.
        if len(args) > attachment_position:
            return args, kwargs
        arranged = layout_attachments(kwargs['attachments'])
        if arranged is kwargs['attachments']:
            return args, kwargs
        return args, {**kwargs, 'attachments': arranged}
    if len(args) > attachment_position:
        arranged = layout_attachments(args[attachment_position])
        if arranged is args[attachment_position]:
            return args, kwargs
        values = list(args)
        values[attachment_position] = arranged
        return tuple(values), kwargs
    return args, kwargs
