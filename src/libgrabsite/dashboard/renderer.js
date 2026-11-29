import { JobsTracker } from "./jobs.js";
import { el, formatInt, formatTenths, hasText, link, regExpEscape, safeHref, tryRegExp } from "./util.js";

const FATAL_LINE_RE = /^Finished grab \S+ \S+ with exit code |^CRITICAL (Sorry|Please report)|^ERROR Fatal exception|No space left on device|^Fatal Python error:|^(Thread|Current thread) 0x/;
// The line wpull logs when a crawl ends. Every exit code ends the crawl.
const EXIT_LINE_RE = /^Finished grab \S+ \S+ with exit code (\d+)$/;
// Exit codes shown as a normal finish: 0 success, 1 generic error, and 3-8 (I/O, network,
// SSL, authentication, protocol and server errors) from wpull's ExitStatus. Code 2 is a
// parser error and is shown as fatal.
const NORMAL_EXIT_CODES = new Set(["0", "1", "3", "4", "5", "6", "7", "8"]);
export const URL_LINK_SELECTOR = ".line-normal, .line-error, .line-warning, .line-redirect, .log-url";
// Where j/k left off: a job ident, HIDDEN after "hide all", or null to follow the filter.
const HIDDEN = Symbol("hidden");

const totalResponses = (job) =>
	["r1xx", "r2xx", "r3xx", "r4xx", "r5xx", "runk"].reduce((sum, key) => sum + parseInt(job[key]), 0);

const responseSummary = (job) =>
	[["1xx", "r1xx"], ["2xx", "r2xx"], ["3xx", "r3xx"], ["4xx", "r4xx"], ["5xx", "r5xx"], ["Unknown", "runk"]]
		.map(([label, key]) => `${label}: ${formatInt.format(job[key])}`)
		.join("\n");

const lineClassFor = (code) => {
	if (code >= 400 && code < 500) {
		return "line-warning";
	}
	if (code === 0 || code >= 500) {
		return "line-error";
	}
	if (code && code >= 300 && code < 400) {
		return "line-redirect";
	}
	return "line-normal";
};

export class JobsRenderer {
	#container;
	#filterBox;
	#numCrawls;
	#menu;
	#moreDom;
	#historyLines;
	#linesPerSegment;
	#jobs = new JobsTracker();
	/** ident -> per-job DOM and line-count state */
	#info = new Map();
	#mouseInside = null;
	#firstFilterMatch = null;
	#navPosition = null;
	#aligned = false;

	constructor({ container, filterBox, numCrawls, historyLines, showNicks, moreDom, menu }) {
		this.#container = container;
		this.#filterBox = filterBox;
		this.#numCrawls = numCrawls;
		this.#menu = menu;
		this.#moreDom = moreDom;
		this.#historyLines = historyLines;
		this.#linesPerSegment = Math.max(1, Math.round(historyLines / 10));
		container.classList.toggle("show-nicks", showNicks);
		filterBox.addEventListener("input", () => {
			this.#navPosition = null;
			this.applyFilter();
		});
	}

	handleData(data) {
		const job = data.job_data;
		const added = this.#jobs.add(job);
		if (added) {
			this.#createLogContainer(job);
		}
		const info = this.#info.get(job.ident);

		let linesRendered;
		switch (data.type) {
			case "download":
				linesRendered = this.#renderDownload(data, info.logSegment);
				break;
			case "stdout":
			case "stderr":
				linesRendered = this.#renderStdout(data.message, info, job.ident);
				break;
			case "ignore":
				linesRendered = this.#renderIgnore(data, info.logSegment);
				break;
			default:
				throw new Error(`Unexpected message type ${data.type}`);
		}

		this.#updateStats(job, info);
		this.#updateLineCounts(info, job.ident, linesRendered);
		this.#updateCrawlCount();
	}

