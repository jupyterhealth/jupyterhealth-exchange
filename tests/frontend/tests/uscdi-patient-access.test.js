import { describe, test, expect, beforeAll, beforeEach, afterEach, jest } from "@jest/globals";
const fs = require("fs");
const path = require("path");

const STATIC = path.resolve(__dirname, "../../../core/static");
const TEMPLATES = path.resolve(__dirname, "../../../core/templates");

function componentHtml(file) {
  return fs.readFileSync(file, "utf8").replace(/{% ?verbatim ?%}|{% ?endverbatim ?%}/g, "");
}

function renderShell() {
  document.body.innerHTML =
    `<div id="pf_main"></div><div id="navLoadingOverlay"></div>` +
    ["rail", "error", "done", "receipt", "importing"]
      .map((c) => componentHtml(path.join(TEMPLATES, `common/patient_facing/components/${c}.html`)))
      .join("") +
    componentHtml(path.join(TEMPLATES, "clients/uscdi-patient-access/components/connect.html")) +
    componentHtml(path.join(TEMPLATES, "clients/uscdi-patient-access/components/manage.html"));
  window.pfRegisterPartials();
}

function jsonResponse(body, ok = true) {
  return Promise.resolve({ ok: ok, status: ok ? 200 : 400, json: () => Promise.resolve(body) });
}

function respond(status, body) {
  return Promise.resolve({ ok: status < 400, status: status, json: () => Promise.resolve(body) });
}

