import { expect, test, type Request } from "@playwright/test";
import { installApiMocks } from "./helpers";

const STUB = `(function(){function e(n,a){try{fetch("/openpanel-api/track",{method:"POST",headers:{"content-type":"application/json"},body:JSON.stringify({name:n,args:a}),keepalive:true});}catch(_){}}var q=(window.op&&window.op.q)||[];window.op=function(){var a=[].slice.call(arguments);e(a[0],a.slice(1));};q.forEach(function(c){e(c[0],c.slice(1));if(c[0]==="init")e("screen_view",[{__path:location.pathname,__title:document.title}]);});})();`;

test.describe("FE telemetry + analytics emission (#1169)", () => {
  test("emits a browser OTel span as an OTLP POST to the /v1/traces endpoint and dispatches an OpenPanel event via window.op", async ({
    page,
  }) => {
    const otlp: Request[] = [],
      op: Request[] = [];
    await page.route("**/v1/traces", async (r) => {
      if (r.request().method() === "POST") otlp.push(r.request());
      await r.fulfill({
        status: 200,
        contentType: "application/json",
        body: "{}",
      });
    });
    await page.route("**/openpanel-op1.js**", (r) =>
      r.fulfill({ status: 200, contentType: "text/javascript", body: STUB }),
    );
    await page.route("**/openpanel-api/**", async (r) => {
      if (r.request().method() === "POST") op.push(r.request());
      await r.fulfill({
        status: 202,
        contentType: "application/json",
        body: "{}",
      });
    });
    await installApiMocks(page, "t", {
      "/api/workflow/status": {
        primary_state: "ready",
        next_action: {
          type: "upload",
          count: 0,
          href: "/upload",
          label: "Upload statements",
          summary: "Ready",
        },
        report_readiness: {
          state: "ready",
          blocking_count: 0,
          href: "/reports/package",
        },
        event_counts: { unread: 0, action_required: 0, blocked: 0 },
        active_session: null,
      },
      "/api/statements": { items: [], total: 0 },
    });
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await expect
      .poll(() =>
        page.evaluate(() => typeof (window as unknown as { op?: unknown }).op),
      )
      .toBe("function");
    await expect.poll(() => op.length, { timeout: 15_000 }).toBeGreaterThan(0);
    await page.evaluate(() => {
      void fetch("/api/workflow/status").catch(() => {});
      void fetch("/api/statements").catch(() => {});
    });
    await expect
      .poll(() => otlp.length, { timeout: 20_000 })
      .toBeGreaterThan(0);
    expect(new URL(otlp[0].url()).pathname).toBe("/v1/traces");
    expect(otlp[0].method()).toBe("POST");
    expect(otlp[0].postData() ?? otlp[0].postDataBuffer()).toBeTruthy();
  });
});
