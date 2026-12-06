import { tmpdir } from "node:os";
import { join } from "node:path";
import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    include: ["test/**/*.test.ts"],
    pool: "forks",
    passWithNoTests: true,
    testTimeout: 10_000,
    // DCP writes its savings ledger and diagnostics log under the agent
    // directory. Point tests at a scratch directory so a test that loads the
    // real extension entry can never write into the user's ~/.pi/agent.
    // Tests that need an isolated directory still override this themselves.
    env: { PI_CODING_AGENT_DIR: join(tmpdir(), "pi-dcp-test-agent") },
  },
});
