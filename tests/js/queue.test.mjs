// Run with: node --test tests/js/
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import { forEachJsonMessage } from "../../src/libgrabsite/dashboard/queue.js";

describe("forEachJsonMessage", () => {
  test("a message that is not JSON does not stop the later messages in its batch", () => {
    const seen = [];
    const reports = [];
    forEachJsonMessage(['{"n":1}', "not json", '{"n":2}'], (m) => seen.push(m.n), (...a) => reports.push(a));
    assert.deepEqual(seen, [1, 2]);
    assert.equal(reports.length, 1);
  });

  test("a message the handler throws on does not stop the later messages", () => {
    const seen = [];
    forEachJsonMessage(['{"n":1}', '{"n":2}', '{"n":3}'], (m) => {
      if (m.n === 2) {
        throw new RangeError("Invalid time value");
      }
      seen.push(m.n);
    }, () => {});
    assert.deepEqual(seen, [1, 3]);
  });
});