// Let the promise chains a click or a submit started run to the end.
function settle() {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

const AUTHORIZE = "https://ehr.example.org/authorize?state=s";

function launchCalls() {
  return global.fetch.mock.calls.filter((c) => String(c[0]).endsWith("/api/v1/uscdi-patient-access/launch"));
}

const JOB = {
  id: "j1",
  status: "done",
  terminal: true,
  dataSourceId: 5,
  fhirSourceId: 90001,
  finishedAt: "2026-11-06T12:00:00Z",
  source: { brand: "Example Health", location: "Example Clinic" },
  types: [
    { label: "Labs", resourceType: "Observation", status: "ok", count: 3 },
    { label: "Vital Signs", resourceType: "Observation", status: "ok", count: 2 },
    { label: "Conditions", resourceType: "Condition", status: "not_requested", count: 0 },
  ],
  documents: { status: "ok", stored: 1, skipped: 0 },
  deliveries: [{ backend: "jhe", status: "done" }],
  delivered: "all",
  failureKind: null,
};
const RUNNING = { ...JOB, status: "fetching", terminal: false, finishedAt: null, delivered: "none" };
const FAILED = { ...JOB, status: "failed", terminal: true, delivered: "none", failureKind: "contact_study" };

function mainText() {
  return document.getElementById("pf_main").textContent;
}

beforeAll(() => {
  global.Handlebars = require(path.join(STATIC, "common/js/handlebars.min.js"));
  require(path.join(STATIC, "common/js/common.js"));
  require(path.join(STATIC, "common/js/patient-facing.js"));
  require(path.join(STATIC, "clients/uscdi-patient-access/js/client-uscdi-patient-access.js"));
});

beforeEach(() => {
  global.fetch = jest.fn();
  sessionStorage.clear();
  global.PATIENT_FACING_CONFIG = {
    dataSourceIds: [5],
    sourceLabels: { 5: "USCDI Patient Access" },
    pageUrl: "/clients/uscdi-patient-access/",
    siteTitle: "T",
    expectedResourceTypes: ["Condition", "Observation"],
    available: true,
    allowHttpSignIn: false,
  };
  window.storeToken("tok");
  global.CONSTANTS = { EHR_SUPPORTED_SCOPES: { "patient/Observation.read": "Labs & Vital Signs" } };
  renderShell();
});

afterEach(() => {
  jest.restoreAllMocks();
});

// The connect step as the shell renders it. The launch answers with an authorize URL, and the page
// going there is captured instead of followed (jsdom cannot navigate).
async function connectStep(launchAnswer = () => respond(200, { authorizeUrl: AUTHORIZE })) {
  global.fetch = jest.fn((url) => (String(url).includes("/launch") ? launchAnswer() : jsonResponse({ results: [] })));
  await window.pfClient.connect({ id: 5 });
  const go = jest.spyOn(window.upaBrowser, "go").mockImplementation(() => {});
  return { form: document.getElementById("launch-form"), go };
}

function launched(i = 0) {
  const [, options] = launchCalls()[i];
  return { headers: options.headers, body: JSON.parse(options.body) };
}

describe("the picker and the launch", () => {
  test("searches the brands on the client's own route, with the token", async () => {
    const rows = [{ id: 9, brandName: "Example Health", facilityName: "Clinic", addressText: "1 Main" }];
    global.fetch = jest.fn(() => jsonResponse({ results: rows }));
    expect(await window.upaSearchBrands("example")).toEqual(rows);
    expect(global.fetch.mock.calls[0][0]).toContain("/api/v1/uscdi-patient-access/brands?q=example");
    expect(global.fetch.mock.calls[0][1].headers.Authorization).toBe("Bearer tok");
  });

  test("a failed search is an empty list", async () => {
    global.fetch = jest.fn(() => jsonResponse({ error: "x" }, false));
    expect(await window.upaSearchBrands("x")).toEqual([]);
  });

  test("the connect form posts nowhere itself, and the search box stays outside it", async () => {
    const { form } = await connectStep();
    expect(form.getAttribute("method")).toBeNull();
    expect(form.getAttribute("action")).toBeNull();
    expect(new FormData(form).get("data_source_id")).toBe("5");
    expect(form.contains(document.getElementById("hospital-search"))).toBe(false);
    const submit = new Event("submit", { cancelable: true });
    form.dispatchEvent(submit);
    expect(submit.defaultPrevented).toBe(true); // never a native submit
  });

  test("the launch sends JSON with the token, then goes to the authorize URL", async () => {
    const { go } = await connectStep();
    document.getElementById("launch-location").value = "9";
    await window.upaLaunch(document.getElementById("launch-form"));
    const { headers, body } = launched();
    expect(headers.Authorization).toBe("Bearer tok");
    expect(headers["Content-Type"]).toBe("application/json");
    expect(body).toEqual({ location_id: "9", data_source_id: "5", scopes: [] });
    expect(go).toHaveBeenCalledWith(AUTHORIZE);
  });

  test("only an https authorize URL is followed, unless the server allows http", async () => {
    expect(window.upaSafeSignInUrl("https://ehr.example.org/a")).toBe(true);
    expect(window.upaSafeSignInUrl("http://ehr.example.org/a")).toBe(false);
    expect(window.upaSafeSignInUrl("javascript:alert(1)")).toBe(false);
    expect(window.upaSafeSignInUrl(undefined)).toBe(false);
    global.PATIENT_FACING_CONFIG.allowHttpSignIn = true;
    expect(window.upaSafeSignInUrl("http://localhost:9000/a")).toBe(true);
    global.PATIENT_FACING_CONFIG.allowHttpSignIn = false;
    const { go } = await connectStep(() => respond(200, { authorizeUrl: "http://ehr.example.org/a" }));
    await window.upaLaunch(document.getElementById("launch-form"));
    expect(go).not.toHaveBeenCalled();
    expect(document.getElementById("pf_main").textContent).toContain("We couldn't reach your healthcare organization");
  });

  test("a refused launch shows its reason's copy, never the server's text", async () => {
    const { go } = await connectStep(() => respond(400, { reason: "no_types", detail: "Server words" }));
    await window.upaLaunch(document.getElementById("launch-form"));
    const text = document.getElementById("pf_main").textContent;
    expect(text).toContain("Please choose at least one kind of record to share.");
    expect(text).not.toContain("Server words");
    expect(go).not.toHaveBeenCalled();
    expect(window.location.search).toContain("reason=no_types");
  });

  test("a server error at launch is JHE's own fault, not the hospital's", async () => {
    await connectStep(() => Promise.resolve({ ok: false, status: 500, json: () => Promise.reject(new Error("html")) }));
    await window.upaLaunch(document.getElementById("launch-form"));
    expect(window.location.search).toContain("reason=service_fault");
    expect(document.getElementById("pf_main").textContent).toContain("Something went wrong on our side");
  });

  test("a launch whose token has died says the session has ended", async () => {
    await connectStep(() => respond(401, { detail: "Authentication credentials were not provided." }));
    await window.upaLaunch(document.getElementById("launch-form"));
    expect(document.getElementById("pf_main").textContent).toContain("Your session has ended");
  });

  test("a vendor whose own screen asks per type submits straight away, without the checklist", async () => {
    expect(window.upaTypeChoice({ skipTypeChecklist: true })).toBe("ehr");
    expect(window.upaTypeChoice({ skipTypeChecklist: false })).toBe("host");
    expect(window.upaTypeChoice({})).toBe("host");
    const { go } = await connectStep();
    window.upaAfterHospital({ id: 9, skipTypeChecklist: true, supportedScopes: "patient/Patient.read patient/Observation.read" });
    await settle();
    expect(launchCalls().length).toBe(1);
    expect(launched().body.location_id).toBe("9");
    expect(launched().body.scopes).toEqual([]); // the server requests every type for this vendor
    expect(document.getElementById("scope-picker").hidden).toBe(true);
    expect(go).toHaveBeenCalledWith(AUTHORIZE);
  });

  test("a vendor without its own per-type screen gets the checklist; Continue launches with the ticked types", async () => {
    global.CONSTANTS.EHR_SUPPORTED_SCOPES["patient/Patient.read"] = "Demographics";
    await connectStep();
    window.upaAfterHospital({ id: 9, skipTypeChecklist: false, supportedScopes: "patient/Patient.read patient/Observation.read" });
    await settle();
    expect(launchCalls().length).toBe(0);
    expect(document.getElementById("scope-picker").hidden).toBe(false);
    expect(document.activeElement).toBe(document.querySelector("#scope-picker-list input[type=checkbox]"));
    document.querySelector('#scope-picker-list input[value="patient/Patient.read"]').checked = false;
    document.getElementById("scope-picker-continue").click();
    await settle();
    expect(launchCalls().length).toBe(1);
    expect(launched().body).toEqual({ location_id: "9", data_source_id: "5", scopes: ["patient/Observation.read"] });
  });

  test("the checklist offers the vendor's known scopes as ticked form fields", () => {
    const list = document.createElement("div");
    const rendered = window.upaRenderScopePicker(list, { supportedScopes: "patient/Observation.read patient/Unknown.read" });
    expect(rendered).toBe(1);
    const box = list.querySelector("input[type=checkbox]");
    expect([box.name, box.value, box.checked]).toEqual(["scopes", "patient/Observation.read", true]);
  });

  test("the result count is announced while typing, and a slower earlier search is ignored", async () => {
    const pending = {};
    global.fetch = jest.fn((url) => new Promise((resolve) => {
      const q = new URL(url, "http://x").searchParams.get("q");
      pending[q] = (rows) => resolve({ ok: true, status: 200, json: () => Promise.resolve({ results: rows }) });
      if (q === "") pending[q]([]);
    }));
    await window.pfClient.connect({ id: 5 });
    const status = document.getElementById("hospital-results-status");
    expect(status.textContent).toBe("");
    const input = document.getElementById("hospital-search");
    input.value = "ma";
    input.dispatchEvent(new Event("input"));
    await new Promise((resolve) => setTimeout(resolve, 250));
    input.value = "mad";
    input.dispatchEvent(new Event("input"));
    await new Promise((resolve) => setTimeout(resolve, 250));
    pending.mad([{ id: 1, brandName: "Madison" }]);
    await settle();
    pending.ma([{ id: 2, brandName: "A" }, { id: 3, brandName: "B" }]);
    await settle();
    expect(document.querySelectorAll("#hospital-results [data-brand-result]")).toHaveLength(1);
    expect(status.textContent).toBe("1 result");
  });
});

describe("status and done", () => {
  test("per-type lines and progress copy", () => {
    expect(window.upaTypeLine(JOB.types[0])).toBe("Labs: 3 record(s)");
    expect(window.upaTypeLine(JOB.types[2])).toBe("Conditions: not selected");
    expect(window.upaProgressCopy({ ...JOB, status: "fetching" })).toBe("3 of 3 record types fetched · 5 records so far");
    expect(window.upaProgressCopy({ ...JOB, status: "retrying" })).toBe("Delivery hit a problem; retrying automatically.");
  });

  test("the receipt sums rows by resource type and lists what was not synced", () => {
    const receipt = window.upaReceipt(JOB);
    expect(receipt.synced).toEqual([{ label: expect.any(String), n: 5 }]);
    expect(receipt.notSynced.length).toBe(1);
    expect(receipt.total).toBe(5);
  });

  test("a type that was fetched and came back empty is synced with 0, not 'not synced'", () => {
    const job = { ...JOB, types: [...JOB.types, { label: "Immunizations", resourceType: "Immunization", status: "ok", count: 0 }] };
    global.PATIENT_FACING_CONFIG.expectedResourceTypes = ["Condition", "Observation", "Immunization"];
    const receipt = window.upaReceipt(job);
    expect(receipt.synced.map((r) => r.n)).toEqual([5, 0]);
    expect(receipt.notSynced.map((r) => r.n)).toEqual([0]); // Conditions: not requested
  });

  test("the status route goes to done when the job is done", async () => {
    global.fetch = jest.fn(() => jsonResponse(JOB));
    const nav = jest.spyOn(window, "pfNav").mockImplementation(() => Promise.resolve());
    await window.upaStatus({ job: "j1", source: "5" });
    expect(nav).toHaveBeenCalledWith("done", { source: "5", job: "j1" }, true);
    nav.mockRestore();
  });

  test("a failed job is worded by its kind, never with the server's own text", async () => {
    global.fetch = jest.fn(() => jsonResponse({ ...FAILED, failureKind: "reconnect", failure: "x" }));
    await window.upaStatus({ job: "j1", source: "5" });
    expect(mainText()).toContain("Please connect again");
    expect(mainText()).toContain("so nothing was sent");
    expect(buttonLabels()).toContain("Connect again");
    expect(mainText()).not.toContain("x");
  });

  test("every kind a pull can end with has copy for nothing sent and for some sent", () => {
    expect(Object.keys(window.UPA_FAILURE_COPY).sort()).toEqual(["consent_withdrawn", "contact_study", "reconnect", "retry_later"]);
    for (const kind of Object.keys(window.UPA_FAILURE_COPY)) {
      const none = window.upaFailureCopy({ failureKind: kind, delivered: "none" });
      const some = window.upaFailureCopy({ failureKind: kind, delivered: "some" });
      expect(none.title && none.message && some.title && some.message).toBeTruthy();
      expect(some.message).toContain("Some of your records were sent");
      expect(some.message).not.toMatch(/nothing was sent/i);
      expect(none.message).not.toContain("Some of your records were sent");
    }
  });

  test("a pull that failed after one of two deliveries is never worded as nothing sent", async () => {
    global.fetch = jest.fn(() => jsonResponse({ ...FAILED, failureKind: "consent_withdrawn", delivered: "some" }));
    await window.upaStatus({ job: "j1", source: "5" });
    expect(mainText()).toContain("Some of your records were sent to your study before you stopped sharing");
    expect(mainText()).not.toContain("Nothing was sent");
    expect(buttonLabels()).not.toContain("Connect again"); // connecting again cannot help: only Back
  });

  test("stopping sharing before anything was sent says so, without a way to connect again", async () => {
    global.fetch = jest.fn(() => jsonResponse({ ...FAILED, failureKind: "consent_withdrawn" }));
    await window.upaStatus({ job: "j1", source: "5" });
    expect(mainText()).toContain("Nothing was sent");
    expect(mainText()).toContain("You stopped sharing before your records were sent.");
    expect(buttonLabels()).not.toContain("Connect again");
  });

  test("a failure the study team must look at offers to connect again, whatever was sent", async () => {
    global.fetch = jest.fn(() => jsonResponse({ ...FAILED, delivered: "some" }));
    await window.upaStatus({ job: "j1", source: "5" });
    expect(mainText()).toContain("Some of your records were sent to your study, but not all.");
    expect(buttonLabels()).toContain("Connect again");
  });

  test("a kind this page does not know is worded as the general failure", () => {
    expect(window.upaFailureCopy({ failureKind: "new_kind", delivered: "none" }).title).toBe("We couldn't send your records");
    expect(window.upaFailureCopy({ failureKind: "constructor", delivered: "some" }).title).toBe("We couldn't send all your records");
  });

  test("the done route hands a pull that is not done to the status screen", async () => {
    for (const job of [RUNNING, FAILED]) {
      global.fetch = jest.fn(() => jsonResponse(job));
      const nav = jest.spyOn(window, "pfNav").mockImplementation(() => Promise.resolve());
      await window.upaDone({ job: "j1", source: "5" });
      expect(nav).toHaveBeenCalledWith("status", { source: "5", job: "j1" }, true);
      expect(mainText()).not.toContain("were delivered");
      nav.mockRestore();
    }
  });

  test("the done screen reads the job, not JHE's FHIR store", async () => {
    global.fetch = jest.fn(() => jsonResponse(JOB));
    await window.upaDone({ job: "j1", source: "5" });
    const text = document.getElementById("pf_main").textContent;
    expect(text).toContain("Example Health");
    expect(text).toContain("5 records");
    expect(global.fetch.mock.calls[0][0]).toContain("uscdi-patient-access/jobs/j1");
  });
});

describe("following a pull on the status screen", () => {
  let hidden;

  beforeEach(() => {
    jest.useFakeTimers();
    hidden = false;
    Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
    window.history.replaceState({}, "", "/clients/uscdi-patient-access/?route=status&job=j1&source=5");
  });

  afterEach(() => {
    jest.useRealTimers();
    delete document.hidden;
  });

  function show(visible) {
    hidden = !visible;
    document.dispatchEvent(new Event("visibilitychange"));
  }

  function polls() {
    return global.fetch.mock.calls.filter((c) => String(c[0]).includes("uscdi-patient-access/jobs/j1")).length;
  }

  function tick(ms = window.UPA_POLL_MS) {
    return jest.advanceTimersByTimeAsync(ms);
  }

  // A refusal with words of the server's own, which the page must never show.
  function refusal(status) {
    return Promise.resolve({ ok: false, status: status, statusText: "S", json: () => Promise.resolve({ detail: "server words" }) });
  }

  function noAnswer() {
    return Promise.reject(new TypeError("server words"));
  }

  // fetch answering from a list, one per poll; the last answer repeats.
  function answering(...answers) {
    let i = 0;
    global.fetch = jest.fn(() => answers[Math.min(i++, answers.length - 1)]());
  }

  const running = () => jsonResponse(RUNNING);
  const overlay = () => document.getElementById("navLoadingOverlay").style.display;

  test("the route answers after the first poll, then polls at a fixed interval", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    expect(polls()).toBe(1);
    expect(mainText()).toContain("record types fetched");
    await tick(window.UPA_POLL_MS - 1);
    expect(polls()).toBe(1);
    await tick(1);
    expect(polls()).toBe(2);
    await tick(10 * window.UPA_POLL_MS);
    expect(polls()).toBe(12);
  });

  test("the polls after the first never touch the loading overlay, which is the next route's", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    window.pfShowLoading(); // another route is loading
    await tick(3 * window.UPA_POLL_MS);
    expect(overlay()).toBe("flex");
  });

  test("leaving the screen stops its polls", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    window.showFlowError("Elsewhere", "The patient went to another screen.");
    await tick(5 * window.UPA_POLL_MS);
    expect(polls()).toBe(1);
    expect(mainText()).toContain("Elsewhere");
  });

  test("an answer that arrives after the patient left is dropped", async () => {
    let answer;
    answering(running, () => new Promise((resolve) => (answer = resolve)));
    await window.upaStatus({ job: "j1", source: "5" });
    await tick();
    expect(polls()).toBe(2); // in flight
    window.showFlowError("Elsewhere", "The patient went to another screen.");
    window.pfShowLoading();
    answer({ ok: true, status: 200, json: () => Promise.resolve(FAILED) });
    await tick(3 * window.UPA_POLL_MS);
    expect(mainText()).toContain("Elsewhere");
    expect(mainText()).not.toContain("We couldn't send your records");
    expect(overlay()).toBe("flex");
    expect(polls()).toBe(2);
  });

  test("coming back to the status screen leaves one poller, not two", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    await window.upaStatus({ job: "j1", source: "5" }); // Back, then forward again: the screen is rendered anew
    expect(polls()).toBe(2);
    await tick(4 * window.UPA_POLL_MS);
    expect(polls()).toBe(6);
  });

  test("a hidden tab is not polled, and showing it again polls at once", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    show(false);
    await tick(20 * window.UPA_POLL_MS);
    expect(polls()).toBe(1);
    show(true);
    await tick(0);
    expect(polls()).toBe(2);
    await tick();
    expect(polls()).toBe(3);
  });

  test("a tab hidden and shown again within one interval keeps its pace", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    show(false);
    await tick(window.UPA_POLL_MS / 2);
    show(true);
    await tick(0);
    expect(polls()).toBe(1);
    await tick(window.UPA_POLL_MS / 2);
    expect(polls()).toBe(2);
  });

  test("a poll that fails is tried again, and the screen says it is reconnecting", async () => {
    answering(running, noAnswer, () => refusal(503), () => jsonResponse({ ...RUNNING, status: "delivering" }));
    await window.upaStatus({ job: "j1", source: "5" });
    await tick();
    expect(mainText()).toContain("Reconnecting…");
    await tick();
    expect(mainText()).toContain("Reconnecting…");
    expect(mainText()).not.toContain("server words");
    await tick();
    expect(mainText()).not.toContain("Reconnecting…");
    expect(mainText()).toContain("Delivering 5 records to your study…");
  });

  test("failed polls are counted in a row: an answer starts the count again", async () => {
    const almost = Array(window.UPA_POLL_FAILURES - 1).fill(noAnswer);
    answering(running, ...almost, running, ...almost, running);
    await window.upaStatus({ job: "j1", source: "5" });
    await tick(2 * window.UPA_POLL_FAILURES * window.UPA_POLL_MS);
    expect(mainText()).toContain("record types fetched");
    expect(mainText()).not.toContain("We can't check on your records right now");
  });

  test("polls that keep failing end the screen with fixed words and a way to check again", async () => {
    answering(running, noAnswer);
    await window.upaStatus({ job: "j1", source: "5" });
    await tick((window.UPA_POLL_FAILURES - 1) * window.UPA_POLL_MS);
    expect(mainText()).toContain("Reconnecting…");
    await tick();
    expect(mainText()).toContain("We can't check on your records right now");
    expect(mainText()).not.toContain("server words");
    expect(buttonLabels()).toContain("Check again");
    const asked = polls();
    await tick(5 * window.UPA_POLL_MS);
    expect(polls()).toBe(asked);
  });

  test("a dead token says the session has ended, at once and in the page's own words", async () => {
    answering(running, () => refusal(401));
    await window.upaStatus({ job: "j1", source: "5" });
    await tick();
    expect(mainText()).toContain("Your session has ended");
    expect(mainText()).not.toContain("server words");
    expect(buttonLabels()).not.toContain("Check again");
    await tick(5 * window.UPA_POLL_MS);
    expect(polls()).toBe(2);
  });

  test("a pull that is not there says so on the first poll", async () => {
    answering(() => refusal(404));
    await window.upaStatus({ job: "j1", source: "5" });
    expect(mainText()).toContain("We couldn't find that transfer");
    expect(mainText()).not.toContain("server words");
    await tick(5 * window.UPA_POLL_MS);
    expect(polls()).toBe(1);
  });

  test("which failed poll ends the screen, and with what", () => {
    const last = window.UPA_POLL_FAILURES;
    expect(window.upaPollStop(401, 1)).toBe("session_ended");
    expect(window.upaPollStop(404, 1)).toBe("job_not_found");
    expect(window.upaPollStop(403, 1)).toBe("status_unreachable");
    expect(window.upaPollStop(503, last - 1)).toBeNull();
    expect(window.upaPollStop(503, last)).toBe("status_unreachable");
    expect(window.upaPollStop(undefined, last - 1)).toBeNull();
    expect(window.upaPollStop(undefined, last)).toBe("status_unreachable");
    for (const reason of ["session_ended", "job_not_found", "status_unreachable", "still_sending"]) {
      expect(window.upaReasonCopy(reason)).toBe(window.UPA_REASON_COPY[reason]);
    }
  });

  test("after thirty minutes the screen stops following and says the records are still being sent", async () => {
    answering(running);
    await window.upaStatus({ job: "j1", source: "5" });
    await tick(window.UPA_POLL_LIMIT_MS - window.UPA_POLL_MS);
    expect(mainText()).toContain("record types fetched");
    await tick(window.UPA_POLL_MS);
    expect(mainText()).toContain("Your records are still being sent");
    expect(mainText()).toContain("open the link from your invitation email later");
    expect(buttonLabels()).toContain("Check again");
    const asked = polls();
    await tick(10 * window.UPA_POLL_MS);
    expect(polls()).toBe(asked);
  });

  test("a pull that finishes while being followed goes to the done screen", async () => {
    answering(running, running, () => jsonResponse(JOB));
    const nav = jest.spyOn(window, "pfNav").mockImplementation(() => Promise.resolve());
    await window.upaStatus({ job: "j1", source: "5" });
    await tick(2 * window.UPA_POLL_MS);
    expect(nav).toHaveBeenCalledWith("done", { source: "5", job: "j1" }, true);
    await tick(5 * window.UPA_POLL_MS);
    expect(polls()).toBe(3);
    nav.mockRestore();
  });

  test("the lines are written only when they change, so a screen reader is not told them again", async () => {
    answering(running, running, () => jsonResponse({ ...RUNNING, status: "delivering" }));
    await window.upaStatus({ job: "j1", source: "5" });
    const out = document.getElementById("out");
    const copy = document.querySelector("#pf_main .pf-import-card__copy");
    const [outNode, copyNode] = [out.firstChild, copy.firstChild];
    await tick();
    expect(out.firstChild).toBe(outNode); // the same text node: nothing was written
    expect(copy.firstChild).toBe(copyNode);
    await tick();
    expect(out.firstChild).toBe(outNode);
    expect(copy.firstChild).not.toBe(copyNode); // the progress line did change
  });
});

