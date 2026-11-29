"""Story and prompts for the two minute-long cards for mothers."""
from mother_storyboard_legacy_identity import BIRTHDAY_SHOTS as _BIRTHDAY_SHOTS, SHOTS as _MOTHER_SHOTS

POLICY = 'mother-festive-dress-six-shots-v4'
BIRTHDAY_POLICY = 'mother-birthday-festive-dress-six-shots-v3'
SHOT_SECONDS = 10
DURATION = 60

SINGLE_CHARACTER = (
    'Exactly ONE visible person: the adult mother in the reference. She is alone throughout. '
    'Every other area of the room is empty of people. No guests, children, background figures, '
    'human silhouettes or shadows of other people, faces in reflections, portraits, album photos, '
    'or hands entering from off screen. '
)
IVORY_DRESS = 'a solid ivory knee-length dress with short sleeves, a round neckline and matte fabric'
NO_CASUAL_CLOTHES = 'No jeans, denim, trousers, casual layers, or wardrobe changes. '
ROOM_BOUNDARIES = (
    'Frame only the room with solid, uninterrupted walls behind the furniture. '
    'No doors, doorways, arches, corridors or openings into adjoining rooms anywhere in frame. '
    'Keep the sunset window free of people, silhouettes and human reflections. '
)
SCENE_WARDROBE = (
    'Copy the approved light-colored festive dress exactly in every scene. Match its exact color, cut, '
    'length, neckline, sleeves, fabric, and any visible details or accessories. '
    'If the approved avatar does not show a light dress, always use ' + IVORY_DRESS + '. '
    + NO_CASUAL_CLOTHES
)
AVATAR_PROMPT = (
    'STYLE (ABSOLUTE PRIORITY)\n'
    'Create a single still from a stylized 3D animated family film in the style of Pixar/Disney. '
    'Build the woman as an original sculpted CGI character. Give her facial features clean sculpted forms, smooth '
    'painted skin, expressive animated eyes, sculpted locks of hair and the soft shading of a cartoon. '
    'Apply this rendering to her face, hands and clothing and to the entire room. '
    'No photorealistic portrait, live-action look or photo filter.\n\n'
    'LIKENESS\n'
    'Draw the face from scratch in the cartoon style. Take the shape of her face, eyes, nose and mouth '
    'from the supplied photo as a guide to her likeness. Preserve her visible age, complexion, exact '
    'hair color, hairstyle, hair length and parting. Keep natural adult proportions with a subtle slimming of '
    'the silhouette. Do not widen her torso or limbs or make her younger.\n\n'
    'OUTFIT\n'
    'Dress her in one light-colored festive dress. Keep the cut of the reference dress if visible, '
    'and keep its color if it is already light. If the clothing is unclear, dark or casual, use '
    + IVORY_DRESS + '. ' + NO_CASUAL_CLOTHES
    + '\n\nCOMPOSITION\n'
    'Exactly ONE visible person, the mother. Show her from head to knees at eye level, with space '
    'around her and a small closed-lip smile. Set her in a cozy living room at sunset. '
    'Keep the room empty of other people, portraits and reflected faces. '
    + ROOM_BOUNDARIES
    + 'One uninterrupted composition. No collage, readable text or watermarks. '
)
BIRTHDAY_DECOR = (
    'Cream-and-gold balloons stay by the window and warm fairy-light garlands stay along the sideboard. '
    'No age numbers or lettering. '
)