	applyFilter() {
		const re = tryRegExp(this.#filterBox.value);
		// An invalid pattern matches nothing until it is fixed.
		this.#filterBox.setAttribute("aria-invalid", String(re === null));

		// After j/k, only the job navigated to is shown. Its URL filter alone would
		// also show any other job with the same start URL.
		const onlyIdent = typeof this.#navPosition === "string" ? this.#navPosition : null;
		this.#firstFilterMatch = null;
		const matchedWindows = [];
		for (const job of this.#jobs.sorted) {
			const { logWindow } = this.#info.get(job.ident);
			const matched = re !== null && re.test(job.url) && (onlyIdent === null || job.ident === onlyIdent);
			logWindow.classList.toggle("log-window-hidden", !matched);
			logWindow.classList.remove("log-window-expanded");
			if (!matched) {
				logWindow.classList.remove("log-window-stopped");
			} else {
				matchedWindows.push(logWindow);
				this.#firstFilterMatch ??= job;
			}
		}

		// If only one window is visible, expand it so more lines are visible.
		if (matchedWindows.length === 1) {
			matchedWindows[0].classList.add("log-window-expanded");
		}

		// With few windows shown, alignment helps more than full stats do.
		this.#aligned = matchedWindows.length < this.#jobs.sorted.length;
		this.#updateAlign();
	}

	setFilter(value) {
		this.#navPosition = null;
		this.#setFilterValue(value);
	}

	#setFilterValue(value) {
		this.#filterBox.value = value;
		this.applyFilter();
	}