const CLINIC = { id: 90001, dataSource: 5, ehrBrandLocationName: "Example Clinic", label: "Example Health" };
const HOSPITAL = { id: 90002, dataSource: 5, ehrBrandLocationName: "Other Hospital", label: "Other" };

describe("hub and manage", () => {
  test("the hub card names one hospital and counts several", () => {
    const source = { id: 5, labels: ["Clinical records"] };
    expect(window.upaCardDesc(source, [CLINIC, { ...HOSPITAL, dataSource: 6 }])).toBe("Example Clinic · Clinical records");
    expect(window.upaCardDesc(source, [CLINIC, HOSPITAL])).toBe("2 healthcare organizations · Clinical records");
    expect(window.upaCardDesc(source, [])).toBe("Clinical records");
  });

  test("hospitals are grouped from the patient's sources, each with the status of its latest pull", () => {
    const older = { ...JOB, id: "j0", finishedAt: "2026-10-01T00:00:00Z", types: [{ label: "Labs", resourceType: "Observation", status: "ok", count: 1 }] };
    const third = { id: 90003, dataSource: 5, ehrBrandLocationName: "Third Clinic", label: "Third" };
    const fourth = { id: 90004, dataSource: 5, ehrBrandLocationName: "Fourth Clinic", label: "Fourth" };
    const jobs = [{ ...FAILED, fhirSourceId: 90002 }, { ...RUNNING, fhirSourceId: 90003 }, JOB, older, { ...JOB, fhirSourceId: 90002 }];
    const rows = window.upaHospitals([fourth, third, HOSPITAL, CLINIC, { ...CLINIC, id: 7, dataSource: 6 }], jobs, 5);
    expect(rows.map((r) => r.name)).toEqual(["Example Clinic", "Other Hospital", "Third Clinic", "Fourth Clinic"]);
    expect(rows[0].detail).toMatch(/^5 records sent on /); // the newest pull, not the older one
    expect(rows[0].receipt.total).toBe(5);
    // The latest pull failed: that is said, not the older one that was sent.
    expect(rows[1]).toMatchObject({ detail: "The last attempt didn't finish", receipt: null, retry: true });
    expect(rows[2]).toMatchObject({ detail: "Sending now", receipt: null, retry: false, progressJob: RUNNING.id });
    expect(rows[2].progress).toBe(window.upaProgressCopy(RUNNING));
    // No pull in the list (it holds the newest only): connected, with no claim about what was sent.
    expect(rows[3]).toMatchObject({ detail: "Connected", receipt: null, retry: false });
  });

  test("a failed pull with a repeat scheduled says it will be tried again, and offers no Connect again", () => {
    const retrying = { ...FAILED, failureKind: "retry_later", fhirSourceId: 90002 };
    const rows = window.upaHospitals([CLINIC, HOSPITAL], [retrying, JOB], 5);
    expect(rows[1]).toMatchObject({ retry: false, progress: null, progressJob: null });
    expect(rows[1].detail).toMatch(/tried again automatically/);
  });

  test("a pull that failed with a repeat scheduled is worded as taking longer, with no Connect again", () => {
    const copy = window.upaFailureCopy({ ...FAILED, failureKind: "retry_later", delivered: "none" });
    expect(copy.title).toBe("Sending is taking longer");
    expect(copy.retry).toBe(false);
  });

  test("manage lists every connected hospital and offers to connect another", async () => {
    const source = { id: 5, name: "USCDI Patient Access", icon: "bi-x", consented: [{}], consentedLabels: ["Clinical records"] };
    const spy = jest.spyOn(window, "pfSource").mockImplementation(() => Promise.resolve(source));
    global.fetch = jest.fn((url) =>
      String(url).includes("jobs")
        ? jsonResponse({ results: [{ ...FAILED, fhirSourceId: 90002 }, JOB] })
        : jsonResponse({ results: [CLINIC, HOSPITAL] })
    );
    await window.upaManage({ source: "5" });
    const text = document.getElementById("pf_main").textContent;
    expect(text).toContain("Example Clinic");
    expect(text).toContain("5 records sent");
    expect(text).toContain("Other Hospital");
    expect(text).toContain("The last attempt didn't finish");
    expect(text).not.toContain("were sent to your study"); // the lede claims nothing a failed pull would make untrue
    const again = [...document.querySelectorAll("#pf_main .pf-card .pf-btn")].map((b) => b.textContent.trim());
    expect(again).toEqual(["Connect again"]); // on the hospital whose last attempt failed, and only there
    expect(text).toContain("Connect another organization");
    expect(text).toContain("Stop sharing");
    expect(global.fetch.mock.calls.some((c) => String(c[0]).includes("uscdi-patient-access/jobs?source=5"))).toBe(true);
    spy.mockRestore();
  });

  test("the hub counts a data source's hospitals on its card", async () => {
    document.body.innerHTML += componentHtml(path.join(TEMPLATES, "common/patient_facing/components/hub.html"));
    window.pfRegisterPartials();
    const source = { id: 5, name: "USCDI Patient Access", icon: "bi-x", isConsented: true, labels: ["Clinical records"], studies: ["S"] };
    const sources = jest.spyOn(window, "pfSourcesNow").mockImplementation(() => Promise.resolve([source]));
    const fhir = jest.spyOn(window, "pfFhirSources").mockImplementation(() => Promise.resolve([CLINIC, HOSPITAL]));
    await window.upaHub();
    expect(document.getElementById("pf_main").textContent).toContain("2 healthcare organizations · Clinical records");
    sources.mockRestore();
    fhir.mockRestore();
  });
});

