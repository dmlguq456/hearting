/**
 * The headless browser every design tool starts, and one line about what is
 * missing in place of Node's or the browser's own long error.
 */
import { spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";

// The installer prepares the packages and the browser, so it knows what it could not get.
const INSTALLER = fileURLToPath(new URL("../install/design_tools_install.py", import.meta.url));

/** An Error whose message and stack are that one line. */
export function unavailable(cause) {
  const text = String(cause?.message || cause);
  const asked = spawnSync(process.env.HEARTING_PYTHON || "python3", ["-B", INSTALLER, "gap"], {
    input: text, encoding: "utf8", timeout: 10000,
  });
  const error = new Error(asked.stdout?.trim() || `design tools unavailable: ${text.trim().split("\n")[0]}`);
  error.stack = error.message;
  error.unavailable = true;
  return error;
}

export async function launch() {
  try {
    const { chromium } = await import("playwright");
    return await chromium.launch({ headless: true });
  } catch (cause) {
    throw unavailable(cause);
  }
}
