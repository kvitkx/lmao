// The settings screen and the parameters of a run. Both are built from the
// registry that GET /api/settings sends, so a new setting needs no UI code.
// The providers are in providers.ts.

import {
    emptyValues,
    launchOnlyIds as launchOnlyOf,
    paramGroups,
    type ParamField,
    type ParamGroup,
    type ParamsResult,
    type ParamValues,
    readParams,
    type RegistryEntry,
} from "../params.ts";
import {
    limitFields,
    type ServerSettings,
    settingsBody,
    type SettingsBody,
    settingsForm as formOf,
    type SettingsForm,
} from "../settings.ts";
import { errorText, slice } from "./shared.ts";

export function settingsSlice() {
    return slice({
        serverSettings: null as ServerSettings | null,
        settingsLoaded: false,
        settingsForm: formOf(null) as SettingsForm,
        settingsError: "",
        settingsBusy: false,
        settingsFrom: "idle", // the screen the settings were opened from

        paramGroups: [] as ParamGroup[],
        paramValues: {} as ParamValues,
        paramGroupOpen: {} as Record<string, boolean>,

        get limits(): RegistryEntry[] {
            return limitFields(this.serverSettings?.registry ?? []);
        },

        get limitsHint(): string {
            return this.limits.map((field) => field.description).join(" · ");
        },

        // The parameters that the server of the chosen provider takes only at its start.
        get launchOnlyIds(): Set<string> {
            return launchOnlyOf(this.paramGroups, {
                candidate: this.candidateHost?.kind ?? null,
                judge: this.judgeHost?.kind ?? null,
            });
        },

        isLaunchOnly(field: ParamField): boolean {
            return this.launchOnlyIds.has(field.id);
        },

        // The parameters the form changed, ready for the payload.
        get paramsResult(): ParamsResult {
            return readParams(this.paramGroups, this.paramValues, this.launchOnlyIds);
        },

        paramGroupChanged(group: ParamGroup): number {
            return readParams([group], this.paramValues, this.launchOnlyIds).changed;
        },

        paramGroupMeta(group: ParamGroup): string {
            const changed = this.paramGroupChanged(group);
            return changed ? `${changed} changed` : "defaults";
        },

        resetParamGroup(group: ParamGroup): void {
            this.paramValues = { ...this.paramValues, ...emptyValues([group]) };
        },

        async loadSettings(): Promise<void> {
            try {
                const response = await fetch("/api/settings");
                if (!response.ok) throw new Error(`request failed (${response.status})`);
                this.applySettings((await response.json()) as ServerSettings);
            } catch (e) {
                console.error("Failed to load the settings:", e);
                this.settingsError = "failed to load the settings.";
            }
            this.settingsLoaded = true;
        },

        applySettings(data: ServerSettings): void {
            this.serverSettings = data;
            this.settingsForm = formOf(data);
            this.paramGroups = paramGroups(data.registry);
            // What was typed in the parameters stays; a new field starts blank.
            this.paramValues = { ...emptyValues(this.paramGroups), ...this.paramValues };
        },

        // True when the values are saved. An empty field clears its value.
        async saveSettings(): Promise<boolean> {
            this.settingsError = "";
            let body: SettingsBody;
            try {
                body = settingsBody(this.settingsForm, this.serverSettings?.registry ?? []);
            } catch (e) {
                this.settingsError = errorText(e);
                return false;
            }
            return this.sendSettings("PUT", body);
        },

        async resetSettings(): Promise<void> {
            this.settingsError = "";
            await this.sendSettings("DELETE");
        },

        async sendSettings(method: "PUT" | "DELETE", body?: SettingsBody): Promise<boolean> {
            this.settingsBusy = true;
            try {
                const response = await fetch("/api/settings", {
                    method,
                    headers: { "Content-Type": "application/json" },
                    body: body ? JSON.stringify(body) : undefined,
                });
                const data = await response.json().catch(() => ({}));
                if (!response.ok) {
                    throw new Error(data.error || `request failed (${response.status})`);
                }
                this.applySettings(data as ServerSettings);
                this.announce("settings saved.");
                return true;
            } catch (e) {
                this.settingsError = errorText(e);
                return false;
            } finally {
                this.settingsBusy = false;
            }
        },

        openSettings(): void {
            if (this.view === "settings") return;
            this.settingsFrom = this.view;
            this.settingsError = "";
            this.view = "settings";
            void this.loadProviders();
        },

        closeSettings(): void {
            if (this.view !== "settings") return;
            this.view = this.settingsFrom === "settings" ? "idle" : this.settingsFrom;
        },

        toggleSettings(): void {
            if (this.view === "settings") this.closeSettings();
            else this.openSettings();
        },

        resetParams(): void {
            this.paramValues = emptyValues(this.paramGroups);
        },
    });
}

export type SettingsSlice = ReturnType<typeof settingsSlice>;