describe("signing out", () => {
  test("hub, done and manage carry one Sign out button", () => {
    document.getElementById("pf_main").innerHTML = "<p>hub</p>";
    window.upaAppendSignOut();
    window.upaAppendSignOut(); // once only
    expect(document.querySelectorAll("#pf_main .upa-sign-out button").length).toBe(1);
  });

  test("Sign out revokes the token on the server, forgets it, and says so", async () => {
    global.fetch = jest.fn(() => respond(204, null));
    document.getElementById("pf_main").innerHTML = "<p>hub</p>";
    window.upaAppendSignOut();
    document.querySelector("#pf_main .upa-sign-out button").click();
    await settle();
    const [url, options] = global.fetch.mock.calls[0];
    expect(url).toContain("/api/v1/uscdi-patient-access/sign-out");
    expect(options.method).toBe("POST");
    expect(options.headers.Authorization).toBe("Bearer tok");
    expect(window.getStoredToken()).toBeNull();
    expect(document.getElementById("pf_main").textContent).toContain("You're signed out");
  });

  test("a revoke that fails still signs out here", async () => {
    global.fetch = jest.fn(() => Promise.reject(new Error("offline")));
    await window.upaSignOut();
    expect(window.getStoredToken()).toBeNull();
    expect(document.getElementById("pf_main").textContent).toContain("You're signed out");
  });
});

