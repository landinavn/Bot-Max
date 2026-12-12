"""Shared MAX and Web seasonal postcard catalogue and artwork direction."""

from config import POSTCARD_REFERENCE_RULES

CALENDAR_TEMPLATE = "ussrcalendar2027"
CHRISTMAS_TEMPLATE = "vintagechristmascard"
CHRISTMAS_SCENE = (
    "Create a nostalgic vintage Christmas postcard with the warmth of a family Christmas at home. "
    "Set the scene beside a cozy fireplace with stockings on the mantel, an evergreen wreath, "
    "candlelight and classic Christmas decorations. Use a warm red, evergreen and ivory cream palette, "
    "subtle antique print texture and warm firelight. Keep all faces clear and natural. "
    "Use specifically Christmas imagery, avoiding New Year countdowns, fireworks, champagne and party confetti."
)
SNOWGLOBE_TEMPLATE = "sfamilysnowglobe"
SEASONAL_SCENES = {
    CHRISTMAS_TEMPLATE: CHRISTMAS_SCENE,
    CALENDAR_TEMPLATE: (
        "Create a Soviet-era retro illustrated calendar cover scene with the supplied people. "
        "Use warm cream paper texture, muted brick red, pine green and ochre, hand-painted gouache, "
        "subtle lithographic grain, snow-covered fir branches, vintage glass ornaments and a winter village. "
        "The upper half should read as a complete family portrait. Keep all faces and important visuals "
        "within the upper 48% of the vertical canvas. The calendar grid and year will be printed locally; "
        "do not draw a calendar, letters, numbers, official emblems or logos."
    ),
    SNOWGLOBE_TEMPLATE: (
        "Create a winter family postcard with all supplied people visibly inside one large clear glass "
        "snow globe. Keep the globe's full outline and wooden pedestal visible above the greeting area. "
        "Inside, show a miniature winter scene with tiny fir trees, warm lights and gently falling snow. "
        "Use cool sapphire and snowy ivory with warm amber highlights. Keep all faces unobstructed by "
        "reflections, snow or spherical distortion. Do not place any participant outside the globe."
    ),
}


def seasonal_catalog(events, groups):
    return (
        {**events, "christmas": "Рождество"},
        {**groups, "newyear": groups["newyear"] + (
            ("Календарь в советской ретроэстетике", CALENDAR_TEMPLATE),
            ("Семья внутри снежного шара", SNOWGLOBE_TEMPLATE),
        ), "christmas": (("Винтажное Рождество", CHRISTMAS_TEMPLATE),)},
    )


def seasonal_portrait(template, group):
    return (SEASONAL_SCENES[template] +
            f" Show exactly {group.people_count} distinct participants from the supplied photo references. "
            + group.composition)


def caption_prompt(prompt, text, template=None, *, reference_zone=None):
    from postcard_caption import caption_zone

    zone = caption_zone(text, template)
    if zone is None:
        reserved = "Continue the scene through the lower foreground without reserving any space for a greeting."
    else:
        center, height, width = zone
        reserved = (f"Keep a quiet centered area, {height}% of the final image height and {width}% of its width, "
                    f"centered at {center}% of the final image height measured from the top. "
                    "Continue the scene at the edges of this area. Keep faces and important objects outside it.")

    if reference_zone is not None:
        opening = "Extend the natural floor below the subjects "
        ending = "Render no text, even in the reserved area. " + reference_zone
        before, separator, after = prompt.partition(opening)
        if not separator or ending not in after:
            raise ValueError("Unsupported MAX reference layout")
        _, _, remainder = after.partition(ending)
        floor = ("Keep the existing floor, landing or carpet from the reference as part of the scene. "
                 if zone is None else reference_zone + " ")
        return before + floor + reserved + " Do not paint a panel, frame, text or watermark." + remainder

    prompt = prompt.removesuffix(POSTCARD_REFERENCE_RULES).rstrip()
    for clause in (
        "Leave a large empty space at the bottom.",
        "Leave empty space for text.",
        "Keep the bottom third uncluttered for a greeting applied later.",
        "Keep the bottom 22% empty for a greeting added later by software; keep faces outside this area.",
        "Leave plenty of empty space on the left side or at the top for custom text.",
    ):
        prompt = prompt.replace(clause, "")
    if template == CALENDAR_TEMPLATE:
        layout = ("Compose the portrait above the halfway point. The year and calendar grid will be added "
                  "by software across the bottom 41% of the canvas.")
        if zone is not None:
            layout += " " + reserved
        else:
            layout += " Reserve only the calendar area, with no separate space for a greeting."
    else:
        layout = reserved
    return (prompt + "\nFor the final layout, this direction supersedes earlier text-area directions. "
            + layout + " Do not paint a blank panel, writing, lettering or watermarks.")