FRAME_IDENTITY = (
    'The supplied image is the APPROVED character master and the ONLY visual identity authority. '
    'Match its rendering style and level of cartoon stylization exactly. Copy her face shape, eyes, nose, lips, '
    'skin tone and visible age. Preserve her exact hair color, length, hairline, part and hairstyle. '
    'Lighting changes must never change the apparent color of her hair or dress. '
    'Use a natural, subtly streamlined silhouette relative to the source. If the approved figure is '
    'already slightly slimmed, retain it. Never enlarge her body, widen her torso or limbs, '
    'or distort her face or proportions. '
    + SCENE_WARDROBE
)
VIDEO_IDENTITY = (
    'The supplied first frame was built from the APPROVED character master and is the ONLY visual '
    'identity authority for this shot. Match its rendering style and level of cartoon stylization exactly. '
    'Keep her face shape, eyes, nose, lips, skin tone, visible age, exact hair color, hairline, '
    'part, length and hairstyle identical from the first frame to the last. '
    'Never enlarge her body, warp her face or change the color, cut, neckline, sleeves or fabric '
    'of her light-colored festive dress. Preserve every visible accessory. '
    'Lighting changes must never change the apparent color of her hair or dress. '
    + NO_CASUAL_CLOTHES
)
BASE = (
    'Horizontal 16:9. Wide or medium-wide eye-level shot with natural perspective. '
    'Her figure fills no more than 60% of frame height. Keep her head, hands and required props '
    'fully visible inside the central widescreen area. No close-ups, zoom, orbit or reframing. '
    'Same apartment: sunset window and wooden sideboard on the left, oval wooden dining table '
    'in the center, cream armchair and warm floor lamp on the right. Constant warm natural light. '
    + ROOM_BOUNDARIES
    + 'The sideboard holds the vase. Three cream place settings stay fixed at the table. '
    'Use only the specified scene props and keep them in the stated positions. '
    'No added characters, events, props, animals, text, subtitles, logos or watermarks. '
    'Mother is SILENT with gently closed lips. No speech, singing, humming, lip-sync, '
    'dialogue, voice-over or generated music.'
)
MOTION_RULE = (
    'One uninterrupted 10-second take with a locked camera. 0–2 s: hold the specified starting pose. '
    '2–7 s: perform only the specified action once, slowly. 7–10 s: hold the specified end pose '
    'with subtle breathing. Preserve her body shape and framing exactly as they appear in the input frame. '
    'No additional gestures, entrances, cuts, loops, or movements of unrelated props. '
    'Keep her alone and her lips closed for the entire shot.'
)


def _table_scene(shots, dessert):
    return (
        *shots[:3],
        {
            'label': 'Приглашение к готовому столу',
            'start': 'Wide view of mother alone beside the FULLY SET table, framed from head to knees. '
                     f'The whole {dessert}, three place settings and folded napkin are visible. '
                     'The bouquet stays on the sideboard. Frame the table against a solid wall.',
            'action': 'Looking only at the table, she makes one small open-palm gesture toward it, '
                      'then rests her hand. She keeps a closed-lip smile. '
                      'End state: she is still alone and all table items stay in place.',
        },
        *shots[4:],
    )


SHOTS = _table_scene(_MOTHER_SHOTS, 'pie')
BIRTHDAY_SHOTS = _table_scene(_BIRTHDAY_SHOTS, 'cake with three lit candles')
MOTHER_BASE = BASE + ' No birthday or Christmas decorations.'
BIRTHDAY_BASE = BASE + ' No Christmas decorations. ' + BIRTHDAY_DECOR


def storyboard(birthday=False):
    return (BIRTHDAY_POLICY, BIRTHDAY_SHOTS, BIRTHDAY_BASE) if birthday else (POLICY, SHOTS, MOTHER_BASE)


def image_prompt(index, *, birthday=False):
    _, shots, base = storyboard(birthday)
    return (SINGLE_CHARACTER + FRAME_IDENTITY + base + '\nFIRST FRAME ONLY: ' + shots[index]['start']
            + '\nShow only the stated starting pose and props, before the action. One image, no collage.')


def video_prompt(index, *, birthday=False):
    _, shots, base = storyboard(birthday)
    shot = shots[index]
    return (SINGLE_CHARACTER + VIDEO_IDENTITY + base + '\nSTARTING STATE: ' + shot['start'] + '\nACTION AND END STATE: '
            + shot['action'] + '\n' + MOTION_RULE)
