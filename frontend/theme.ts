// The UI theme. templates/_theme.html reads the same key before the first paint.

export const THEMES = ["auto", "light", "dark"] as const;
export type Theme = (typeof THEMES)[number];
export const THEME_KEY = "lmao-theme";

export const parseTheme = (value: unknown): Theme =>
    THEMES.find((theme) => theme === value) ?? "auto";

export const nextTheme = (theme: Theme): Theme =>
    THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length] ?? "auto";

export function themeToggle() {
    return {
        theme: "auto" as Theme,
        // The head script already applied it: only read it back.
        init(): void {
            this.theme = parseTheme(document.documentElement.dataset["theme"]);
        },
        cycle(): void {
            this.theme = nextTheme(this.theme);
            const root = document.documentElement;
            if (this.theme === "auto") delete root.dataset["theme"];
            else root.dataset["theme"] = this.theme;
            try {
                localStorage.setItem(THEME_KEY, this.theme);
            } catch {
                // Storage is blocked: the choice lasts until reload.
            }
        },
    };
}