describe("the checklist", () => {
  test("Continue is disabled while nothing is ticked", async () => {
    await connectStep();
    window.upaAfterHospital({ id: 9, skipTypeChecklist: false, supportedScopes: "patient/Observation.read" });
    const button = document.getElementById("scope-picker-continue");
    expect(button.disabled).toBe(false);
    const box = document.querySelector("#scope-picker-list input[name=scopes]");
    box.checked = false;
    box.dispatchEvent(new Event("change", { bubbles: true }));
    expect(button.disabled).toBe(true);
  });

  test("a vendor whose own screen asks says where the patient is going", async () => {
    await connectStep();
    window.upaAfterHospital({ id: 9, skipTypeChecklist: true, brandName: "Epic Health", supportedScopes: "" });
    expect(document.getElementById("launch-status").textContent).toContain("Epic Health");
  });
});

describe("back from the EHR", () => {
  test("a page restored from the back-forward cache drops the overlay and restarts the connect step", async () => {
    await connectStep();
    window.history.replaceState({}, "", "/clients/uscdi-patient-access/?route=connect&source=5");
    window.pfShowLoading();
    const retry = jest.spyOn(window, "pfRetry").mockImplementation(() => {});
    const restored = new Event("pageshow");
    Object.defineProperty(restored, "persisted", { value: true });
    window.dispatchEvent(restored);
    expect(document.getElementById("navLoadingOverlay").style.display).toBe("none");
    expect(retry).toHaveBeenCalledTimes(1);
    retry.mockRestore();
  });

  test("an ordinary page load is left alone", () => {
    window.history.replaceState({}, "", "/clients/uscdi-patient-access/?route=connect&source=5");
    window.pfShowLoading();
    const retry = jest.spyOn(window, "pfRetry").mockImplementation(() => {});
    window.dispatchEvent(new Event("pageshow"));
    expect(document.getElementById("navLoadingOverlay").style.display).toBe("flex");
    expect(retry).not.toHaveBeenCalled();
    retry.mockRestore();
  });
});

