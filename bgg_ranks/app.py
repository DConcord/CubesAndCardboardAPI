"""
Downloads BoardGameGeek's rankings file, checks it, and saves it to the backend bucket, where bgg_search reads it.

A file that fails any check is never saved, so search keeps using the last good one. Every failure is raised, which
puts it in the daily ops digest and, in prod, sets off the CloudWatch alarm.

BGG only offers this file to a logged-in user: its data dumps page does not accept the API token.

To run it now:

  aws lambda invoke --region us-east-1 --function-name BggRanksRefresh_sandbox /dev/stdout
"""
import html
import io
import json
import os
import re
import zipfile
from datetime import date, datetime, timedelta, timezone

import boto3
import requests
from botocore.exceptions import ClientError

try:
  from validate import validate # in Lambda
except ImportError:
  from bgg_ranks.validate import validate # in the tests

LOGIN_URL = 'https://boardgamegeek.com/login/api/v1'
DATA_DUMPS_URL = 'https://boardgamegeek.com/data_dumps/bg_ranks'
# Only this address is trusted, because whatever it returns is downloaded
ZIP_URL = r'https://geek-export-stats\.s3\.amazonaws\.com/boardgames_export/boardgames_ranks_(\d{4}-\d{2}-\d{2})\.zip[^"\'<>\s]*'
USER_AGENT = 'CubesAndCardboard BGG Ranks Downloader'

MAX_ZIP_BYTES = 50 * 1024 * 1024 # 4 MB in December 2026
MAX_CSV_BYTES = 100 * 1024 * 1024 # 12 MB in December 2026
MAX_DUMP_AGE_DAYS = 14 # BGG publishes a new file every day

BUCKET = os.environ['RANKS_BUCKET']
KEY = os.environ['RANKS_KEY']

_ssm = boto3.client('ssm', region_name='us-east-1')
_s3 = boto3.client('s3', region_name='us-east-1')


class RefreshError(Exception):
  """The rankings were not updated. Never include a password, a cookie, or the signed download link."""


def get_current():
  """Describes the file search is using now, or returns None before the first run."""
  try:
    return _s3.head_object(Bucket=BUCKET, Key=KEY)
  except ClientError as e:
    if e.response['Error']['Code'] in ('404', 'NoSuchKey'):
      return None
    raise


def fetch(step, method, url, **kwargs):
  try:
    response = method(url, **kwargs)
  except requests.RequestException as e:
    # "from None" because the original error quotes the address, and the download link is signed
    raise RefreshError(f'{step}: could not reach BGG ({type(e).__name__})') from None
  if response.status_code not in (200, 204):
    raise RefreshError(f'{step}: BGG answered with status {response.status_code}')
  return response


def find_download(session):
  names = [os.environ['BGG_USERNAME_PARAM'], os.environ['BGG_PASSWORD_PARAM']]
  found = _ssm.get_parameters(Names=names, WithDecryption=True)
  if found['InvalidParameters']:
    raise RefreshError(f'missing SSM parameters: {", ".join(found["InvalidParameters"])}')
  username, password = (next(p['Value'] for p in found['Parameters'] if p['Name'] == name) for name in names)

  fetch('login', session.post, LOGIN_URL, json={'credentials': {'username': username, 'password': password}}, timeout=30)
  page = fetch('data dumps page', session.get, DATA_DUMPS_URL, timeout=30).text
  match = re.search(ZIP_URL, page)
  if not match:
    reason = 'this BGG account does not have access' if "have access to this page" in page else 'the page may have changed'
    raise RefreshError(f'data dumps page: no download link, {reason}')
  return html.unescape(match.group(0)), match.group(1)


def download(url):
  # Not the logged-in session: the link is on another site, and is already signed
  with fetch('download', requests.get, url, stream=True, timeout=60) as response:
    content = bytearray()
    try:
      for chunk in response.iter_content(1024 * 1024):
        content += chunk
        if len(content) > MAX_ZIP_BYTES:
          raise RefreshError('download: the zip file is far larger than expected')
    except requests.RequestException as e:
      raise RefreshError(f'download: interrupted ({type(e).__name__})') from None
  try:
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
      files = [f for f in archive.infolist() if f.filename.endswith('.csv')]
      if len(files) != 1:
        raise RefreshError(f'download: expected one CSV file in the zip, found {len(files)}')
      if files[0].file_size > MAX_CSV_BYTES:
        raise RefreshError('download: the CSV file is far larger than expected')
      return archive.read(files[0])
  except zipfile.BadZipFile:
    raise RefreshError('download: not a valid zip file') from None


def lambda_handler(event, context):
  current = get_current()
  with requests.Session() as session:
    session.headers['User-Agent'] = USER_AGENT
    url, dump_date = find_download(session)

  previous = current['Metadata'] if current else {}
  if datetime.now(timezone.utc).date() - date.fromisoformat(dump_date) > timedelta(days=MAX_DUMP_AGE_DAYS):
    raise RefreshError(f'BGG has not published a new file since {dump_date}')
  if dump_date < previous.get('dump-date', ''):
    raise RefreshError(f"BGG's file is from {dump_date}, older than the current one from {previous['dump-date']}")

  content = download(url)
  problems, counts = validate(content, int(previous.get('games', 0)))
  if problems:
    raise RefreshError(f'the file from {dump_date} was rejected, so the current one was kept: {"; ".join(problems)}')

  _s3.put_object(
    Bucket=BUCKET, Key=KEY, Body=content, ContentType='text/csv; charset=utf-8',
    Metadata={'dump-date': dump_date, 'games': str(counts['games']), 'ranked': str(counts['ranked'])})
  result = {'dump_date': dump_date, **counts, 'previous_games': int(previous.get('games', 0))}
  print(f'Updated the rankings: {json.dumps(result)}')
  return result
