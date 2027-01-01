// A minimal browser smoke test of the page: Alpine starts, a fold opens, a run
// can be stopped and resumed, the estimate of a remote judge shows. The API is
// mocked (helpers.ts); the logic itself is tested in tests/js and tests/*.py.

import type { Budget, Preview } from "../../frontend/remote.ts";
import {
    JUDGE,
    RUN_ID,
    completedStream,
    expect,
    fillForm,
    historyEntry,
    json,
    KINDS,
    LOCAL_PROVIDER,
    mockApi,
    providerOf,
    runResults,
    sse,
    stoppedStream,
    test,
} from "./helpers";

test("the page boots: Alpine starts and the models are listed", async ({ page }) => {
    await mockApi(page);

    await page.goto("/");

    await expect(page).toHaveTitle("lmao");
    // x-cloak hides the first screen until Alpine has started
    await expect(page.getByText("new evaluation")).toBeVisible();
    await expect(page.getByText("local · 3 models")).toBeVisible();
});

test("a model row of the answers tab folds and opens", async ({ page }) => {
    const candidates = ["cand-a:1b", "cand-b:1b"];
    await mockApi(page, {
        history: [historyEntry(RUN_ID, 2)],
        results: { [RUN_ID]: runResults(RUN_ID, candidates) },
    });
    await page.goto("/");

    await page.locator("#archive").getByRole("button", { name: /Smoke run/ }).click();
    await expect(page.getByRole("tab", { name: "overview" })).toBeVisible();
    await page.getByRole("tab", { name: "answers", exact: true }).click();

    const models = page.locator("#sec-answers article");
    const head = (index: number) => models.nth(index).locator("button[aria-expanded]").first();
    const showAnswer = (index: number) =>
        models.nth(index).getByRole("button", { name: "show answer" });

    // the best model starts open, the other one folded
    await expect(head(0)).toHaveAttribute("aria-expanded", "true");
    await expect(head(1)).toHaveAttribute("aria-expanded", "false");
    await expect(showAnswer(1)).toHaveCount(0);

    await head(1).click();
    await expect(head(1)).toHaveAttribute("aria-expanded", "true");
    await showAnswer(1).click();
    await expect(models.nth(1).getByRole("button", { name: "raw", exact: true })).toBeVisible();

    await head(0).click();
    await expect(head(0)).toHaveAttribute("aria-expanded", "false");
    await expect(showAnswer(0)).toHaveCount(0);
});

test("a run is stopped, then resumed to its results", async ({ page }) => {
    const candidate = "cand-a:1b";
    let streams = 0;
    let release!: () => void;
    const cancelled = new Promise<void>((resolve) => (release = resolve));
    let started: unknown;

    const calls = await mockApi(page, {
        history: [historyEntry(RUN_ID, 1)],
        results: { [RUN_ID]: runResults(RUN_ID, [candidate]) },
        routes: {
            "POST /api/evaluate": (route) => {
                started = route.request().postDataJSON();
                return json(route, { task_id: RUN_ID, status: "started" }, 202);
            },
            // The first stream stays open until the server is asked to stop.
            [`GET /api/stream/${RUN_ID}`]: async (route) => {
                streams += 1;
                if (streams === 1) {
                    await cancelled;
                    return sse(route, stoppedStream());
                }
                return sse(route, completedStream(candidate));
            },
            [`POST /api/evaluate/${RUN_ID}/cancel`]: (route) => {
                release();
                return json(route, { task_id: RUN_ID, status: "stopping" }, 202);
            },
            [`POST /api/evaluate/${RUN_ID}/resume`]: (route) =>
                json(route, { task_id: RUN_ID, status: "started" }, 202),
        },
    });
    await page.goto("/");

    await expect(page.getByText("local · 3 models")).toBeVisible();
    await fillForm(page, candidate);
    await page.getByRole("button", { name: "run evaluation" }).click();
    expect(started).toEqual({
        judges: [{ id: "judge", provider: "local", model: JUDGE }],
        reference_judge: "judge",
        summary_judge: "judge",
        candidate_provider: "local",
        candidates: [candidate],
        base_rationale: "",
        test_cases: [{ question: "What is 2+2?" }],
    });

    // stop asks first
    await page.getByRole("button", { name: "stop", exact: true }).click();
    await expect(page.getByText("stop run?")).toBeVisible();
    await page.getByRole("button", { name: "stop", exact: true }).click();
    await expect(page.getByText("run stopped · 1 of 4 steps done")).toBeVisible();

    await page.getByRole("button", { name: "resume", exact: true }).click();
    await expect(page.getByRole("tab", { name: "overview" })).toBeVisible();
    expect(streams).toBe(2);
    expect(calls).toContain(`POST /api/evaluate/${RUN_ID}/resume`);
});