// Every reason the server sends (Reason in core/views/uscdi_patient_access.py).
const SERVER_REASONS = [
  "unknown_selection",
  "not_configured",
  "sign_in_unavailable",
  "attempt_invalid",
  "declined",
  "no_code",
  "service_fault",
  "not_available",
  "no_backend",
  "wrong_client",
  "not_a_patient",
  "invalid_request",
  "source_unavailable",
  "consent_required",
  "no_types",
  "browser_mismatch",
  "consent_withdrawn",
  "identifier_conflict",
];

function buttonLabels() {
  return [...document.querySelectorAll("#pf_main .pf-actions .pf-btn")].map((b) => b.textContent.trim());
}

describe("the error screen", () => {
  test("every reason the server sends has its own copy", () => {
    for (const reason of SERVER_REASONS) {
      expect(window.upaReasonCopy(reason)).toBe(window.UPA_REASON_COPY[reason]);
      expect(window.upaReasonCopy(reason).title).toBeTruthy();
    }
  });

  test("an unknown reason gets the generic copy, inherited names included", () => {
    for (const reason of ["new_reason", "constructor", "__proto__", undefined]) {
      expect(window.upaReasonCopy(reason).title).toBe("Something went wrong");
    }
  });

  test("only the reason is read: a title or message in the URL is never shown", () => {
    window.upaError({ reason: "declined", title: "Call 555-0100", message: "Their words" });
    const text = document.getElementById("pf_main").textContent;
    expect(text).toContain("Nothing was shared");
    expect(text).not.toContain("555-0100");
    expect(text).not.toContain("Their words");
  });

  test("nor in the tab title, which the shell would take from a URL title", async () => {
    await window.pfNav("error", { reason: "declined", title: "Call 555-0100" });
    expect(document.title).toBe("T - Nothing was shared");
  });

  test("a reason where retrying cannot help offers only Back", () => {
    for (const reason of ["identifier_conflict", "not_configured", "no_backend"]) {
      window.upaError({ reason: reason });
      expect(buttonLabels()).toEqual(["Back"]);
    }
  });

  test("other reasons keep their retry", () => {
    window.upaError({ reason: "declined" });
    expect(buttonLabels().length).toBe(2);
  });
});

