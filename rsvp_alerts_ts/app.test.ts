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
        { groups: [], attrib: { given_name: id, email: `${id}@example.com` } },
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
let rejectedAddress: string | undefined;

// Lines the digest would report. Lambda puts the log level at the start of each line.
const digest = () => logs.filter((line) => digestFilter.test(line));

function run(rsvps: Rsvp[]) {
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
  return lambdaHandler({} as Parameters<typeof lambdaHandler>[0]);
}

beforeEach(() => {
  mock.restoreAll();
  logs = [];
  sentTo = [];
  rejectedAddress = undefined;
  for (const [method, level] of [["log", "INFO"], ["warn", "WARN"], ["error", "ERROR"]] as const) {
    mock.method(console, method, (...args: unknown[]) => logs.push(`${level}\t${format(...args)}`));
  }
  mock.method(S3Client.prototype, "send", async (command: any) => ({
    Body: { transformToString: async () => files[command.input.Key] },
  }));
  // No event is found in the database
  mock.method(DynamoDBClient.prototype, "send", async () => ({}));
  mock.method(SESv2Client.prototype, "send", async (command: any) => {
    const [address] = command.input.Destination.ToAddresses;
    if (address === rejectedAddress) throw new Error("test rejection");
    sentTo.push(address);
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

// Known bug: the run fails and none of the alerts are sent. Remove "todo" when it is fixed.
test("a deleted event does not stop alerts for other events", { todo: true }, async () => {
  const response = await run([
    { event_id: "deleted-event", user_id: "player-1" },
    { event_id: "event-1", user_id: "player-1" },
  ]);
  assert.equal(response.statusCode, 200);
  assert.deepEqual(sentTo.sort(), ["host-1@example.com", "player-1@example.com", "player-2@example.com"]);
  assert.deepEqual(digest(), []);
});
