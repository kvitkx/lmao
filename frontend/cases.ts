// The test cases of the setup form. Pure; tested in tests/js/cases.test.ts.

// A case of the setup form. `id` is the key of the form row; `qid` is the id of
// the question in the project (set by an import, otherwise the server picks one).
export interface FormCase {
    id?: number;
    qid?: string;
    tag?: string;
    question?: string;
    rationale?: string;
    reference?: string;
    open?: boolean;
}

// A case as the /api/evaluate payload has it.
export interface PayloadCase {
    id?: string;
    tag?: string;
    question: string;
    specific_rationale?: string;
    reference?: string;
}

// Form case -> the case of the payload. Empty optional fields are left out: the
// backend would keep an empty tag as the tag instead of using its default.
export function payloadCase(c: FormCase): PayloadCase {
    const text = (value: unknown) => String(value ?? "").trim();
    const optional = (key: string, value: unknown) =>
        text(value) ? { [key]: text(value) } : {};
    return {
        ...optional("id", c.qid),
        ...optional("tag", c.tag),
        question: text(c.question),
        ...optional("specific_rationale", c.rationale),
        ...optional("reference", c.reference),
    };
}

// A case with nothing typed in it (the initial empty case).
export function isBlankCase(c: FormCase): boolean {
    return !(["tag", "question", "rationale", "reference"] as const).some((key) =>
        String(c[key] ?? "").trim(),
    );
}