	showNextPrev(offset) {
		const jobs = this.#jobs.sorted;
		const n = jobs.length;
		// Track the job by its ident, not its URL: two jobs can share a start URL,
		// and a URL filter cannot tell them apart.
		let idx;
		if (this.#navPosition === HIDDEN) {
			idx = n;
		} else if (this.#navPosition !== null) {
			idx = jobs.findIndex((job) => job.ident === this.#navPosition);
			if (idx === -1) {
				idx = n;
			}
		} else {
			idx = jobs.findIndex((job) => job.ident === this.#firstFilterMatch?.ident);
			// Nothing shown yet: j goes to the first window, k to the last.
			if (idx === -1) {
				idx = n;
			}
		}
		idx += offset;
		// Past either end, hide all windows; going past the hidden state wraps around.
		if (idx === -1) {
			idx = n;
		} else if (idx === n + 1) {
			idx = 0;
		}
		if (idx === n) {
			this.#navPosition = HIDDEN;
			this.#setFilterValue("^$");
		} else {
			this.#navPosition = jobs[idx].ident;
			this.#setFilterValue(`^${regExpEscape(jobs[idx].url)}$`);
		}
	}

	openFirstMatch() {
		const url = safeHref(this.#firstFilterMatch?.url);
		if (url !== null) {
			window.open(url, "_blank", "noopener");
		}
	}

	toggleAlign() {
		this.#aligned = !this.#aligned;
		this.#updateAlign();
	}

	#updateAlign() {
		this.#container.classList.toggle("aligned", this.#aligned);
		document.querySelector("[data-action=align]").setAttribute("aria-pressed", String(this.#aligned));
	}

	#updateCrawlCount() {
		const n = this.#jobs.activeCount;
		this.#numCrawls.textContent = n === 1 ? "1 crawl" : `${n} crawls`;
	}

	#toggleFilterFor(job) {
		const filter = this.#filterBox.value;
		const isOnlyThisJob = this.#navPosition === job.ident
			|| (this.#navPosition === null && Boolean(tryRegExp(filter)?.test(job.url)) && filter.startsWith("^") && filter.endsWith("$"));
		// If this job is already the only one shown, clicking again shows nothing.
		if (isOnlyThisJob) {
			this.setFilter("^$");
			return;
		}
		// Select this job by ident, so another job with the same URL stays hidden.
		this.#navPosition = job.ident;
		this.#setFilterValue(`^${regExpEscape(job.url)}$`);
	}

	#createLogContainer(job) {
		const { ident } = job;
		const logSegment = el("div");
		const logWindow = el("div", { className: "log-window" });
		logWindow.addEventListener("mouseenter", () => {
			this.#mouseInside = ident;
			logWindow.classList.add("log-window-stopped");
		});
		logWindow.addEventListener("mouseleave", () => {
			const leave = () => {
				this.#mouseInside = null;
				logWindow.classList.remove("log-window-stopped");
			};
			// Opening the context menu moves the mouse out of the window; wait for it to close.
			if (this.#menu.isOpen) {
				this.#menu.afterClose(leave);
			} else {
				leave();
			}
		});

		const stats = {
			mb: el("span", { className: "inline-stat job-mb" }, "?"),
			responses: el("span", { className: "inline-stat job-responses" }, "?"),
			responsesPerSecond: el("span", { className: "inline-stat job-responses-per-second" }, "?"),
			queueLength: el("span", { className: "inline-stat job-in-queue" }, "? in q."),
			connections: el("span", { className: "inline-stat job-connections" }, "?"),
			delay: el("span", { className: "inline-stat job-delay" }, "? ms delay"),
			ignores: el("span", { className: "job-ignores" }, "?"),
		};

		// The server only forwards numeric started_at values, but a date that cannot
		// be shown must not stop the dashboard, so fall back to a placeholder.
		const started = new Date(parseFloat(job.started_at) * 1000);
		const startedValid = !Number.isNaN(started.getTime());
		const startedISO = startedValid ? started.toISOString() : "unknown start";
		const note = el("span", { className: "job-note" });
		const jobInfo = el("span", { className: "job-info" },
			link(job.url, job.url, "inline-stat job-url"),
			// Clicking anywhere in this area shows just this job's URL.
			el("span", { className: "stats-elements", on: { click: () => this.#toggleFilterFor(job) } },
				" on ",
				el("span", { className: "inline-stat", title: startedISO }, startedValid ? startedISO.split("T")[0].slice(5) : "?"),
				el("span", { className: "inline-stat job-nick" }, this.#showNicks ? ` by ${job.started_by}` : ""),
				note,
				"; ",
				stats.mb,
				" MB in ",
				stats.responses,
				" at ",
				stats.responsesPerSecond,
				"/s, ",
				stats.queueLength,
				"; ",
				stats.connections,
				" con. w/ ",
				stats.delay,
				"; ",
				stats.ignores,
			),
		);

		const container = el("div", { className: "job-card" },
			el("div", { className: "job-header" },
				jobInfo,
				el("input", {
					className: "job-ident",
					type: "text",
					value: ident,
					size: 28,
					spellcheck: false,
					readOnly: true,
					on: { click: (ev) => ev.currentTarget.select() },
				}),
			),
			logWindow,
		);

		this.#info.set(ident, {
			container,
			logWindow,
			logSegment,
			stats,
			jobInfo,
			note,
			lineCountWindow: 0,
			lineCountSegments: [0],
		});
		logWindow.append(logSegment);

		const idx = this.#jobs.sorted.findIndex((j) => j.ident === ident);
		const next = this.#jobs.sorted[idx + 1];
		this.#container.insertBefore(container, next ? this.#info.get(next.ident).container : null);
		this.#updateAlign();
		this.applyFilter();
	}

	get #showNicks() {
		return this.#container.classList.contains("show-nicks");
	}

	#renderDownload(data, logSegment) {
		const { response_code: code, wget_code: wget, url } = data;
		const lineClass = lineClassFor(code);
		if (this.#moreDom) {
			// Lets the user start a text selection from the left or right of the URL.
			logSegment.append(el("div", { className: `line ${lineClass}` }, `${code} ${wget} `, link(url, url, "log-url")));
		} else {
			logSegment.append(link(url, `${code} ${wget} ${url}`, `line ${lineClass}`));
		}
		return 1;
	}

	#renderIgnore(data, logSegment) {
		logSegment.append(el("div", { className: "line line-ignore" },
			el("span", null, " IGNOR "),
			link(data.url, data.url, "ignore"),
			el("span", { className: "bold" }, " by "),
			data.pattern,
		));
		return 1;
	}