test("a remote judge shows the budget and the request preview", async ({ page }) => {
    const candidate = "cand-a:1b";
    const api = providerOf({
        id: "openai",
        label: "openai",
        base_url: "https://api.openai.com/v1",
        exposure: "network",
        private: false,
        lane: "parallel",
        price_in: 0.4,
        price_out: 1.6,
        key: { source: "file", last4: "1234", env: "LMAO_SECRET_OPENAI" },
    });
    const budget: Budget = {
        judge_calls: { references: 1, grades: 1, summary: 1, total: 3 },
        tokens: {
            input: { low: 1000, high: 1400 },
            output: { low: 300, high: 900 },
            total: { low: 1300, high: 2300 },
        },
        sent_chars: { low: 4000, high: 5600 },
        leaves_machine: true,
        cost: { low: 0.001, high: 0.003 },
    };
    const preview: Preview = {
        method: "POST",
        url: "https://api.openai.com/v1/chat/completions",
        headers: { "Content-Type": "application/json", Authorization: "Bearer ***" },
        body: { model: "gpt-4.1-mini", seed: 42 },
        curl: "curl -X POST https://api.openai.com/v1/chat/completions",
        leaves_machine: true,
    };
    let sent: unknown;

    await mockApi(page, {
        providers: [LOCAL_PROVIDER, api],
        routes: {
            "POST /api/budget": (route) => {
                sent = route.request().postDataJSON();
                return json(route, budget);
            },
            "POST /api/preview": (route) => json(route, preview),
        },
    });
    await page.goto("/");
    await expect(page.getByText("local · 3 models")).toBeVisible();

    // the first picker is the judge's: an api judge is named by hand
    await page.locator("#setup-judge select").first().selectOption("openai");
    await page.getByLabel("model", { exact: true }).fill("gpt-4.1-mini");
    await fillForm(page, candidate);

    await expect(page.getByText("1 refs · 1 grades · 1 summary")).toBeVisible();
    await expect(page.getByText("gpt-4.1-mini list price")).toBeVisible();
    await expect(
        page.locator("pre").filter({ hasText: "Authorization: Bearer ***" }),
    ).toBeVisible();
    expect(sent).toEqual({
        judges: [{ id: "judge", provider: "openai", model: "gpt-4.1-mini" }],
        reference_judge: "judge",
        summary_judge: "judge",
        candidate_provider: "local",
        candidates: [candidate],
        base_rationale: "",
        test_cases: [{ question: "What is 2+2?" }],
    });
});

test("without a provider the setup says so and leads to the settings", async ({ page }) => {
    await mockApi(page, { providers: [] });
    await page.goto("/");

    await expect(page.getByText("no provider connected").first()).toBeVisible();
    await page.getByRole("button", { name: "+ connect a provider" }).click();

    await expect(page.getByText("02 providers")).toBeVisible();
});

test("an unconfirmed destination is confirmed before its models are asked for", async ({ page }) => {
    const openai = providerOf({
        id: "openai",
        label: "openai",
        base_url: "https://api.openai.com/v1",
        exposure: "network",
        private: false,
        lane: "parallel",
    });
    let confirmed = false;
    const calls = await mockApi(page, {
        routes: {
            "GET /api/providers": (route) =>
                json(route, { providers: [{ ...openai, confirmed }], kinds: KINDS, problems: {} }),
            "POST /api/providers/openai/confirm": (route) => {
                confirmed = true;
                return json(route, { provider: { ...openai, confirmed } });
            },
        },
    });
    await page.goto("/");

    await expect(page.getByText("confirm where openai sends its calls").first()).toBeVisible();
    expect(calls).not.toContain("GET /api/providers/openai/models");

    await page.getByRole("button", { name: "confirm destination" }).first().click();

    await expect.poll(() => calls.includes("GET /api/providers/openai/models")).toBe(true);
});

test("the wordmark shows the letters on hover and still goes home", async ({ page }) => {
    await mockApi(page, {
        history: [historyEntry(RUN_ID, 1)],
        results: { [RUN_ID]: runResults(RUN_ID, ["cand-a:1b"]) },
    });
    await page.goto("/");

    // from a results view the wordmark leads back to the first screen
    await page.locator("#archive").getByRole("button", { name: /Smoke run/ }).click();
    await expect(page.getByRole("tab", { name: "overview" })).toBeVisible();

    const wordmark = page.getByRole("button", { name: "lmao" });
    const groups = wordmark.locator("svg g");

    // blocks by default, the letters on hover (and the blocks away)
    await expect(groups.nth(1)).toHaveCSS("opacity", "0");
    await wordmark.hover();
    await expect(groups.nth(1)).toHaveCSS("opacity", "1");
    await expect(groups.nth(0)).toHaveCSS("opacity", "0");

    await wordmark.click();
    await expect(page.getByText("new evaluation")).toBeVisible();
});

