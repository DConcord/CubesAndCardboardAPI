"""Sets how long CloudWatch keeps each log group.

  python scripts/set_log_retention.py           preview: changes nothing
  python scripts/set_log_retention.py --apply   sets the limits

Setting a limit permanently deletes older logs. The preview counts the log lines each limit would delete.
Run it again after adding a function: Lambda and API Gateway create their log groups with no limit.
"""
import argparse
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config

ACCOUNT = '569879156317'
REGION = 'us-east-1'
DAY = 24 * 60 * 60

DEFAULT_DAYS = 731  # 2 years
DAYS = {
  # The site's Logs page reads its history from this group, and there is no other copy
  '/aws/lambda/manage_events_prod': 2557,
  # Until December 28, 2026, these logged players' email addresses and phone numbers
  '/aws/lambda/rsvp_alerts_prod': 90,
  '/aws/lambda/rsvp_alerts_dev': 90,
  '/aws/lambda/rsvp_alerts_sandbox': 90,
}


def days_for(name):
  return DAYS.get(name, DEFAULT_DAYS)


def get_groups(logs):
  pages = logs.get_paginator('describe_log_groups').paginate()
  return sorted((group for page in pages for group in page['logGroups']), key=lambda group: group['logGroupName'])


def count_older(logs, group, days, now):
  """Counts the log lines older than the limit."""
  start, end = group['creationTime'] // 1000 - 14 * DAY, now - days * DAY
  if not group.get('storedBytes') or group['creationTime'] // 1000 >= end:
    return 0
  query = logs.start_query(
    logGroupName=group['logGroupName'], startTime=start, endTime=end, queryString='stats count(*) as n')['queryId']
  for _ in range(60):
    response = logs.get_query_results(queryId=query)
    if response['status'] == 'Complete':
      return int(response['results'][0][0]['value']) if response['results'] else 0
    if response['status'] not in ('Scheduled', 'Running'):
      break
    time.sleep(1)
  raise RuntimeError(f"Could not count the old lines in {group['logGroupName']}: {response['status']}")


def main(args=None):
  parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument('--apply', action='store_true', help='set the limits, which permanently deletes older logs')
  apply = parser.parse_args(args).apply

  account = boto3.client('sts', region_name=REGION).get_caller_identity()['Account']
  if account != ACCOUNT:
    sys.exit(f'Signed in to account {account}, not {ACCOUNT}. Nothing was changed.')
  logs = boto3.client('logs', region_name=REGION, config=Config(retries={'mode': 'adaptive', 'max_attempts': 10}))

  groups = get_groups(logs)
  missing = set(DAYS) - {group['logGroupName'] for group in groups}
  if missing:
    sys.exit(f'Not found: {", ".join(sorted(missing))}. Nothing was changed. Correct DAYS if they were renamed.')
  changes = [group for group in groups if group.get('retentionInDays') != days_for(group['logGroupName'])]
  print(f'{len(groups)} log groups, {len(changes)} to change')

  if apply:
    for group in changes:
      name = group['logGroupName']
      logs.put_retention_policy(logGroupName=name, retentionInDays=days_for(name))
      print(f'{days_for(name):>5} days  {name}')
    wrong = [group['logGroupName'] for group in get_groups(logs)
             if group.get('retentionInDays') != days_for(group['logGroupName'])]
    if wrong:
      sys.exit(f'Still wrong: {", ".join(wrong)}')
    print('Every log group has the right limit.')
    return

  now = int(time.time())
  with ThreadPoolExecutor(8) as pool:
    older = list(pool.map(lambda group: count_older(logs, group, days_for(group['logGroupName']), now), changes))
  print(f"{'now':>6} {'new':>6} {'lines to delete':>16}  log group")
  for group, lines in zip(changes, older):
    name = group['logGroupName']
    print(f"{group.get('retentionInDays') or 'never':>6} {days_for(name):>6} {lines:>16,}  {name}")
  print(f'{sum(older):,} lines would be permanently deleted. Nothing was changed.')


if __name__ == '__main__':
  main()
