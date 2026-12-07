import assert from "node:assert/strict";
import { test } from "node:test";
import { readCopilotTurn } from "../src/lib/copilot-stream.ts";

function chunks(text) {
  const bytes = new TextEncoder().encode(text);
  return new ReadableStream({
    start(controller) {
      for (let offset = 0; offset < bytes.length; offset += 3) controller.enqueue(bytes.slice(offset, offset + 3));
      controller.close();
    },
  });
}

test("receives progress and parses a fragmented UTF-8 clarification", async () => {
  let starts = 0;
  const response = await readCopilotTurn(chunks(
    'event: started\r\ndata: {}\r\n\r\nevent: clarification\ndata: {"status":"clarification_required","question":"Café?"}\n\n',
  ), () => { starts++; });
  assert.equal(starts, 1);
  assert.equal(response.question, "Café?");
});

test("reports terminal errors and treats a missing result as retryable", async () => {
  await assert.rejects(readCopilotTurn(chunks(
    'event: error\ndata: {"error":{"message":"The item was not found."}}\n\n',
  ), () => {}), /The item was not found/);
  await assert.rejects(readCopilotTurn(chunks("event: started\ndata: {}\n\n"), () => {}), /Retry the same request/);
});

test("preserves a budget error code for the restart action and a rate-limit delay for the buyer", async () => {
  await assert.rejects(readCopilotTurn(chunks(
    'event: error\ndata: {"error":{"code":"COPILOT_BUDGET_EXHAUSTED","message":"Session budget exhausted."}}\n\n',
  ), () => {}), { code: "COPILOT_BUDGET_EXHAUSTED" });
  await assert.rejects(readCopilotTurn(chunks(
    'event: error\ndata: {"error":{"code":"RATE_LIMITED","details":{"retry_after":15}}}\n\n',
  ), () => {}), /Try again in 15 seconds/);
});
