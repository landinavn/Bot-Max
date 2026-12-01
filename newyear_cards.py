"""New Year scenes, composition rules and statistics keys."""

from dataclasses import dataclass
import os
from pathlib import Path


MAX_REFERENCES = 6
MAX_PEOPLE = 12
REFERENCE_DIRECTORY = Path(__file__).with_name("newyear-card-references")
REFERENCE_LIMIT = 12 * 1024 * 1024
OPEN_EVENT = "open_newyear_cards_section"
CHOOSE_EVENT = "choose_newyear_card_template"
START_EVENT = "start_generation_newyear_card"
SUCCESS_EVENT = "generation_success_newyear_card"
FAILED_EVENT = "generation_failed_newyear_card"
REGENERATE_EVENT = "regenerate_newyear_card"
PURCHASE_EVENT = "purchase_after_newyear_card"


@dataclass(frozen=True)
class CardTemplate:
    title: str
    scene: str
    text_zone: str


TEMPLATES = {
    "stage_stars": CardTemplate(
        "Сцена и золотые звёзды",
        "Use a dark theatrical stage, deep burgundy velvet curtains and a warm overhead spotlight. "
        "Golden stars descend around the subjects, with subtle reflections on the stage floor. "
        "Wardrobe options include a burgundy velvet tuxedo with black satin lapels, a dress shirt and bow tie, "
        "or ivory tulle with an emerald velvet sash and gold shoes. Capture joyful wonder, with open "
        "recognizable faces even when someone glances up at the stars.",
        "Leave softly lit dark velvet behind the upper-center text zone. Concentrate the shower of "
        "stars off-center and below that zone so it stays calm and legible.",
    ),
    "luxury_tree": CardTemplate(
        "У роскошной ёлки",
        "Show an elegant palace interior with dark marble columns, a magnificent glowing Christmas tree, "
        "warm gold points of light and a few gift boxes. Use deep emerald velvet tailoring, a white "
        "shirt and bow tie, or a festive gold dress with a layered skirt. Give people relaxed poses and "
        "warm, delighted expressions. Frame full bodies when possible, or near full bodies for a larger group.",
        "Set the tree slightly off-center or back in the room so a dark, uncluttered upper-center "
        "area of the interior remains readable. Keep the brightest lights away from that area.",
    ),
    "grand_staircase": CardTemplate(
        "Парадная лестница",
        "Use a grand white marble staircase with a burgundy carpet runner, polished brass stair rods, "
        "ornate golden railings and large gold Christmas ornaments. Pair burgundy velvet with gold "
        "floral embroidery and ivory shirting, or emerald satin with a dark red sash. Capture joyful, "
        "balanced movement on the steps. Stagger a group naturally with feet supported by visible steps.",
        "Leave a dark architectural opening across the upper center. Keep the gold ornaments and "
        "high-contrast railings outside that clear area.",
    ),
}

IDENTITY_PROMPT = (
    "Use the personal photographs exclusively as identity references. "
    "Use the Christmas reference image exclusively as a reference for composition, clothing, poses, "
    "environment and lighting. Do not copy the faces of the people from the Christmas reference."
)

SHARED_PROMPT = (
    "Preserve each person's facial features, eye and hair color, hairstyle, skin tone and individual "
    "characteristics. Preserve their realistic age, height relationships, anatomy and natural body "
    "proportions. A person's appearance never comes from the style reference. Each distinct person "
    "appears exactly once, even if pictured in multiple inputs. Show clear, recognizable faces and "
    "natural, warm smiles with lively, genuine festive emotions. Use photorealistic, high-resolution "
    "editorial photography, realistic skin texture and detailed fabrics."
)

NEGATIVE_PROMPT = (
    "Avoid replaced, blended or duplicated faces, extra people, mirrored doubles, age changes, oversized heads, "
    "distorted anatomy, extra fingers, crossed or floating limbs, strong retouching, plastic skin, "
    "artificial smiles, cold fashion posing, cartoons, illustration, CGI, blurred faces, cropped feet "
    "in full-body poses, oversaturation, logos, text and watermarks."
)


