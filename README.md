# Install Dependencies

AWS SAM CLI

```
brew install aws-sam-cli
```

<!-- ## push swagger.yaml to s3 bucket

```
aws s3 cp swagger.yaml s3://cp-sam-deploy-east1/
``` -->

Install esbuild in the root of the project folder

```
npm install
```

<!-- ## sam package -->

<!-- ```
sam package --template-file template.yaml --output-template-file output.yaml --s3-bucket cp-sam-deploy-east1
``` -->

# Deploy

Environment-specific parameters (dev vs prod) are defined in samconfig.yaml and passed to the SAM template for deployment. Use the "--config-env" prameter to specify dev vs prod during build/deploy

<!-- sam deploy --template-file output.yaml --stack-name GameKnightsEventsAPI --capabilities CAPABILITY_IAM --region us-east-1 -->

<!-- ```
sam build

sam deploy --template-file template.yaml --stack-name GameKnightsEventsAPI --capabilities CAPABILITY_IAM --region us-east-1 --s3-bucket cp-sam-deploy-east1 \
--confirm-changeset

sam delete --stack-name GameKnightsEventsAPI --region us-east-1
``` -->

<!-- sam build && sam deploy -->

## Sandbox

```
aws s3 cp ./rsvp_alerts_ts/template.html s3://sandbox-cubes-and-cardboard-backend
sam build --config-env sandbox && sam deploy --config-env sandbox && date
```

## Dev

```
aws s3 cp ./rsvp_alerts_ts/template.html s3://dev-cubes-and-cardboard-backend && \
sam build --config-env dev && sam deploy --config-env dev && date
```

## Prod

**First, `swagger.yaml` must be fully enforced and tested.** Deploy the same commit to sandbox, then run the three checks below. Do not deploy to prod if any of them fails. See "Request enforcement" in `api.md` in the architecture repo.

```
python -m pytest tests/unit/test_swagger.py
python tests/deployed/check_enforcement.py sandbox
```

Then, in `CubesAndCardboardReact`, run the signed-in browser tests against sandbox:

```
npm run e2e
```

Then deploy:

```
aws s3 cp ./rsvp_alerts_ts/template.html s3://prod-cubes-and-cardboard-backend && \
sam build --config-env prod && sam deploy --config-env prod && date
```

```
--confirm-changeset
```

# Log retention

`scripts/set_log_retention.py` sets how long CloudWatch keeps each log group, including the CDK ones. Deploys do not set this, so run it after adding a function.

**A limit permanently deletes older logs.** Run the preview first:

```
python scripts/set_log_retention.py
python scripts/set_log_retention.py --apply
```

# BGG rankings

Game search reads `bgg_ranks/boardgames_ranks.csv` in each environment's backend bucket. `BggRanksRefresh` downloads a new one from BGG, and saves it only if it passes the checks in `bgg_ranks/validate.py`. Searches pick it up within an hour.

| Environment | Runs (Mountain Time) | Updates |
|---|---|---|
| sandbox | Mondays, 9:00 | every week |
| dev | Mondays, 9:30 | every week |
| prod | second Thursday of the month, 9:00 | every month |

If a run fails, search keeps the last good file and the noon ops digest reports it. In prod, an alarm also sends an email right away: fix the cause, then run it by hand, or it waits until the next month. The digest also reports a file that is too old, in case the refresh never ran.

Update now:

```
aws lambda invoke --region us-east-1 --function-name BggRanksRefresh_sandbox /dev/stdout
```

Go back to an earlier file (old versions are kept for 30 days):

```
aws s3api list-object-versions --bucket prod-cubes-and-cardboard-backend --prefix bgg_ranks/ \
  --query 'Versions[].[VersionId,LastModified,Size]' --output table
aws s3api copy-object --bucket prod-cubes-and-cardboard-backend --key bgg_ranks/boardgames_ranks.csv \
  --copy-source "prod-cubes-and-cardboard-backend/bgg_ranks/boardgames_ranks.csv?versionId=VERSION_ID"
```

The copy in `bgg_search/` is only a fallback for when S3 cannot be read. Using it logs a warning.

