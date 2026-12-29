// The width of the setup panel, dragged at its right edge.

const KEY = "lmao-sidebar";

export const clampWidth = (value: number): number =>
    Number.isFinite(value) && value > 0 ? Math.round(Math.min(560, Math.max(280, value))) : 320;

export function sidebar() {
    return {
        width: 320,
        init(): void {
            try {
                this.width = clampWidth(Number(localStorage.getItem(KEY)));
            } catch {
                // Storage is blocked: the default width.
            }
        },
        start(event: PointerEvent): void {
            (event.target as HTMLElement).setPointerCapture(event.pointerId);
        },
        drag(event: PointerEvent): void {
            // The panel starts at the left edge of the window.
            if ((event.target as HTMLElement).hasPointerCapture(event.pointerId)) {
                this.width = clampWidth(event.clientX);
            }
        },
        resize(width: number): void {
            this.width = clampWidth(width);
            this.save();
        },
        save(): void {
            try {
                localStorage.setItem(KEY, String(this.width));
            } catch {
                // Nothing to do: the width lasts until reload.
            }
        },
    };
}
