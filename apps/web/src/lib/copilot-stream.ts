import type { Model } from "./api";

export class CopilotStreamError extends Error {
  readonly code?: string;

  constructor(message: string, code?: string) {
    super(message);
    this.code = code;
  }
}

type Result = Model<"Proposal"> | Model<"Clarification">;

export async function readCopilotTurn(stream: ReadableStream<Uint8Array>, started: () => void): Promise<Result> {
  const reader = stream.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) throw new Error("The response ended before the proposal was ready. Retry the same request.");
      buffer += decoder.decode(value, { stream: true });
      let separator = /\r?\n\r?\n/.exec(buffer);
      while (separator) {
        const lines = buffer.slice(0, separator.index).split(/\r?\n/);
        buffer = buffer.slice(separator.index + separator[0].length);
        const event = lines.find(line => line.startsWith("event:"))?.slice(6).trim();
        const data = lines.filter(line => line.startsWith("data:")).map(line => line.slice(5).replace(/^ /, "")).join("\n");
        if (event === "started") started();
        if (event === "proposal" || event === "clarification") return JSON.parse(data) as Result;
        if (event === "error") {
          const payload = JSON.parse(data) as {
            error?: { message?: string; code?: string; details?: { retry_after?: number } };
          };
          const retryAfter = payload.error?.details?.retry_after;
          const message = retryAfter ? `Too many requests. Try again in ${retryAfter} seconds.`
            : payload.error?.message ?? "Could not prepare the proposal.";
          throw new CopilotStreamError(message, payload.error?.code);
        }
        separator = /\r?\n\r?\n/.exec(buffer);
      }
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