test("a setup section folds by its button and keeps what was typed", async ({ page }) => {
    await mockApi(page);
    await page.goto("/");
    await expect(page.getByText("local · 3 models")).toBeVisible();
    await fillForm(page, "cand-a:1b", "Keep me");

    await page.getByRole("button", { name: "hide 03 test cases" }).click();
    await expect(page.getByLabel("question", { exact: true })).toBeHidden();

    await page.getByRole("button", { name: "show 03 test cases" }).click();
    await expect(page.getByLabel("question", { exact: true })).toHaveValue("Keep me");
});

test("the settings screen opens from the top bar and leads back", async ({ page }) => {
    await mockApi(page);
    await page.goto("/");
    await expect(page.getByText("local · 3 models")).toBeVisible();

    await page.getByRole("button", { name: "settings", exact: true }).click();
    await expect(page.getByText("03 limits")).toBeVisible();
    await expect(page.getByText("cloud workers", { exact: true })).toBeVisible();

    await page.getByRole("button", { name: "settings", exact: true }).click();
    await expect(page.getByText("new evaluation")).toBeVisible();
});

test("the parameters of a run open from the setup panel", async ({ page }) => {
    await mockApi(page);
    await page.goto("/");

    const candidates = page.locator('#setup-params [data-param-scope="candidate"]');
    await expect(candidates.getByText("defaults", { exact: true })).toBeVisible();
    await candidates.getByRole("button", { name: "edit", exact: true }).click();
    await expect(page.locator('[data-param-scope="candidate"]').getByLabel("max output tokens")).toBeVisible();
});

test("the provider manager lists what is connected and saves an edit", async ({ page }) => {
    let patched: unknown;
    const api = providerOf({
        id: "openai",
        label: "openai",
        base_url: "https://api.openai.com/v1",
        exposure: "network",
        private: false,
        lane: "parallel",
        confirmed: false,
    });
    await mockApi(page, {
        providers: [LOCAL_PROVIDER, api],
        kinds: [
            { name: "ollama", single: true, connected: true, addable: false },
            { name: "llama_cpp", single: true, connected: false, addable: true },
            { name: "openai_compat", single: false, connected: true, addable: true },
        ],
        routes: {
            "PATCH /api/providers/local": (route) => {
                patched = route.request().postDataJSON();
                return json(route, { provider: LOCAL_PROVIDER });
            },
        },
    });
    await page.goto("/");

    await page.getByRole("button", { name: "settings", exact: true }).click();
    await expect(page.getByText("02 providers")).toBeVisible();
    await expect(page.getByText("http://ollama:11434 · from the environment")).toBeVisible();
    await expect(page.getByText("destination not confirmed", { exact: false })).toBeVisible();
    const providers = page.locator("section", { hasText: "02 providers" });
    // llama.cpp is not connected: it is offered, not listed
    await expect(providers.getByText("llama.cpp", { exact: true })).toBeHidden();

    await providers.getByRole("button", { name: "edit", exact: true }).first().click();
    await page.getByLabel("name (optional)").fill("My Ollama");
    await page.getByRole("button", { name: "save provider" }).click();

    await expect.poll(() => patched).toEqual({ label: "My Ollama" });
});

test("llama.cpp takes its context window from the server, so its field is disabled", async ({ page }) => {
    const llamacpp = providerOf({
        id: "llamacpp",
        kind: "llama_cpp",
        label: "llamacpp",
        base_url: "http://llamacpp:8080",
        source: "env",
        locked: true,
        exposure: "host",
    });
    await mockApi(page, { providers: [llamacpp] });
    await page.goto("/");

    for (const scope of ["candidate", "judge"]) {
        await page
            .locator(`[data-param-scope="${scope}"]`)
            .getByRole("button", { name: "edit", exact: true })
            .click();
    }

    await expect(page.locator('[data-param-scope="candidate"]').getByLabel("context length")).toBeDisabled();
    await expect(page.locator('[data-param-scope="judge"]').getByLabel("context length")).toBeDisabled();
    await expect(page.locator('[data-param-scope="candidate"]').getByLabel("max output tokens")).toBeEnabled();
});

test("the results show what the servers said about the run", async ({ page }) => {
    const results = runResults(RUN_ID, ["cand-a:1b"]);
    results.run.warnings = [
        "llamacpp: the server loads models by itself: start it with --no-models-autoload",
    ];
    results.run.models = [
        {
            provider: "llamacpp",
            model: "cand-a:1b",
            digest: null,
            quantization: "Q4_K - Medium",
            size_bytes: 485452288,
            memory_bytes: null,
            vram_bytes: null,
            n_ctx: 2048,
        },
    ];
    await mockApi(page, {
        history: [historyEntry(RUN_ID, 1)],
        results: { [RUN_ID]: results },
    });
    await page.goto("/");

    await page.locator("#archive").getByRole("button", { name: /Smoke run/ }).click();

    await expect(page.getByText("warning · llamacpp: the server loads models by itself")).toBeVisible();
    await expect(page.getByText("Q4_K - Medium")).toBeVisible();
});
