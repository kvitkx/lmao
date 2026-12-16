// Editing a saved run from the results: another judge, more or fewer candidates,
// steps to do again. The API is mocked; the edits themselves are tested in
// tests/test_run_edits.py.

import type { Page } from "@playwright/test";

import type { ApiResults } from "../../types/results.js";
import {
    type Handler,
    JUDGE,
    KINDS,
    RUN_ID,
    expect,
    historyEntry,
    json,
    mockApi,
    providerOf,
    runResults,
    test,
} from "./helpers";

const stopped = (data: ApiResults): ApiResults => ({ ...data, status: "stopped", finished_at: null });

// Opens the saved run. After the first edit (any request that is not a GET) the
// run is served as `after` makes it.
async function openSaved(
    page: Page,
    candidates: string[],
    after: (base: ApiResults) => ApiResults,
    routes: Record<string, Handler> = {},
): Promise<void> {
    const base = runResults(RUN_ID, candidates);
    let edited = false;
    const wrapped: Record<string, Handler> = {};
    for (const [key, handler] of Object.entries(routes)) {
        wrapped[key] = key.startsWith("GET ")
            ? handler
            : (route, url) => {
                  edited = true;
                  return handler(route, url);
              };
    }
    await mockApi(page, {
        history: [historyEntry(RUN_ID, candidates.length)],
        routes: {
            [`GET /api/results/${RUN_ID}`]: (route) => json(route, edited ? after(base) : base),
            ...wrapped,
        },
    });
    await page.goto("/");
    await page.locator("#archive").getByRole("button", { name: /Smoke run/ }).click();
    await expect(page.getByRole("tab", { name: "overview" })).toBeVisible();
}

const editTab = (page: Page) => page.getByRole("tab", { name: "edit", exact: true });
const resume = (page: Page) => page.getByRole("button", { name: "resume", exact: true });

test("the judge of a saved run is changed and the run can be resumed", async ({ page }) => {
    let sent: unknown;
    await openSaved(
        page,
        ["cand-a:1b", "cand-b:1b"],
        (base) => ({ ...stopped(base), judge_model: "j2", mixed_judges: true }),
        {
            [`POST /api/results/${RUN_ID}/judge`]: (route) => {
                sent = route.request().postDataJSON();
                return json(route, { task_id: RUN_ID, status: "stopped", grade_mode: "grade_remaining" });
            },
        },
    );
    await expect(resume(page)).toBeHidden();

    await editTab(page).click();
    await page.getByLabel("new judge model").fill("j2");
    await page.getByRole("radio", { name: "grade remaining" }).click();
    await page.getByRole("button", { name: "change judge" }).click();

    await expect
        .poll(() => sent)
        .toEqual({ judge_provider: "local", judge: "j2", mode: "grade_remaining" });
    await expect(page.locator("main").getByText("judge changed to j2")).toBeVisible();
    await expect(resume(page)).toBeVisible();
    await expect(page.locator("#sec-judge")).toContainText("j2 · local");
    await expect(page.locator("#sec-judge").getByText("graded by more than one judge")).toBeVisible();

    await page.getByRole("tab", { name: "overview" }).click();
    await expect(page.getByText("scores of different judges are mixed")).toBeVisible();
});

test("an unconfirmed destination is confirmed before the judge is changed", async ({ page }) => {
    const openai = providerOf({
        id: "openai",
        label: "openai",
        base_url: "https://api.openai.com/v1",
        exposure: "network",
        private: false,
        lane: "parallel",
    });
    const local = providerOf({
        id: "local",
        kind: "ollama",
        label: "local",
        base_url: "http://ollama:11434",
        source: "env",
        locked: true,
        exposure: "host",
        cloud_confirmed: true,
    });
    let confirmed = false;
    await openSaved(page, ["cand-a:1b"], stopped, {
        "GET /api/providers": (route) =>
            json(route, {
                providers: [local, { ...openai, confirmed }],
                kinds: KINDS,
                problems: {},
            }),
        "POST /api/providers/openai/confirm": (route) => {
            confirmed = true;
            return json(route, { provider: { ...openai, confirmed } });
        },
    });
    await editTab(page).click();
    const section = page.locator("#sec-judge");

    await section.locator("select").selectOption("openai");
    await expect(section.getByText("confirm where openai sends its calls")).toBeVisible();
    await section.getByRole("button", { name: "confirm destination" }).click();

    await expect.poll(() => confirmed).toBe(true);
    await expect(section.getByText("confirm where openai sends its calls")).toBeHidden();
});

test("candidates are added and removed on a saved run", async ({ page }) => {
    let added: unknown;
    let removed = false;
    await openSaved(page, ["cand-a:1b", "cand-b:1b"], stopped, {
        [`POST /api/results/${RUN_ID}/candidates`]: (route) => {
            added = route.request().postDataJSON();
            return json(route, { task_id: RUN_ID, status: "stopped" });
        },
        [`DELETE /api/results/${RUN_ID}/candidates/c2`]: (route) => {
            removed = true;
            return json(route, { task_id: RUN_ID, status: "stopped" });
        },
    });
    await editTab(page).click();
    const section = page.locator("#sec-candidates");

    // only the models that are not candidates yet are offered
    await expect(section.getByRole("checkbox")).toHaveCount(1);
    await section
        .getByRole("checkbox", { name: JUDGE })
        .evaluate((input) => (input as HTMLInputElement).click());
    await section.getByRole("button", { name: "add selected" }).click();
    await expect.poll(() => added).toEqual({ candidates: [JUDGE] });
    await expect(resume(page)).toBeVisible();

    await section.getByRole("button", { name: "remove cand-b:1b" }).click();
    await expect(section.getByText("remove this candidate?").nth(1)).toBeVisible();
    await section.getByRole("button", { name: "confirm remove cand-b:1b" }).click();
    await expect.poll(() => removed).toBe(true);
});

test("the last candidate cannot be removed", async ({ page }) => {
    await openSaved(page, ["cand-a:1b"], stopped);
    await editTab(page).click();

    await expect(
        page.locator("#sec-candidates").getByRole("button", { name: "remove cand-a:1b" }),
    ).toBeDisabled();
});

test("an answer, a grade and a reference are redone from the results", async ({ page }) => {
    const sent: unknown[] = [];
    await openSaved(page, ["cand-a:1b", "cand-b:1b"], stopped, {
        [`POST /api/results/${RUN_ID}/resets`]: (route) => {
            sent.push(route.request().postDataJSON());
            return json(route, { task_id: RUN_ID, status: "stopped" });
        },
    });
    await page.getByRole("tab", { name: "answers", exact: true }).click();

    await page.getByRole("button", { name: "redo answer" }).first().click();
    await expect.poll(() => sent.length).toBe(1);
    await expect(resume(page)).toBeVisible();

    await page.getByRole("button", { name: "redo grade" }).first().click();
    await expect.poll(() => sent.length).toBe(2);

    await page.getByText("q1 · smoke · generated").click();
    await page.getByRole("button", { name: "redo reference" }).click();
    await expect.poll(() => sent.length).toBe(3);

    expect(sent).toEqual([
        { kind: "answer", question_id: "q1", candidate_id: "c1" },
        { kind: "grade", question_id: "q1", candidate_id: "c1" },
        { kind: "reference", question_id: "q1" },
    ]);
});