# Changing the API contract

Every route in `swagger.yaml` must be fully enforced. When you add or change one:

- Describe a JSON body with `requestBody`, and set `additionalProperties: false` on every object, including nested ones. A list must be a named schema under `components`, because API Gateway silently ignores one described inline.
- Add a rule for each query parameter to `QUERY_RULES` in `manage_events/app.py`. API Gateway only checks that required ones are present.
- Run the three checks listed under Prod.

`CubesAndCardboardReact` tests its event requests against this repo's `swagger.yaml` at one pinned commit. Changing `swagger.yaml` here does not move that pin.

1. Get the `swagger.yaml` change onto this repo's `dev` branch.
2. In `CubesAndCardboardReact`, run `npm run contract:update`, which pins the latest `dev` and shows what changed. Run the tests and commit `contract/source.json`.
3. In each environment, deploy the API before a React version that sends new fields. `/event` rejects fields it does not know.

When removing a field, do the reverse: deploy React without it first.

# Test Locally

## Python

Initialize the python virtual env (venv) in the root folder of the project:

```
mkdir .venv
pipenv install
```

Initialize the venv (if not done so already by VSCode) and run the script

```
pipenv shell
python ./manage_events/app.py
```

## Node.JS

Initialize and Retrieve Node modules _<strong>in the JS Lambda folder</strong>_. For Example:

```
cd ./rsvp_alerts_ts
npm install
```

Export environment variables locally. Dev or example:

```
export RSVP_SQS_URL=X
export S3_BUCKET=cdkstack-bucketdevff8a9acd-pine3ubqpres
export TABLE_NAME=game_events_dev
```

Build the code in JS (can't run TS directly, it wraps JS) with SAM in the project root and run with node

```
cd ..
sam build --config-env dev
node .aws-sam/build/RsvpAlertsFunction/app.js
```

## Initial deployment: Bootstrap DB and S3 files:

NOTE: replace "sandbox" with appropriate environment

### Pre-deploy: SSM parameters (one-time, before first `sam deploy`)

BGG API token — global, not per-environment:

```
aws ssm put-parameter \
  --name "/cubesandcardboard/bgg/api-token" \
  --value "YOUR_BGG_TOKEN" \
  --type SecureString \
  --region us-east-1
```

To rotate an existing token, add `--overwrite`.

BGG login — global, not per-environment. Only `BggRanksRefresh` uses it, because BGG does not accept the API token for the rankings file. Use an account made for this, not a personal one. In zsh, this keeps the password off the screen and out of the shell history:

```
read "BGG_USERNAME?BGG username: "; read -s "BGG_PASSWORD?BGG password: "; echo
aws ssm put-parameter --region us-east-1 --type SecureString --name "/cubesandcardboard/bgg/username" --value "$BGG_USERNAME"
aws ssm put-parameter --region us-east-1 --type SecureString --name "/cubesandcardboard/bgg/password" --value "$BGG_PASSWORD"
unset BGG_USERNAME BGG_PASSWORD
```

To change them, add `--overwrite`. The next run uses the new values without a deploy.

Ops alert email — global, not per-environment (used by CloudWatch Alarms SNS and OpsDigest Lambda):

```
aws ssm put-parameter \
  --name "/cubesandcardboard/ops/alert-email" \
  --value "your@email.com" \
  --type String \
  --region us-east-1
```

**After first prod deploy:** AWS sends a "Confirm subscription" email to the alert address for the SNS topic. Click the link before alarms can deliver.

### Post-deploy: Bootstrap DB and S3

```
aws lambda invoke \
  --region us-east-1 \
  --function-name manage_events_sandbox \
  --cli-binary-format raw-in-base64-out \
  --payload '{ "action": "initBootstrap" }' -

aws s3 cp ./rsvp_alerts_ts/template.html s3://sandbox-cubes-and-cardboard-backend

aws lambda invoke \
  --region us-east-1 \
  --function-name manage_events_sandbox \
  --cli-binary-format raw-in-base64-out \
  --payload '{ "action": "updatePrevSubEvents" }' -
```
