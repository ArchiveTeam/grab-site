// Run with: node --test tests/js/
import { describe, test } from "node:test";
import assert from "node:assert/strict";
import { installGlobals, makeEl } from "./dom-stub.mjs";

installGlobals();
const { JobsRenderer } = await import("../../src/libgrabsite/dashboard/renderer.js");

function makeRenderer() {
  const container = makeEl("div");
  const filterBox = makeEl("input");
  const renderer = new JobsRenderer({
    container,
    filterBox,
    numCrawls: makeEl("span"),
    historyLines: 1000,
    showNicks: false,
    moreDom: false,
    menu: { isOpen: false, afterClose() {} },
  });
  return { renderer, container };
}

function job(ident, url, startedAt) {
  return {
    ident,
    url,
    started_at: startedAt,
    bytes_downloaded: 0,
    items_queued: 0,
    items_downloaded: 0,
    concurrency: 2,
    delay_min: 0,
    delay_max: 0,
    r1xx: 0, r2xx: 0, r3xx: 0, r4xx: 0, r5xx: 0, runk: 0,
  };
}

function addJob(renderer, j) {
  renderer.handleData({
    type: "download",
    job_data: j,
    url: j.url,
    response_code: 200,
    wget_code: "OK",
  });
}

// Each card is [header, logWindow]; the header's second child is the ident input.
function visibleIdents(container) {
  return container.children
    .filter((card) => !card.children[1].classes.has("log-window-hidden"))
    .map((card) => card.children[0].children[1].value);
}

describe("keyboard job navigation", () => {
  // Newest first: C (t=3), B (t=2), A (t=1).
  function threeJobs(urlA, urlB, urlC) {
    const { renderer, container } = makeRenderer();
    addJob(renderer, job("A", urlA, 1));
    addJob(renderer, job("B", urlB, 2));
    addJob(renderer, job("C", urlC, 3));
    return { renderer, container };
  }

  // With every window shown, the newest job counts as the current one, so the
  // first j moves on to the second job. That is the long-standing behaviour.
  test("j steps through each job, then hides all, then wraps", () => {
    const { renderer, container } = threeJobs("https://a/", "https://b/", "https://c/");
    const seen = [];
    for (let i = 0; i < 5; i++) {
      renderer.showNextPrev(1);
      seen.push(visibleIdents(container));
    }
    assert.deepEqual(seen, [["B"], ["A"], [], ["C"], ["B"]]);
  });

  test("j still reaches every job when two jobs share a URL", () => {
    // Re-crawling the same site gives two jobs with the same start URL.
    const { renderer, container } = threeJobs("https://x/", "https://x/", "https://y/");
    const seen = [];
    for (let i = 0; i < 4; i++) {
      renderer.showNextPrev(1);
      seen.push(visibleIdents(container));
    }
    assert.deepEqual(seen, [["B"], ["A"], [], ["C"]]);
  });

  test("k walks backwards through jobs that share a URL", () => {
    const { renderer, container } = threeJobs("https://x/", "https://x/", "https://y/");
    const seen = [];
    for (let i = 0; i < 4; i++) {
      renderer.showNextPrev(-1);
      seen.push(visibleIdents(container));
    }
    assert.deepEqual(seen, [[], ["A"], ["B"], ["C"]]);
  });

  test("a manual filter change restarts navigation", () => {
    const { renderer, container } = threeJobs("https://a/", "https://b/", "https://c/");
    renderer.showNextPrev(1); // B
    renderer.showNextPrev(1); // A
    renderer.setFilter("");
    assert.deepEqual(visibleIdents(container), ["C", "B", "A"]);
    renderer.showNextPrev(1);
    assert.deepEqual(visibleIdents(container), ["B"]);
  });

  test("navigation keeps its place when a newer job arrives", () => {
    const { renderer, container } = threeJobs("https://a/", "https://b/", "https://c/");
    renderer.showNextPrev(1); // B
    renderer.showNextPrev(1); // A
    addJob(renderer, job("D", "https://d/", 4));
    renderer.showNextPrev(1); // past A: everything hidden
    assert.deepEqual(visibleIdents(container), []);
  });
});

describe("clicking a job's stats line", () => {
  // The click on the stats text is handled by a listener on that element.
  function statsLineOf(container, ident) {
    const card = container.children.find((c) => c.children[0].children[1].value === ident);
    return card.children[0].children[0].children[1];
  }

  test("shows only that job when another job has the same URL", () => {
    const { renderer, container } = makeRenderer();
    addJob(renderer, job("A", "https://x/", 1));
    addJob(renderer, job("B", "https://x/", 2));
    statsLineOf(container, "B").click();
    assert.deepEqual(visibleIdents(container), ["B"]);
  });

  test("clicking the same job again hides everything", () => {
    const { renderer, container } = makeRenderer();
    addJob(renderer, job("A", "https://x/", 1));
    addJob(renderer, job("B", "https://x/", 2));
    statsLineOf(container, "B").click();
    statsLineOf(container, "B").click();
    assert.deepEqual(visibleIdents(container), []);
  });
});

describe("started_at that the dashboard cannot display", () => {
  test("a non-numeric started_at does not throw", () => {
    const { renderer } = makeRenderer();
    assert.doesNotThrow(() => addJob(renderer, job("bad", "https://bad/", "garbage")));
  });

  test("the filter keeps working after a bad job", () => {
    const { renderer, container } = makeRenderer();
    addJob(renderer, job("bad", "https://bad/", "garbage"));
    addJob(renderer, job("good", "https://good/", 5));
    assert.doesNotThrow(() => renderer.setFilter(""));
    assert.deepEqual(visibleIdents(container).sort(), ["bad", "good"]);
  });

  test("a bad job does not stop later messages for other jobs", () => {
    const { renderer } = makeRenderer();
    addJob(renderer, job("bad", "https://bad/", "garbage"));
    assert.doesNotThrow(() => addJob(renderer, job("good", "https://good/", 5)));
  });
});

describe("finished crawls", () => {
  // The "N crawls" count is the crawls that have not reported an exit line.
  function renderWithCount() {
    const numCrawls = makeEl("span");
    const renderer = new JobsRenderer({
      container: makeEl("div"),
      filterBox: makeEl("input"),
      numCrawls,
      historyLines: 1000,
      showNicks: false,
      moreDom: false,
      menu: { isOpen: false, afterClose() {} },
    });
    return { renderer, numCrawls };
  }

  function sendLine(renderer, ident, message) {
    renderer.handleData({
      type: "stdout",
      job_data: job(ident, `https://${ident.toLowerCase()}/`, 1),
      message,
    });
  }

  // wpull's exit codes: 0 success, 1 generic, 2 parser error, 3-8 I/O, network, SSL,
  // authentication, protocol and server errors. Every one of them ends the crawl.
  for (const code of [0, 1, 2, 3, 4, 5, 6, 7, 8]) {
    test(`a crawl that exits with code ${code} is no longer counted as active`, () => {
      const { renderer, numCrawls } = renderWithCount();
      addJob(renderer, job("A", "https://a/", 1));
      assert.equal(numCrawls.textContent, "1 crawl");
      sendLine(renderer, "A", `Finished grab A https://a/ with exit code ${code}`);
      assert.equal(numCrawls.textContent, "0 crawls");
    });
  }
});