	#renderStdout(message, info, ident) {
		let text = message.replace(/[\r\n]+$/, "");
		// Format DUPE/OF messages a little more nicely.
		text = text.replace(/^DUPE /, "  DUPE ").replace(/\n  OF /, "\n      OF ");

		let rendered = 0;
		for (const line of text.split("\n")) {
			if (!line) {
				continue;
			}
			info.logSegment.append(el("div", { className: "line line-stdout" }, line));
			rendered += 1;

			const exitMatch = EXIT_LINE_RE.exec(line);
			if (exitMatch) {
				// Every exit code ends the crawl, so the job leaves the active count.
				this.#jobs.markFinished(ident);
				if (NORMAL_EXIT_CODES.has(exitMatch[1])) {
					info.jobInfo.classList.add("job-info-done");
				} else {
					info.jobInfo.classList.add("job-info-fatal");
					this.#jobs.markFatal(ident);
				}
			} else if (FATAL_LINE_RE.test(line)) {
				info.jobInfo.classList.add("job-info-fatal");
				this.#jobs.markFatal(ident);
			} else if (/Script requested immediate stop/.test(line)) {
				// This can follow a fatal exception, so it replaces the fatal style.
				info.jobInfo.classList.remove("job-info-fatal");
				info.jobInfo.classList.add("job-info-aborted");
			}
		}
		return rendered;
	}

	#updateStats(job, info) {
		const s = info.stats;
		const total = totalResponses(job);

		s.mb.textContent = formatTenths.format(Number(job.bytes_downloaded) / (1024 * 1024));
		s.responses.textContent = `${formatInt.format(total)} resp.`;
		s.responses.title = responseSummary(job);
		// Counters restart on resume, so measure from resumed_at when present. The
		// clamp guards against clock skew between the grabber and this browser.
		const since = parseFloat(job.resumed_at ?? job.started_at);
		const duration = Math.max(Date.now() / 1000 - since, 1);
		s.responsesPerSecond.textContent = (total / duration).toFixed(1);

		if (job.items_queued != null && job.items_downloaded != null) {
			const queued = parseInt(job.items_queued, 10);
			const downloaded = parseInt(job.items_downloaded, 10);
			s.queueLength.textContent = `${formatInt.format(Math.max(queued - downloaded, 0))} in q.`;
			s.queueLength.title = `${formatInt.format(queued)} queued\n${formatInt.format(downloaded)} downloaded`;
		}

		s.connections.textContent = job.concurrency;

		const min = parseInt(job.delay_min);
		const max = parseInt(job.delay_max);
		const delayText = min === max ? String(min) : `${min}-${max}`;
		s.delay.textContent = `${delayText} ms delay`;

		const suppressed = Boolean(job.suppress_ignore_reports);
		s.ignores.textContent = suppressed ? "igoff" : "igon";
		s.ignores.classList.toggle("job-igoff", suppressed);

		info.note.textContent = hasText(job.note) ? ` (${job.note})` : "";
	}

	#updateLineCounts(info, ident, linesRendered) {
		info.lineCountWindow += linesRendered;
		info.lineCountSegments[info.lineCountSegments.length - 1] += linesRendered;

		if (info.lineCountSegments[info.lineCountSegments.length - 1] >= this.#linesPerSegment) {
			const newSegment = el("div");
			info.logWindow.append(newSegment);
			info.logSegment = newSegment;
			info.lineCountSegments.push(0);
		}

		// Don't move the view while the user is looking at this window.
		if (this.#mouseInside === ident) {
			return;
		}
		// Keep scrollback for jobs with a fatal exception so the traceback can be found.
		if (!this.#jobs.hasFatal(ident)) {
			while (info.lineCountWindow >= this.#historyLines + this.#linesPerSegment) {
				info.logWindow.firstElementChild.remove();
				info.lineCountWindow -= info.lineCountSegments.shift();
			}
		}
		info.logWindow.scrollTop = 999999;
	}
}
