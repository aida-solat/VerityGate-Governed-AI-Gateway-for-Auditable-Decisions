import { Page, expect, test } from "@playwright/test";

const QUESTION = "Which applicants must be escalated to a senior underwriter?";

async function signIn(page: Page, subject: string) {
  await page.context().clearCookies();
  await page.goto("/");
  await page.getByRole("button", { name: new RegExp(`^${subject}`) }).click();
  await expect(page.getByRole("button", { name: "Switch person" })).toBeVisible();
}

/** A call past the interface, through the same session and origin check. */
const api = (page: Page, method: string, path: string, body?: unknown) =>
  page.evaluate(async ([m, p, b]) => {
    const r = await fetch(`/api${p}`, {
      method: m as string, headers: { "Content-Type": "application/json" },
      body: b === undefined ? undefined : JSON.stringify(b),
    });
    return { status: r.status, text: await r.text() };
  }, [method, path, body] as const);

async function ask(page: Page, domain: string, risk: string) {
  for (const [label, value] of [["Risk level", risk], ["Domain", domain]]) {
    await page.getByLabel(label).click();
    await page.getByRole("option", { name: value, exact: true }).click();
  }
  await page.getByLabel("Prompt").fill(QUESTION);
  const answer = page.waitForResponse((r) => r.url().endsWith("/ai/complete"));
  await page.getByRole("button", { name: "Run governed completion" }).click();
  return (await answer).json();
}

test.describe("evidence", () => {
  // A document of this run, like policy-090: restricted, and for one group.
  const id = `e2e-${Date.now()}`;
  const secret = `Zephyr clause ${id}: the board may approve up to nine million.`;
  const row = (page: Page) => page.getByTestId(`evidence-${id}`);

  test("a new document needs a classification, and shows it", async ({ page }) => {
    await signIn(page, "adam");
    await page.getByLabel("Document ID").fill(id);
    await page.getByLabel("Title").fill("Zephyr clause");
    await page.getByLabel("Source").fill("board_minutes");
    await page.getByLabel("Text or Markdown").fill(secret);
    await page.getByLabel("Domain").selectOption("underwriting");
    const publish = page.getByRole("button", { name: "Publish", exact: true });
    await expect(publish).toBeDisabled();
    await page.getByLabel("Classification").selectOption("restricted");
    await page.getByLabel(/^Groups/).fill("credit-risk");
    await publish.click();
    await expect(row(page)).toContainText("restricted");
    await expect(row(page)).toContainText("group credit-risk");
  });

  test("a revision keeps classification and group", async ({ page }) => {
    await signIn(page, "adam");
    await row(page).getByRole("button", { name: "Revise" }).click();
    await expect(page.getByLabel("Classification")).toHaveValue("2");
    await expect(page.getByLabel(/^Groups/)).toHaveValue("credit-risk");
    await expect(page.getByLabel(/^Groups/)).toBeDisabled();
    await expect(page.getByLabel("Domain")).toBeDisabled();
    for (const lower of ["public", "internal"]) {
      await expect(page.getByLabel("Classification").getByRole("option", { name: lower })).toBeDisabled();
    }
    await page.getByLabel("Text or Markdown").fill(`${secret} Corrected.`);
    await page.getByRole("button", { name: "Publish revision" }).click();
    await expect(row(page)).toContainText("rev 2");
    await expect(row(page)).toContainText("restricted");
    await expect(row(page)).toContainText("group credit-risk");

    await signIn(page, "olivia");
    for (const domain of ["underwriting", "default"]) {
      const r = await api(page, "POST", "/ai/complete",
        { prompt: `What does the zephyr clause ${id} say about the board?`, domain });
      expect(r.status).toBe(200);
      expect(r.text).not.toContain("nine million");
    }
  });

  test("calls past the form cannot declassify it either", async ({ page }) => {
    await signIn(page, "adam");
    const body = { title: "Zephyr clause", source: "board_minutes", text: `${secret} Third.` };
    // What the form sent before: a domain, but neither classification nor groups.
    const silent = await api(page, "PUT", `/evidence/${id}`, { ...body, domain: "underwriting" });
    expect(JSON.parse(silent.text)).toMatchObject({ classification: 2, groups: ["credit-risk"] });
    for (const change of [{ classification: 1 }, { groups: [] }, { domain: "logistics" }]) {
      const r = await api(page, "PUT", `/evidence/${id}`, { ...body, ...change });
      expect(r.status).toBe(409);
      expect(r.text).toContain("protection_reduced");
    }
  });

  test("withdrawing asks first and explains the consequences", async ({ page }) => {
    await signIn(page, "adam");
    const deletions: string[] = [];
    page.on("request", (r) => { if (r.method() === "DELETE") deletions.push(r.url()); });
    const open = () => row(page).getByRole("button", { name: "Withdraw" }).click();
    const dialog = page.getByRole("dialog");

    await open();
    for (const part of ["Searches", "Citations", "Pending reviews", "Cached answers"]) {
      await expect(dialog).toContainText(part);
    }
    // Enter right after opening must not withdraw anything.
    await expect(dialog.getByRole("button", { name: "Keep it" })).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(dialog).toBeHidden();
    await open();
    await page.keyboard.press("Escape");
    await expect(dialog).toBeHidden();
    expect(deletions).toEqual([]);

    await open();
    await dialog.getByRole("button", { name: "Withdraw" }).click();
    await expect(row(page)).toContainText("withdrawn");
    expect(deletions).toHaveLength(1);
    // The dialog is no protection: the API refuses others by itself.
    await signIn(page, "olivia");
    expect((await api(page, "DELETE", "/evidence/policy-001")).status).toBe(403);
  });
});

