import assert from "node:assert/strict";
import test from "node:test";

import * as lib from "../../frontend/cases.ts";

test("payloadCase trims, maps rationale and leaves out empty optional fields", () => {
    assert.deepEqual(
        lib.payloadCase({
            tag: " python ",
            question: " What is 2+2? ",
            rationale: "Must say 4.",
            reference: "Four.",
        }),
        {
            tag: "python",
            question: "What is 2+2?",
            specific_rationale: "Must say 4.",
            reference: "Four.",
        },
    );
    assert.deepEqual(lib.payloadCase({ tag: "", question: "Q2", rationale: "", reference: "" }), {
        question: "Q2",
    });
});

test("payloadCase sends the question id of an imported case, and only then", () => {
    assert.deepEqual(lib.payloadCase({ qid: " en-fact ", question: "Q" }), {
        id: "en-fact",
        question: "Q",
    });
    assert.ok(!("id" in lib.payloadCase({ qid: "  ", question: "Q" })));
});

test("isBlankCase is true only when nothing is typed", () => {
    assert.equal(lib.isBlankCase({ tag: "", question: " ", rationale: "", reference: "" }), true);
    assert.equal(lib.isBlankCase({ tag: "", question: "", rationale: "", reference: "r" }), false);
});
