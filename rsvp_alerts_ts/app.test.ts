// Run with: npm test
// AWS clients are replaced with fakes, so nothing is sent.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { beforeEach, mock, test } from "node:test";
import { format } from "node:util";
import { DynamoDBClient } from "@aws-sdk/client-dynamodb";
import { S3Client } from "@aws-sdk/client-s3";
import { SESv2Client } from "@aws-sdk/client-sesv2";
import { SQSClient } from "@aws-sdk/client-sqs";
import { lambdaHandler } from "./app";

// Use the digest's own filter, so these tests follow any change to it
const digestSource = readFileSync(join(__dirname, "../ops_digest/app.py"), "utf8");
const digestFilter = new RegExp(digestSource.match(/@message like \/\(\?i\)(.+?)\//)![1], "i");

type Rsvp = { event_id: string; user_id: string };

const files: Record<string, string> = {
  "events.json": JSON.stringify([
    { event_id: "event-1", game: "Test Game", date: "2030-01-01T18:00:00-07:00", host: "host-1" },
  ]),
  "players_groups.json": JSON.stringify({
    Users: Object.fromEntries(
      ["host-1", "player-1", "player-2"].map((id) => [
        id,
        { groups: [], attrib: { given_name: id, email: `${id}@example.com`, phone_number: "+15555550123" } },
      ])
    ),
    Groups: {},
  }),
  "email_alert_preferences.json": JSON.stringify({
    rsvp_all_debug: [],
    rsvp_all: ["player-1", "player-2"],
    rsvp_hosted: ["host-1"],
  }),
  "template.html": "<html><body>{{Title}}{{Preheader}}{{Body}}{{Footer}}</body></html>",
};

let logs: string[];
let sentTo: string[];
let htmlBodies: string[];
let textBodies: string[];
let databaseError: Error | undefined;
let rejectedAddress: string | undefined;

// Lines the digest would report. Lambda puts the log level at the start of each line.
const digest = () => logs.filter((line) => digestFilter.test(line));

function run(rsvps: Rsvp[], handler = lambdaHandler) {
  const Messages = rsvps.map((rsvp) => ({
    ReceiptHandle: "handle",
    Body: JSON.stringify({
      log_type: "rsvp",
      auth_type: "self",
      auth_sub: rsvp.user_id,
      action: "add",
      rsvp: "attending",
      date: "2030-01-01T18:00:00-07:00",
      timestamp: "2029-12-01T12:00:00+00:00",
      ...rsvp,
    }),
  }));
  mock.method(SQSClient.prototype, "send", async () => ({ Messages }));
  return handler({} as Parameters<typeof lambdaHandler>[0]);
}

function useFiles(contents: Record<string, string>) {
  mock.method(S3Client.prototype, "send", async (command: any) => ({
    Body: { transformToString: async () => contents[command.input.Key] },
  }));
}

beforeEach(() => {
  mock.restoreAll();
  logs = [];
  sentTo = [];
  htmlBodies = [];
  textBodies = [];
  databaseError = undefined;
  rejectedAddress = undefined;
  for (const [method, level] of [["log", "INFO"], ["warn", "WARN"], ["error", "ERROR"]] as const) {
    mock.method(console, method, (...args: unknown[]) => logs.push(`${level}\t${format(...args)}`));
  }
  useFiles(files);
  // No event is found in the database
  mock.method(DynamoDBClient.prototype, "send", async () => {
    if (databaseError) throw databaseError;
    return {};
  });
  mock.method(SESv2Client.prototype, "send", async (command: any) => {
    const [address] = command.input.Destination.ToAddresses;
    if (address === rejectedAddress) throw new Error("test rejection");
    sentTo.push(address);
    htmlBodies.push(command.input.Content.Simple.Body.Html.Data);
    textBodies.push(command.input.Content.Simple.Body.Text.Data);
    return {};
  });
});

test("sends every alert and reports nothing", async () => {
  const response = await run([{ event_id: "event-1", user_id: "player-1" }]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-1@example.com", "player-2@example.com"]);
  assert.deepEqual(digest(), []);
});

test("reports a failed email and still sends the others", async () => {
  rejectedAddress = "player-1@example.com";
  const response = await run([{ event_id: "event-1", user_id: "player-1" }]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-2@example.com"]);
  const failures = digest().filter((line) => line.startsWith("ERROR\tFailed to send RSVP alert email"));
  assert.equal(failures.length, 1);
  assert.match(failures[0], /test rejection/);
});

test("a deleted event does not stop alerts for other events", async () => {
  const response = await run([
    { event_id: "deleted-event", user_id: "player-1" },
    { event_id: "event-1", user_id: "player-1" },
  ]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-1@example.com", "player-2@example.com"]);
  assert.deepEqual(digest(), []);
});

test("sends nothing when every event was deleted", async () => {
  useFiles({ ...files, "email_alert_preferences.json": JSON.stringify({ rsvp_all_debug: ["host-1"], rsvp_all: ["host-1"], rsvp_hosted: [] }) });
  const response = await run([{ event_id: "deleted-event", user_id: "player-1" }]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo, []);
  assert.deepEqual(digest(), []);
});

test("an event that cannot be read is reported, and other events still send", async () => {
  databaseError = new Error("test database failure");
  const response = await run([
    { event_id: "private-event", user_id: "player-1" },
    { event_id: "event-1", user_id: "player-1" },
  ]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-1@example.com", "player-2@example.com"]);
  assert.ok(digest().some((line) => line.includes("test database failure")));
});

test("does not log email addresses or phone numbers", async () => {
  await run([{ event_id: "event-1", user_id: "player-1" }]);
  assert.deepEqual(logs.filter((line) => /example\.com|5555550123/.test(line)), []);
});

test("an RSVP from a removed player does not stop the other alerts", async () => {
  const response = await run([
    { event_id: "event-1", user_id: "removed-player" },
    { event_id: "event-1", user_id: "player-1" },
  ]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-1@example.com", "player-2@example.com"]);
  assert.match(textBodies[0], /A former player/);
  assert.match(textBodies[0], /player-1/);
  assert.deepEqual(digest(), []);
});

test("a removed subscriber is reported, and everyone else still gets alerts", async () => {
  useFiles({ ...files, "email_alert_preferences.json": JSON.stringify({ rsvp_all_debug: [], rsvp_all: ["removed-player", "player-2"], rsvp_hosted: ["host-1"] }) });
  const response = await run([{ event_id: "event-1", user_id: "player-1" }]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-2@example.com"]);
  assert.equal(digest().filter((line) => line.startsWith("ERROR\tFailed to send RSVP alert email")).length, 1);
});

test("an S3 file that cannot be read is reported with the reason", async () => {
  mock.method(S3Client.prototype, "send", async (command: any) => {
    if (command.input.Key === "template.html") throw new Error("test access denied");
    return { Body: { transformToString: async () => files[command.input.Key] } };
  });
  await run([{ event_id: "event-1", user_id: "player-1" }]);
  assert.ok(digest().some((line) => line.includes("Failed to read S3 file [3]") && line.includes("test access denied")));
});

test("names cannot add formatting or links to an email", async () => {
  const name = `<a href="https://bad.example">Al</a> & 'Bo' $& $1`;
  const escaped = "&lt;a href=&quot;https://bad.example&quot;&gt;Al&lt;/a&gt; &amp; &#39;Bo&#39; $&amp; $1";
  const players = JSON.parse(files["players_groups.json"]);
  players.Users["player-1"].attrib.given_name = name;
  useFiles({
    ...files,
    "events.json": JSON.stringify([
      { event_id: "event-1", game: `${name} game`, date: "2030-01-01T18:00:00-07:00", host: "host-1" },
    ]),
    "players_groups.json": JSON.stringify(players),
    "email_alert_preferences.json": JSON.stringify({ rsvp_all_debug: ["host-1"], rsvp_all: [], rsvp_hosted: [] }),
  });
  const response = await run([{ event_id: "event-1", user_id: "player-1" }]);
  assert.equal(response.statusCode, 200);
  assert.equal(htmlBodies.length, 1);
  // inline-css may write the same characters in another form, so compare them decoded once
  const decode = (html: string) =>
    html.replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&quot;", '"').replaceAll(/&#(39|x27);|&apos;/g, "'").replaceAll("&amp;", "&");
  assert.ok(!htmlBodies[0].includes('<a href="https://bad.example"'), htmlBodies[0]);
  // The game and the player each appear in the detailed list and in the summary
  assert.equal(decode(htmlBodies[0]).split(decode(escaped)).length - 1, 4, htmlBodies[0]);
  // The plain text version has no HTML to escape
  assert.ok(textBodies[0].includes("<a href="), textBodies[0]);
  assert.ok(textBodies[0].includes("</a> & 'Bo' $& $1"), textBodies[0]);
});

for (const [mode, site] of [
  ["sandbox", "sandbox-events.dissonantconcord.com"],
  ["dev", "eventsdev.dissonantconcord.com"],
  ["prod", "events.cubesandcardboard.net"],
]) {
  test(`links to the ${mode} site`, async () => {
    const before = process.env.MODE;
    try {
      // app.ts reads MODE when it loads, so load it again for each environment
      process.env.MODE = mode;
      delete require.cache[require.resolve("./app")];
      await run([{ event_id: "event-1", user_id: "player-1" }], require("./app").lambdaHandler);
    } finally {
      if (before === undefined) delete process.env.MODE;
      else process.env.MODE = before;
    }
    assert.equal(htmlBodies.length, 3);
    for (const html of htmlBodies) assert.ok(html.includes(`href="https://${site}"`), html);
    for (const text of textBodies) assert.ok(text.includes(`(https://${site})`), text);
  });
}
