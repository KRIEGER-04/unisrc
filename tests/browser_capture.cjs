const { chromium } = require("playwright");
(async () => {
  const browser = await chromium.launch({executablePath:process.env.CAPTURE_TEST_CHROMIUM, headless:true});
  try {
    const page=await browser.newPage();
    await page.goto(process.env.CAPTURE_URL+"/capture");
    await page.getByLabel("Access token").fill(process.env.CAPTURE_TOKEN);
    await page.getByRole("button",{name:"Connect"}).click();
    await page.locator("#content").fill("A browser-submitted synthetic reference");
    await page.getByRole("button",{name:"Submit"}).click();
    await page.getByText(/^Receipt [a-f0-9-]{36}$/).waitFor();
    await page.getByRole("button",{name:/^Review /}).first().click();
    await page.getByText("A browser-submitted synthetic reference",{exact:true}).waitFor();
    await page.getByRole("button",{name:"Approve for reference library"}).click();
    await page.locator("#results").filter({hasText:"queued"}).waitFor();
    await page.locator("#handling").selectOption("stage");
    await page.locator("#confidence").selectOption("low");
    await page.locator("#content").fill("A staged browser input");
    await page.getByRole("button",{name:"Submit"}).click();
    await page.getByRole("button",{name:/^Review staged /}).first().click();
    await page.getByText("A staged browser input",{exact:true}).waitFor();
    const reason = "<script>private_marker()</script>\nA second line";
    const staged = await page.request.post(process.env.CAPTURE_URL+"/api/v2/captures", {
      headers:{Authorization:"Bearer "+process.env.CAPTURE_TOKEN},
      data:{schema_version:2,capture_id:"dashboard-review",requested_destination:"health.reference",source_channel:"fixture",
            sensitivity:"public",context:{user_note:reason},items:[{item_id:"note",text:"Review display fixture",handling_intent:"stage"}]}
    });
    if (staged.status() !== 202) throw Error("Could not stage review fixture");
    const reasonItem = (await staged.json()).items[0].item_id;
    const action=page.waitForResponse(r=>r.url().endsWith("/actions") && r.status()===200);
    await page.getByRole("button",{name:"Promote",exact:true}).click();
    await action;
    await page.reload();
    await page.locator("#results").filter({hasText:"needs_review"}).waitFor();
    await page.reload();
    await page.getByRole("button",{name:"Review staged "+reasonItem,exact:true}).click();
    if (await page.locator("#review pre").last().textContent() !== reason) throw Error("Reason lost plain-text formatting");
    if (await page.locator("#review script").count()) throw Error("Reason interpreted as markup");
    await page.getByRole("button",{name:"Connectors",exact:true}).click();
    await page.getByRole("button",{name:"Add connector"}).click();
    await page.getByLabel("Instance ID").fill("browser-fixture");
    await page.getByLabel("Label",{exact:true}).fill("Browser fixture");
    await page.getByLabel("endpoint",{exact:true}).fill("https://example.org/feed");
    await page.getByLabel("Initial collection").selectOption("available");
    await page.getByRole("button",{name:"Save connector"}).click();
    await page.getByText("Browser fixture · rss",{exact:true}).waitFor();
    await page.getByRole("button",{name:"pause",exact:true}).click();
    await page.getByRole("button",{name:"resume",exact:true}).waitFor();
    await page.getByRole("button",{name:"Save history",exact:true}).click();
    await page.getByText("No matching saved sources.").waitFor();
    await page.getByRole("button",{name:"Sign out"}).click();
    await page.getByLabel("Access token").waitFor();
  } finally { await browser.close(); }
})().catch(error => {console.error("Capture UI did not complete the review flow", error); process.exitCode=1;});
