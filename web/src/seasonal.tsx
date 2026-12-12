declare const __WISH_SEASON_THEME__: string;

const themes = {
  "new-year": {
    heroWork: "family-3",
    cabinetHeading: "Зимние чудеса с вашей историей",
    cabinetDescription: "Создайте открытку, в которой близкие узнают себя.",
  },
} as const;

const selected = typeof __WISH_SEASON_THEME__ === "undefined" ? "none" : __WISH_SEASON_THEME__;
export const seasonalTheme = Object.hasOwn(themes, selected) ? themes[selected as keyof typeof themes] : undefined;
export const seasonId = seasonalTheme ? selected : undefined;

export function SeasonalDecoration() {
  if (!seasonalTheme) return null;
  return <div className="season-decoration" aria-hidden="true">
    <i className="season-branch season-branch--left" />
    <i className="season-branch season-branch--right" />
    <i className="season-ornament" /><i className="season-ornament season-ornament--small" />
    <span>✦</span><span>✧</span><span>✦</span><span>✧</span>
  </div>;
}
