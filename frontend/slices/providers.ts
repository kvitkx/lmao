// The providers: the list of the settings screen, the form that connects or
// edits one, its test and the confirmations of a destination or a cloud route.

import type { ProviderKind } from "../../types/results.js";
import {
    addableKinds,
    type Badge,
    BASE_URL_EXAMPLES,
    canReset,
    createBody,
    editBody,
    type KindInfo,
    KIND_LABELS,
    LANE_HINT,
    LANE_OPTIONS,
    newForm,
    parseConfirmation,
    problemLines,
    type Provider,
    providerActions,
    providerBadges,
    type ProviderBody,
    type ProviderForm,
    providerFormOf,
    providerMeta,
    type ProviderStatus,
    providerStatus as statusOf,
    type ProviderTest,
    type ProvidersReply,
    type Tone,
    type ConfirmWhat,
} from "../providers.ts";
import { errorText, slice } from "./shared.ts";

interface Reply {
    ok: boolean;
    status: number;
    data: Record<string, unknown>;
}

async function send(method: string, url: string, body?: unknown): Promise<Reply> {
    const response = await fetch(url, {
        method,
        headers: { "Content-Type": "application/json" },
        body: body === undefined ? undefined : JSON.stringify(body),
    });
    const data = (await response.json().catch(() => ({}))) as Record<string, unknown>;
    return { ok: response.ok, status: response.status, data };
}

const failure = (reply: Reply): Error =>
    new Error(typeof reply.data.error === "string" ? reply.data.error : `request failed (${reply.status})`);

const path = (id: string) => `/api/providers/${encodeURIComponent(id)}`;

