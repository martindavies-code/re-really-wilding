import { defineConfig } from "cf/config";

import * as entrypoint from "./src/index.js" with { type: "cf-worker" };

export default defineConfig({
  worker: {
    name: "rrw-api",
    entrypoint,
    compatibilityDate: "2026-12-03",
    observability: {
      enabled: true,
      redactQueryString: true,
      logs: { enabled: true },
      traces: { enabled: true },
    },
  },
});