@dataclass(frozen=True)
class CardGroup:
    people_count: int
    age_group: str

    def __post_init__(self):
        if type(self.people_count) is not int or not 1 <= self.people_count <= MAX_PEOPLE:
            raise ValueError(f"Укажите число участников от 1 до {MAX_PEOPLE}.")
        if self.age_group not in {"children", "teen", "adult_or_mixed"}:
            raise ValueError("Уточните возрастную группу.")

    @property
    def group_type(self):
        return {1: "single", 2: "pair"}.get(self.people_count, "group")

    @property
    def contains_adult(self):
        return self.age_group == "adult_or_mixed"

    @property
    def composition(self):
        if self.people_count == 1:
            return "Compose a solo portrait and adapt the pose to one person. Do not create a companion."
        if self.people_count == 2:
            return "Compose a pair portrait. Use a look or gesture between them if natural for the relationship."
        if self.people_count <= 4:
            return "Build a small-group composition for three or four, with clear faces and separate silhouettes."
        return "Recompose for the larger group with staggered rows and natural perspective. Keep every face clear."

    @property
    def wardrobe(self):
        instructions = {
            "children": "Use festive children's tailoring and dresses with believable, age-appropriate fit and poses.",
            "teen": (
                "Use more mature festive styling suitable for teenagers. Preserve their teenage age and build. "
                "Dress any younger children in age-appropriate festive outfits."
            ),
            "adult_or_mixed": (
                "Use elegant age-appropriate evening wear and poses for adults and more mature styling "
                "for any teenagers. Give any children natural, age-appropriate festive outfits."
            ),
        }
        return instructions[self.age_group] + (
            " Use sartorial cues from each person only where clear. If ambiguous, choose refined, "
            "gender-neutral festive tailoring; never change someone's appearance to fit a costume."
        )


def build_prompt(template: str, group: CardGroup, identity_count: int, *, has_style_reference: bool) -> str:
    if template not in TEMPLATES or not 1 <= identity_count <= MAX_REFERENCES:
        raise ValueError("Неизвестный сюжет или число фотографий.")
    scene = TEMPLATES[template]
    roles = ("Image 1 is the personal photograph." if identity_count == 1
             else f"Images 1 through {identity_count} are the personal photographs.")
    if has_style_reference:
        roles += f" Image {identity_count + 1}, the last image, is the Christmas style reference only."
    else:
        roles += " No separate style image is supplied; follow the written scene and wardrobe directions."
    return "\n\n".join((
        IDENTITY_PROMPT,
        roles,
        SHARED_PROMPT,
        f"Create one cinematic Christmas postcard with exactly {group.people_count} distinct people. {group.composition}",
        scene.scene,
        group.wardrobe,
        (
            "Compose for a vertical 3:4 final crop. Keep heads, faces and feet well inside the center crop. "
            "Reserve a clean, contrast-friendly band in the upper center of the final crop for text "
            "that the customer may add later. Integrate the open area into natural lighting and background. "
            "Leave it free of faces, props and busy decoration. Do not paint a white cloud, panel, banner, "
            "text box or frame. Render no text, even in the reserved area. " + scene.text_zone
        ),
        NEGATIVE_PROMPT,
    ))


def load_style_reference(template: str) -> bytes | None:
    """A trusted operator installs reference files separately from the code."""
    if template not in TEMPLATES:
        raise ValueError("Неизвестный сюжет открытки.")
    configured_directory = os.environ.get("NEWYEAR_CARD_REFERENCES_DIR")
    directory = Path(configured_directory) if configured_directory else REFERENCE_DIRECTORY
    for extension in (".png", ".jpg", ".jpeg", ".webp"):
        path = directory / (template + extension)
        try:
            with path.open("rb") as stream:
                data = stream.read(REFERENCE_LIMIT + 1)
        except FileNotFoundError:
            continue
        if not data or len(data) > REFERENCE_LIMIT:
            raise ValueError("Референс сюжета пуст или больше 12 МБ.")
        return data
    if configured_directory:
        raise FileNotFoundError(f"Не найден референс для шаблона {template}.")
    return None


def event_key(event: str, template: str, group: CardGroup | None = None, *, error: str | None = None) -> str:
    key = f"{event}:{template}"
    if group is not None:
        key += f":{group.people_count}:{group.group_type}:{int(group.contains_adult)}:{group.age_group}"
    if error is not None:
        key += f":{error}"
    return key


def report(counters: dict[str, int]) -> str:
    totals = {}
    prefixes = {CHOOSE_EVENT, START_EVENT, SUCCESS_EVENT, FAILED_EVENT, REGENERATE_EVENT, PURCHASE_EVENT}
    for key, count in counters.items():
        event, _, what = key.partition(":")
        if event in prefixes:
            template = what.partition(":")[0]
            totals[event, template] = totals.get((event, template), 0) + count

    rows = ["🎄 Новогодние открытки", f"Открыли раздел: {counters.get(OPEN_EVENT, 0)}"]
    for template, scene in TEMPLATES.items():
        summary = " · ".join(f"{label} {totals.get((event, template), 0)}" for event, label in (
            (CHOOSE_EVENT, "выбрали"), (START_EVENT, "запустили"), (SUCCESS_EVENT, "готово"),
            (FAILED_EVENT, "ошибок"), (REGENERATE_EVENT, "повторов"), (PURCHASE_EVENT, "покупок пакетов"),
        ))
        rows.append(f"{scene.title}\n{summary}")
    return "\n\n".join(rows)
