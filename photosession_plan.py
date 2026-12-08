"""Per-frame art direction shared by MAX and Web photosessions."""

from image_service import NY_RED_WOMAN_HEAD_POSES


def frame_style(template, index):
    """Return zero-based earlier frame indices and shared image options."""
    options = {}
    references = ()
    if template == 'mom_daughter' and index > 0:
        references = (0,)
    elif template == 'rabbit' and index > 0:
        references = tuple(range(index))
    elif template == 'mom_daughter_5':
        if index == 0:
            options['image_size'] = '1536x1024'
        elif index == 2:
            references = (0,)
        elif index in (3, 4):
            references = (1,)
    elif template == 'woman_red':
        if index == 1:
            references = (0,)
        elif index in (3, 4):
            references = (2,)
            options['style_reference_scope'] = 'wardrobe' if index == 3 else 'all'
        options['pose_instruction'] = NY_RED_WOMAN_HEAD_POSES[index]
    return references, options
