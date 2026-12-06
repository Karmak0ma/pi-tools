import { mkdtemp, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { createFileSink, createLogger, diagnosticsPath } from "../../src/observability/logger.ts";

describe("diagnostics file", () => {
  let dir: string;
  beforeEach(async () => { dir = await mkdtemp(join(tmpdir(), "dcp-diag-")); });
  afterEach(async () => { await rm(dir, { recursive: true, force: true }); });

  it("lives next to the savings ledger in the agent directory", () => {
    expect(diagnosticsPath({ PI_CODING_AGENT_DIR: dir })).toBe(join(dir, "dcp_diagnostics.jsonl"));
  });

  it("appends one timestamped, metadata-only JSON line per diagnostic", async () => {
    const path = join(dir, "nested", "dcp_diagnostics.jsonl");
    const logger = createLogger("9.9.9", createFileSink(path));
    logger.diagnostic({ reason: "raw_context_sent", detail: "mutation_blocked" });
    logger.diagnostic({ reason: "state_conflict" });

    const lines = (await readFile(path, "utf8")).trim().split("\n").map((line) => JSON.parse(line));
    expect(lines).toHaveLength(2);
    expect(lines[0]).toMatchObject({ extensionVersion: "9.9.9", reason: "raw_context_sent", detail: "mutation_blocked" });
    expect(Date.parse(lines[0].ts)).not.toBeNaN();
    expect((await stat(path)).mode & 0o777).toBe(0o600);
  });

  it("rotates once the file passes its size cap, keeping one old copy", async () => {
    const path = join(dir, "dcp_diagnostics.jsonl");
    const logger = createLogger("1", createFileSink(path, 200));
    for (let i = 0; i < 10; i++) logger.diagnostic({ reason: "state_conflict" });

    expect((await stat(path)).size).toBeLessThanOrEqual(400);
    expect((await stat(`${path}.1`)).size).toBeGreaterThan(0);
  });

  it("never throws when the file cannot be written", () => {
    // A directory at the file path makes every append fail.
    const logger = createLogger("1", createFileSink(dir));
    expect(() => logger.diagnostic({ reason: "state_conflict" })).not.toThrow();
  });
});
