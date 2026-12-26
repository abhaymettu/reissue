// A refund desk that consumes the CLI's JSON contract. No access to SQLite internals.
import { spawnSync } from "node:child_process";

const [, , python, db, key, assignedVersion] = process.argv;

function reissue(...args) {
  const result = spawnSync(python, ["-m", "reissue", "--db", db, "--json", ...args],
                           { encoding: "utf8" });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    process.stderr.write(result.stderr);
    process.exit(result.status ?? 1);
  }
  return JSON.parse(result.stdout);
}

const ticket = reissue("show", key);
if (ticket.closed || ticket.case.owner !== "refund-desk" ||
    String(ticket.version) !== assignedVersion) {
  console.error("This assignment is no longer current.");
  process.exit(3);
}
const cents = ticket.case.facts.unused_cents;
if (ticket.verdict.outcome !== "refund" || !/^[1-9][0-9]*$/.test(cents)) {
  console.error("The refund desk needs a refund decision and a positive balance.");
  process.exit(4);
}

const digits = cents.padStart(3, "0");
const amount = `$${digits.slice(0, -2)}.${digits.slice(-2)}`;
// A change since 'show' makes 'finish' fail. Never retry with a newer version.
const done = reissue("finish", key, assignedVersion);
console.log(`Node.js recorded a simulated ${done.verdict.outcome} of ${amount} for ${key}.`);