export function providersSlice() {
    return slice({
        providers: [] as Provider[],
        providerKinds: [] as KindInfo[],
        providerProblems: {} as Record<string, string>,
        providersLoaded: false,
        providersError: "",

        providerMode: "" as "" | "add" | "edit",
        providerFormId: "", // the provider being edited
        providerForm: newForm("openai_compat", []) as ProviderForm,
        providerError: "",
        providerBusy: false,
        pickingKind: false,

        providerTests: {} as Record<string, ProviderTest>,
        providerTesting: {} as Record<string, boolean>,

        laneOptions: LANE_OPTIONS,
        laneHint: LANE_HINT,

        // Only the kinds that can still be connected are offered.
        get addKinds(): ProviderKind[] {
            return addableKinds(this.providerKinds);
        },

        get problemList(): string[] {
            return problemLines(this.providerProblems);
        },

        get editedProvider(): Provider | null {
            if (this.providerMode !== "edit") return null;
            return this.providers.find((p) => p.id === this.providerFormId) ?? null;
        },

        get providerLocked(): boolean {
            return this.editedProvider?.locked ?? false;
        },

        get providerCanReset(): boolean {
            const provider = this.editedProvider;
            return provider !== null && canReset(provider);
        },

        get keyEnvNote(): string {
            const key = this.editedProvider?.key;
            if (!key) return "";
            if (key.secret_error) return `key error: ${key.secret_error}`;
            if (key.source === "env") return `the key comes from ${key.env}: it cannot be set here.`;
            if (key.source === "secrets_dir") {
                return "the key comes from LMAO_SECRETS_DIR: it cannot be set here.";
            }
            return "";
        },

        get keyPlaceholder(): string {
            const key = this.editedProvider?.key;
            return key?.source === "file" ? `••••${key.last4} · empty keeps it` : "optional";
        },

        get baseUrlPlaceholder(): string {
            if (this.providerLocked) return "empty returns to the environment's url";
            return BASE_URL_EXAMPLES[this.providerForm.kind];
        },

        kindLabel(kind: ProviderKind): string {
            return KIND_LABELS[kind];
        },

        badgesOf(provider: Provider): Badge[] {
            return providerBadges(provider);
        },

        metaOf(provider: Provider): string {
            return providerMeta(provider);
        },

        actionsOf(provider: Provider): string[] {
            return providerActions(provider);
        },

        providerStatus(provider: Provider): ProviderStatus {
            return statusOf(
                provider,
                this.providerTests[provider.id] ?? null,
                Boolean(this.providerTesting[provider.id]),
            );
        },

        badgeClass(tone: Tone): string {
            if (tone === "warn") return "border-warn text-warn";
            return tone === "fg" ? "border-fg-muted text-fg" : "border-line text-fg-muted";
        },

        async loadProviders(): Promise<void> {
            try {
                const response = await fetch("/api/providers");
                if (!response.ok) throw new Error(`request failed (${response.status})`);
                const data = (await response.json()) as ProvidersReply;
                this.providers = data.providers;
                this.providerKinds = data.kinds;
                this.providerProblems = data.problems ?? {};
                this.providersError = "";
            } catch (e) {
                console.error("Failed to load the providers:", e);
                this.providersError = "failed to load the providers.";
            }
            this.providersLoaded = true;
        },

        // --- the form ---------------------------------------------------------

        startAdd(): void {
            this.providerError = "";
            const kinds = this.addKinds;
            if (kinds.length === 1) this.openAdd(kinds[0]);
            else if (kinds.length > 1) this.pickingKind = true;
        },

        openAdd(kind: ProviderKind): void {
            this.providerForm = newForm(
                kind,
                this.providers.map((p) => p.id),
            );
            this.providerMode = "add";
            this.providerFormId = "";
            this.pickingKind = false;
            this.providerError = "";
        },

        startEdit(provider: Provider): void {
            this.providerForm = providerFormOf(provider);
            this.providerMode = "edit";
            this.providerFormId = provider.id;
            this.pickingKind = false;
            this.providerError = "";
        },

        cancelProviderForm(): void {
            this.providerMode = "";
            this.providerFormId = "";
            this.pickingKind = false;
            this.providerError = "";
        },

        providerAction(action: string, provider: Provider): void {
            if (action === "test") void this.testProvider(provider.id);
            else if (action === "edit") this.startEdit(provider);
        },

        // True when the provider is saved. An edit that changed nothing sends nothing.
        async saveProvider(): Promise<boolean> {
            this.providerError = "";
            const editing = this.providerMode === "edit";
            const edited = this.editedProvider;
            if (editing && !edited) {
                this.cancelProviderForm();
                return false;
            }
            let body: ProviderBody;
            try {
                body = edited ? editBody(this.providerForm, edited) : createBody(this.providerForm);
            } catch (e) {
                this.providerError = errorText(e);
                return false;
            }
            if (editing && Object.keys(body).length === 0) {
                this.cancelProviderForm();
                return true;
            }
            this.providerBusy = true;
            try {
                const reply = editing
                    ? await send("PATCH", path(this.providerFormId), body)
                    : await send("POST", "/api/providers", body);
                if (!reply.ok) throw failure(reply);
                const id = editing ? this.providerFormId : "";
                // A new address or key makes an earlier test say nothing.
                this.providerTests = Object.fromEntries(
                    Object.entries(this.providerTests).filter(([key]) => key !== id),
                );
                if (id) this.forgetModels(id);
                await this.loadProviders();
                this.cancelProviderForm();
                this.announce(editing ? "provider saved." : "provider connected.");
                return true;
            } catch (e) {
                this.providerError = errorText(e);
                return false;
            } finally {
                this.providerBusy = false;
            }
        },

        // Drops what a provider of the environment keeps apart from it.
        async resetProvider(): Promise<void> {
            if (this.providerMode !== "edit") return;
            this.providerError = "";
            this.providerBusy = true;
            try {
                const reply = await send("PATCH", path(this.providerFormId), {
                    base_url: null,
                    label: null,
                    lane: null,
                });
                if (!reply.ok) throw failure(reply);
                this.forgetModels(this.providerFormId);
                await this.loadProviders();
                this.cancelProviderForm();
            } catch (e) {
                this.providerError = errorText(e);
            } finally {
                this.providerBusy = false;
            }
        },

        async removeProvider(id: string): Promise<boolean> {
            this.providersError = "";
            try {
                const reply = await send("DELETE", path(id));
                if (!reply.ok) throw failure(reply);
                this.forgetModels(id);
                await this.loadProviders();
                return true;
            } catch (e) {
                this.providersError = errorText(e);
                return false;
            }
        },

        async testProvider(id: string): Promise<void> {
            this.providersError = "";
            this.providerTesting = { ...this.providerTesting, [id]: true };
            try {
                const reply = await send("POST", `${path(id)}/test`, {});
                if (!reply.ok) {
                    const confirmation = parseConfirmation(reply.status, reply.data);
                    if (confirmation) {
                        this.providersError =
                            confirmation.what === "cloud"
                                ? "confirm the cloud route first."
                                : "confirm the destination first.";
                        return;
                    }
                    throw failure(reply);
                }
                this.providerTests = {
                    ...this.providerTests,
                    [id]: reply.data as unknown as ProviderTest,
                };
            } catch (e) {
                this.providersError = errorText(e);
            } finally {
                this.providerTesting = { ...this.providerTesting, [id]: false };
            }
        },

        // The user agrees that the calls of a provider (or the cloud models of
        // an ollama) go where they say.
        async confirmProvider(id: string, what: ConfirmWhat = "url"): Promise<boolean> {
            this.providersError = "";
            try {
                const reply = await send("POST", `${path(id)}/confirm`, { what });
                if (!reply.ok) throw failure(reply);
                await this.loadProviders();
                return true;
            } catch (e) {
                this.providersError = errorText(e);
                return false;
            }
        },
    });
}

export type ProvidersSlice = ReturnType<typeof providersSlice>;
