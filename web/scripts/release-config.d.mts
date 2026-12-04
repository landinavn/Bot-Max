import type { ReleaseSettings } from "../src/release.ts";
export function readReleaseConfig(file: string | undefined, mode: string, enableAnalytics?: boolean): ReleaseSettings;
export function storefrontRelease(mode?: string): ReleaseSettings;
