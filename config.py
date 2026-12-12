"""Настройки из .env и окружения; окружение имеет приоритет."""

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit
import re

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
MAX_API_URL = "https://platform-api2.max.ru"
DEFAULT_BOT_LINK = "https://max.ru/se14596751_1_bot"


def validate_bot_link(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or parsed.netloc != "max.ru" or parsed.query or parsed.fragment
            or not re.fullmatch(r"/[A-Za-z0-9_.-]+/?", parsed.path)):
        raise ValueError("BOT_LINK должен быть публичной ссылкой https://max.ru/имя_бота без параметров.")
    return value.rstrip("/")


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    photo_path: Path
    image_api_key: str | None = field(default=None, repr=False)
    image_model: str = ""
    storage_bucket: str | None = None
    storage_endpoint_url: str = "https://storage.yandexcloud.net"
    storage_region: str = "ru-central1"
    storage_access_key_id: str | None = field(default=None, repr=False)
    storage_secret_access_key: str | None = field(default=None, repr=False)
    storage_public_base_url: str | None = None
    prodamus_domain: str | None = None
    prodamus_secret_key: str | None = field(default=None, repr=False)
    prodamus_return_url: str | None = None
    prodamus_webhook_url: str | None = None
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 8080
    openai_proxy_url: str | None = None
    image_quality: str = "high"
    admin_user_id: int | None = None
    bot_link: str = DEFAULT_BOT_LINK
    ttapi_key: str | None = field(default=None, repr=False)
    yandex_metrika_counter_id: str | None = None
    yandex_metrika_oauth_token: str | None = field(default=None, repr=False)
    piapi_key: str | None = field(default=None, repr=False)
    private_media_enabled: bool = False
    private_media_bucket: str | None = None
    private_media_registry: Path = BASE_DIR / 'private_media.sqlite3'
    private_media_access_key_id: str | None = field(default=None, repr=False)
    private_media_secret_access_key: str | None = field(default=None, repr=False)
    private_media_products: frozenset[str] = frozenset()
    private_media_pilot_user_id: int | None = field(default=None,repr=False)
    private_media_read_only: bool = False
    private_media_storage_verified: bool = False
    private_media_principals: frozenset[str] = field(default_factory=frozenset,repr=False)
    private_media_profile: str = 'strict'
    private_media_yandex_folder_id: str | None = field(default=None,repr=False)
    private_media_runtime_principal: str | None = field(default=None,repr=False)
    private_media_legacy_principals: frozenset[str] = field(default_factory=frozenset,repr=False)
    private_media_yandex_controls_verified: bool = False
    max_linking_enabled: bool = False

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv(BASE_DIR / ".env", override=False)
        token = os.environ.get("MAX_BOT_TOKEN", "").strip()
        if not token:
            raise ValueError("Задайте MAX_BOT_TOKEN в переменных окружения.")

        photo_path = Path(os.environ.get("PHOTO_PATH", "assets/photo.jpg")).expanduser()
        if not photo_path.is_absolute():
            photo_path = BASE_DIR / photo_path
        image_api_key = os.environ.get("IMAGE_API_KEY", "").strip() or None
        image_model = os.environ.get("IMAGE_MODEL", "").strip()
        admin_raw = os.environ.get("ADMIN_USER_ID", "").strip()
        try:
            admin_user_id = int(admin_raw) if admin_raw else None
        except ValueError:
            raise ValueError("ADMIN_USER_ID должен быть положительным числовым user_id или пустым.") from None
        if admin_user_id is not None and admin_user_id <= 0:
            raise ValueError("ADMIN_USER_ID должен быть положительным числовым user_id или пустым.")
        private_flag = os.environ.get('PRIVATE_MEDIA_ENABLED', 'false').strip().lower()
        if private_flag not in ('true', 'false'):
            raise ValueError('PRIVATE_MEDIA_ENABLED должен быть true или false.')
        from media_policy import PRODUCTS
        products=frozenset(filter(None,(v.strip() for v in os.environ.get('PRIVATE_MEDIA_PRODUCTS','').split(','))))
        if products-PRODUCTS:raise ValueError('Неизвестный PRIVATE_MEDIA_PRODUCTS.')
        pilot=os.environ.get('PRIVATE_MEDIA_PILOT_USER_ID','').strip()
        if pilot and (not pilot.isascii() or not pilot.isdecimal() or int(pilot)<=0 or int(pilot)!=admin_user_id):
            raise ValueError('Private media pilot must be the configured administrative account.')
        read_only=os.environ.get('PRIVATE_MEDIA_READ_ONLY','false').strip().lower()
        if read_only not in ('true','false'):raise ValueError('PRIVATE_MEDIA_READ_ONLY must be true or false.')
        verified=os.environ.get('PRIVATE_MEDIA_STORAGE_VERIFIED','false').strip().lower()
        if verified not in ('true','false'):raise ValueError('PRIVATE_MEDIA_STORAGE_VERIFIED must be true or false.')
        principals=frozenset(filter(None,(v.strip() for v in os.environ.get('PRIVATE_MEDIA_PRINCIPALS','').split(','))))
        if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',v) for v in principals):raise ValueError('Invalid private media principal allowlist.')
        profile=os.environ.get('PRIVATE_MEDIA_PROFILE','strict').strip()
        if profile not in ('strict','yandex-v1'):raise ValueError('Invalid private media profile.')
        folder=os.environ.get('PRIVATE_MEDIA_YANDEX_FOLDER_ID','').strip() or None
        runtime=os.environ.get('PRIVATE_MEDIA_RUNTIME_PRINCIPAL','').strip() or None
        legacy=frozenset(filter(None,(v.strip() for v in os.environ.get('PRIVATE_MEDIA_LEGACY_PRINCIPALS','').split(','))))
        if any(not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',v) for v in (*legacy,*(v for v in (folder,runtime) if v))):
            raise ValueError('Invalid private media identity.')
        controls=os.environ.get('PRIVATE_MEDIA_YANDEX_CONTROLS_VERIFIED','false').strip().lower()
        if controls not in ('true','false'):raise ValueError('Invalid Yandex controls confirmation.')
        return cls(
            token=token,
            max_linking_enabled=os.getenv("MAX_ACCOUNT_LINKING_ENABLED", "false")=="true",
            photo_path=photo_path,
            image_api_key=image_api_key,
            ttapi_key=os.environ.get("TTAPI_KEY", "").strip() or None,
            piapi_key=os.environ.get("PIAPI_KEY", "").strip() or None,
            yandex_metrika_counter_id=os.environ.get("YANDEX_METRIKA_COUNTER_ID", "").strip() or None,
            yandex_metrika_oauth_token=os.environ.get("YANDEX_METRIKA_OAUTH_TOKEN", "").strip() or None,
            image_model=image_model,
            admin_user_id=admin_user_id,
            bot_link=validate_bot_link(os.environ.get("BOT_LINK", "").strip() or DEFAULT_BOT_LINK),
            image_quality=os.environ.get("IMAGE_QUALITY", "").strip() or "high",
            openai_proxy_url=os.environ.get("OPENAI_PROXY_URL", "").strip() or None,
            storage_bucket=os.environ.get("STORAGE_BUCKET", "").strip() or None,
            storage_endpoint_url=os.environ.get(
                "STORAGE_ENDPOINT_URL", "https://storage.yandexcloud.net"
            ).strip() or "https://storage.yandexcloud.net",
            storage_region=os.environ.get("STORAGE_REGION", "ru-central1").strip(),
            storage_access_key_id=os.environ.get("STORAGE_ACCESS_KEY_ID", "").strip() or None,
            storage_secret_access_key=os.environ.get("STORAGE_SECRET_ACCESS_KEY", "").strip() or None,
            storage_public_base_url=os.environ.get("STORAGE_PUBLIC_BASE_URL", "").strip() or None,
            prodamus_domain=os.environ.get("PRODAMUS_DOMAIN", "").strip() or None,
            prodamus_secret_key=os.environ.get("PRODAMUS_SECRET_KEY", "").strip() or None,
            prodamus_return_url=os.environ.get("PRODAMUS_RETURN_URL", "").strip() or None,
            prodamus_webhook_url=os.environ.get("PRODAMUS_WEBHOOK_URL", "").strip() or None,
            webhook_host=os.environ.get("WEBHOOK_HOST", "0.0.0.0").strip(),
            webhook_port=int(os.environ.get("WEBHOOK_PORT", "8080")),
            private_media_enabled=private_flag == 'true',
            private_media_bucket=os.environ.get('PRIVATE_MEDIA_BUCKET', '').strip() or None,
            private_media_registry=Path(os.environ.get('PRIVATE_MEDIA_REGISTRY', str(BASE_DIR / 'private_media.sqlite3'))),
            private_media_access_key_id=os.environ.get('PRIVATE_MEDIA_ACCESS_KEY_ID', '').strip() or None,
            private_media_secret_access_key=os.environ.get('PRIVATE_MEDIA_SECRET_ACCESS_KEY', '').strip() or None,
            private_media_products=products,
            private_media_pilot_user_id=int(pilot) if pilot else None,
            private_media_read_only=read_only=='true',
            private_media_storage_verified=verified=='true',
            private_media_principals=principals,
            private_media_profile=profile,
            private_media_yandex_folder_id=folder,
            private_media_runtime_principal=runtime,
            private_media_legacy_principals=legacy,
            private_media_yandex_controls_verified=controls=='true',
        )


# Existing postcard prompts moved verbatim; shared by legacy callers and the builder.
FACE_ORIENTATION_REQUIREMENT = (
    "FACE ORIENTATION: If the person in the reference photo is looking sideways or in profile, "
    "turn their head and face to look directly at the camera. The eyes must look straight ahead."
)
from mothers_day import CARD_PROMPT as MOTHER_CARD_PROMPT, BIRTHDAY_CARD_PROMPT

POSTCARD_PROMPTS = {
    "mode_mother": MOTHER_CARD_PROMPT,
    "mode_mother_bday": BIRTHDAY_CARD_PROMPT,
    "mode_teacher": (
        "Create a beautiful, elegant greeting card for a teacher. The background and thematic elements "
        "must be directly related to the following subject: {teacher_info}. Preserve the person's face "
        "exactly as in the reference photo. Add elegant typography elements. DO NOT ADD text unless specified."
    ),
    "mode_coach": (
        "Create a beautiful, dynamic greeting card for a sports coach. The background and thematic elements "
        "must be directly related to the following sport: {coach_info}. Preserve the person's face "
        "exactly as in the reference photo. Add elegant typography elements. DO NOT ADD text unless specified."
    ),
    "mode_ny": (
        "Beautiful New Year greeting card. Place the person from the reference photo in a cozy winter outfit. "
        "Add festive elements: Christmas tree, snow, garlands, gifts. Leave a large empty space at the bottom. "
        "If the person in the reference photo is wearing a summer hat, cap, or no hat, replace it with a stylish winter knitted hat (beanie) to match the snowy atmosphere. Keep the person's face exactly as in the reference."
    ),
    "mode_ny_family": (
        "Replace headwear with a winter hat ONLY if the person in the reference photo is wearing a hat/cap, or if it's a child. "
        "Otherwise, keep the original hairstyle. Place all people from the reference photo together in a cozy winter atmosphere. "
        "Keep all faces exactly as in the reference. Add Christmas tree, snow, gifts. Leave a large empty space at the bottom."
    ),
    "mode_bday_old_elegant": (
        "Elegant Birthday card for a mature person (50+). Keep natural age, wrinkles, and facial features. "
        "Use soft lighting, elegant flowers, and minimal decorations. Leave empty space for text."
    ),
    "mode_halloween": (
        "Cozy Halloween card with pumpkins, autumn leaves, and warm fairy lights. Keep it cute and not scary. "
        "Preserve the person's face exactly. Leave empty space for text."
    ),
    "mode_ny_cozy": (
        "Cozy New Year greeting card. Warm fireplace, soft blankets, fairy lights, hot cocoa. "
        "Place the person from the reference photo in a cozy winter sweater. Keep the face exactly as in the reference. Leave empty space for text."
    ),
    "mode_ny_fairytale": (
        "Fairy-tale winter greeting card. Snow-covered pine trees, ice castle in the background, magical glowing lights. "
        "Place the person in an elegant winter coat. Keep the face exactly as in the reference. Leave empty space for text."
    ),
    "mode_ny_elegant": (
        "Elegant New Year party greeting card. Champagne glasses, golden decorations, festive bokeh. "
        "Place the person in a stylish evening outfit. Keep the face exactly as in the reference. Leave empty space for text."
    ),
    "mode_bday_young": (
        "Vibrant Birthday greeting card. Place the young person from the reference photo in a celebratory pose "
        "with balloons, confetti, and a festive cake. Leave a large empty space at the bottom."
    ),
    "mode_bday_old": (
        "Elegant Birthday greeting card for a mature person (50-70 years old). Do NOT make the person look younger, "
        "keep natural wrinkles. Place them in a sophisticated, warm setting with elegant flowers, a cake, and soft lighting. "
        "Leave a large empty space at the bottom."
    ),
    "mode_8march": (
        "Beautiful 8 March greeting card. Place the woman from the reference photo surrounded by spring flowers, "
        "tulips, and mimosa. Warm spring lighting. Leave a large empty space at the bottom."
    ),
    "mode_goodmorning": (
        "Beautiful Good Morning greeting card. Warm sunrise lighting, coffee cup, soft morning atmosphere. "
        "Place the person from the photo looking fresh and happy. Leave a large empty space at the bottom."
    ),
    "mode_modern_card": (
        "Aesthetic scrapbook style greeting card. The reference photo is placed in the center or slightly to the right with torn paper edges. "
        "The background is a soft, blurred autumn or spring cityscape with warm lighting. "
        "Add beautiful decorative elements: drawn hearts, brush strokes, soft pastel colors, subtle doodles. "
        "Keep the person's face EXACTLY as in the reference photo. "
        "Leave plenty of empty space on the left side or at the top for custom text. Cinematic lighting, highly detailed."
    ),
}

POSTCARD_PROMPTS = {mode: prompt + " " + FACE_ORIENTATION_REQUIREMENT for mode, prompt in POSTCARD_PROMPTS.items()}
POSTCARD_TEMPLATES = {mode: {"name": mode, "prompt": prompt} for mode, prompt in POSTCARD_PROMPTS.items()}

# Titles are metadata; prompt strings above remain byte-for-byte identical.
for _key, _title in {
    'mode_bday_young':'Детский / Молодым','mode_bday_old':'Для старших',
    'mode_bday_old_elegant':'Элегантный','mode_ny':'Классика','mode_ny_family':'Семейный',
    'mode_ny_cozy':'Уютный','mode_ny_fairytale':'Зимняя сказка','mode_ny_elegant':'Элегантный Новый год',
    'mode_goodmorning':'С добрым утром','mode_mother':'Для мамы','mode_mother_bday':'На день рождения маме',
    'mode_halloween':'Хэллоуин','mode_8march':'8 Марта','mode_teacher':'Учителям','mode_coach':'Тренерам',
}.items():
    POSTCARD_TEMPLATES[_key]['name'] = _title
from newyear_cards import TEMPLATES as _NEWYEAR_SCENES
POSTCARD_TEMPLATES.update({'ny_'+key: {'name': scene.title, 'prompt': scene.scene}
                           for key, scene in _NEWYEAR_SCENES.items()})

# Shared guardrails for every branch of the isolated postcard builder.
# Template prompt strings above are deliberately not rewritten.
POSTCARD_REFERENCE_RULES = (
    "REFERENCE IDENTITY AND NATURAL ANATOMY — STRICT REQUIREMENTS: "
    "Keep each reference subject individually recognizable. For people preserve facial proportions, "
    "distinctive features, age, skin tone and hairstyle; do not replace them with a generic face, "
    "beautify away identity, merge identities or clone the same face onto different people. "
    "For animals preserve species, muzzle, ears, fur colors and distinctive markings. "
    "For cars and other objects preserve their recognizable make/model characteristics, "
    "body shape, colors, proportions and distinguishing details. "
    "No extra or missing limbs, duplicated heads or bodies, fused anatomy, detached hands, "
    "extra fingers, malformed joints or impossible bends. Use the correct anatomy for the species; "
    "visible human hands must have anatomically correct fingers. Do not invent extra wheels or "
    "duplicate parts of vehicles. Respect natural occlusion instead of forcing all limbs into view. "
    "Do not accidentally add, remove, merge or duplicate reference subjects. "
    "Identity does not require a frozen pose: people may naturally change head direction, "
    "hand gestures and body position, with physically plausible joints, perspective and proportions. "
    "Allow natural smiles and occasion-appropriate expressions while retaining facial identity. "
    "Keep animals and objects structurally recognizable across viewpoint changes. "
    "Prioritize identity and correct anatomy over decorative effects or an exaggerated pose."
)
