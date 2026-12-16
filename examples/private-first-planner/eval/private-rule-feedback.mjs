import { execFile } from "node:child_process";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";
import { buildRuleFeedback } from "./rule-verification-feedback.mjs";

function verifyLocally(python, project, sql) {
  const script = fileURLToPath(new URL("./verify-rules.py", import.meta.url));
  return new Promise((resolve, reject) => {
    const child = execFile(python, [script, project], (error, stdout) => {
      if (error) return reject(error);
      try {
        resolve(JSON.parse(stdout));
      } catch (error) {
        reject(error);
      }
    });
    child.stdin.on("error", reject);
    child.stdin.end(JSON.stringify({ sql }));
  });
}

// Each episode must own its audit stream. Accepted SQL follows the attempt
// carrying the request ID. Never send the audit stream to the planner.
export function privateRuleFeedback({
  auditPath,
  project,
  python = "python3",
  readEvents = async () =>
    (await readFile(auditPath, "utf8"))
      .split("\n")
      .filter(Boolean)
      .map(JSON.parse),
  verify = (sql) => verifyLocally(python, project, sql),
}) {
  return async (candidate) => {
    const { requestId, response } = candidate;
    let currentRequest;
    const sql = new Set();
    for (const event of await readEvents()) {
      if (event.event === "private_sql_attempt")
        currentRequest = event.request_id;
      if (
        requestId &&
        currentRequest === requestId &&
        event.event === "private_sql" &&
        typeof event.sql === "string" &&
        ["kind", "columns", "rows"].every((key) =>
          isDeepStrictEqual(event.result?.[key], response.result[key]),
        )
      )
        sql.add(event.sql);
    }
    let shadow = { checks: {}, reason: "bound_audit_sql_unavailable" };
    if (sql.size) {
      const verdicts = await verify([...sql]);
      shadow =
        verdicts.length === sql.size &&
        verdicts.every((v) => isDeepStrictEqual(v, verdicts[0]))
          ? verdicts[0]
          : { checks: {}, reason: "ambiguous_bound_sql_verdicts" };
    }
    return buildRuleFeedback({ ...candidate, shadow });
  };
}