describe("the page's start", () => {
  function at(search) {
    window.history.replaceState({}, "", `/clients/uscdi-patient-access/${search}`);
  }

  test("with the pull off, the page says so", () => {
    global.PATIENT_FACING_CONFIG.available = false;
    at("?route=hub");
    window.upaStart();
    expect(document.getElementById("pf_main").textContent).toContain("Not available");
  });

  test("an error the server redirected to shows in a tab without the token", () => {
    sessionStorage.clear();
    at("?route=error&reason=browser_mismatch");
    window.upaStart();
    const text = document.getElementById("pf_main").textContent;
    expect(text).toContain("Please connect from the same browser");
    expect(text).not.toContain("Your session has ended");
  });

  test("the status route in a tab without the token says the records are being sent", async () => {
    sessionStorage.clear();
    at("?route=status&job=j1&source=5");
    await window.upaStart();
    const text = document.getElementById("pf_main").textContent;
    expect(text).toContain("Your records are being sent to your study");
    expect(text).not.toContain("Your session has ended");
    expect(global.fetch).not.toHaveBeenCalled();
  });

  test("anywhere else, a tab without the token gets the shell's gate", async () => {
    sessionStorage.clear();
    at("?route=hub");
    await window.upaStart();
    expect(document.getElementById("pf_main").textContent).toContain("Your session has ended");
  });

  test("with the token, the shell runs the route", async () => {
    at("?route=hub");
    const hub = window.PF_ROUTES.hub;
    window.PF_ROUTES.hub = jest.fn();
    await window.upaStart();
    expect(window.PF_ROUTES.hub).toHaveBeenCalled();
    window.PF_ROUTES.hub = hub;
  });
});
