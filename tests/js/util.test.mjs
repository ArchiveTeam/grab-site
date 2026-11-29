// Run with: node --test tests/js/
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import { parseCount } from "../../src/libgrabsite/dashboard/util.js";

describe("parseCount", () => {
  test("accepts a whole number of at least 1", () => {
    assert.equal(parseCount("500", 1000), 500);
    assert.equal(parseCount("1", 1000), 1);
  });

  test("falls back for text that is not a usable count", () => {
    // NaN here would make the history trimming silently stop.
    for (const text of ["abc", "", "0", "-3", "2.5", "NaN", "Infinity"]) {
      assert.equal(parseCount(text, 1000), 1000, `for ${JSON.stringify(text)}`);
    }
  });
});
