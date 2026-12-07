import assert from "node:assert/strict";
import { test } from "node:test";
import { proposalHash } from "../src/lib/proposal-hash.ts";

test("review digest matches Python for decimal strings, nulls and Unicode inventory specs", async () => {
  const draft = {
    terms: { quantity: "2.500", budget_unit_price: null },
    item: { name: "Café ☕", specs: { "2": "B", "10": "A", "𐀀": "quoted \"text\"", "ﬀ": "line\nbreak" } },
  };
  // Generated with ventureos.copilot.workflow.digest.
  assert.equal(await proposalHash(draft), "0c0cc2f60c035b9e9d20df9f659a26052ad05b19885b4ee2af2874dfe2c9bb5a");
  assert.notEqual(await proposalHash({ ...draft, terms: { ...draft.terms, quantity: "2.501" } }), await proposalHash(draft));
});