test("the general domain is held to the rules of every other domain", async ({ page }) => {
  await signIn(page, "olivia");
  const answer = await ask(page, "default", "high");
  expect(answer.status).toBe("needs_review");
  expect(answer.output).not.toContain("620");
  await expect(page.getByText("policy requires a person", { exact: true })).toBeVisible();
  await expect(page.getByText(/policy default \+ logistics \+ underwriting @/)).toBeVisible();
});

test("a question for another domain is held to that domain's rules", async ({ page }) => {
  await signIn(page, "olivia");
  const answer = await ask(page, "logistics", "high");
  expect(answer.status).toBe("needs_review");
  await expect(page.getByText(/policy logistics \+ underwriting @/)).toBeVisible();
});

test("reviewers and auditors can read a note, the requester cannot", async ({ page }) => {
  const note = `Below the limit, checked in run ${Date.now()}.`;
  await signIn(page, "olivia");
  const { decision_id } = await ask(page, "underwriting", "high");

  await signIn(page, "ravi");
  await page.getByTestId(`waiting-${decision_id}`).getByRole("button", { name: "Open" }).click();
  await expect(page.getByRole("dialog")).toContainText(decision_id.slice(0, 12));
  await page.getByLabel("Note (optional)").fill(note);
  await page.getByRole("button", { name: "Approve" }).click();
  await expect(page.getByRole("dialog")).toBeHidden();
  await page.getByTestId(`decided-${decision_id}`).getByRole("button").click();
  await expect(page.getByText(note)).toBeVisible();

  await signIn(page, "ana");
  await page.getByRole("button").filter({ hasText: "olivia" }).filter({ hasText: "high risk" })
    .first().click();
  await expect(page.getByText(note)).toBeHidden(); // only on request, because it is recorded
  await page.getByRole("button", { name: "Show reviewer's note" }).click();
  await expect(page.getByText(note)).toBeVisible();

  await signIn(page, "olivia");
  expect((await api(page, "POST", `/review/${decision_id}/note`)).status).toBe(403);
  const outcome = await api(page, "GET", `/decisions/${decision_id}`);
  expect(outcome.status).toBe(200);
  expect(outcome.text).not.toContain(note);
});

test("an erased answer is called erased", async ({ page }) => {
  await signIn(page, "olivia");
  await ask(page, "underwriting", "low");
  // Only an operator can erase, on the server. Here the API's answer is replaced.
  await page.route(/\/api\/decisions\/[0-9a-f]+$/, async (route) => {
    const body = await (await route.fetch()).json();
    await route.fulfill({ json: { ...body, output: null, erased: true } });
  });
  await page.getByRole("button", { name: "Show outcome" }).first().click();
  await expect(page.getByText("The text of this decision was erased.")).toBeVisible();
});
