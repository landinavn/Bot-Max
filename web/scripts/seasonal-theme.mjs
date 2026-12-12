export function themeFor(value = "new-year") {
  if (!["none", "new-year"].includes(value)) throw new Error("Invalid WISH_SEASON_THEME");
  return value;
}
