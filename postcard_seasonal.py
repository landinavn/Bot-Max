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


def caption_prompt(prompt, text, template=None):
    # Keep the existing composition and identity instructions while replacing the broad
    # empty area requested by legacy postcard prompts. The actual greeting stays local.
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
        area = ("Compose the portrait above the halfway point. The year and calendar grid will be added "
                "by software across the bottom 41% of the canvas.")
        if text:
            area += " Keep a modest naturally quiet strip near the midpoint for a short greeting."
    elif text:
        area = ("Keep a modest, naturally uncluttered area in the lower part of the composition, "
                "centered around 86% of the image height or final crop. Keep faces and important "
                "elements above it, and continue the scenery to the edges.")
    else:
        area = "Continue the scenery naturally across the composition without a reserved text area."
    return (prompt + "\nFor the final layout, this direction supersedes earlier text-area directions. "
            + area + " Do not paint a blank panel, writing, lettering or watermarks.")
