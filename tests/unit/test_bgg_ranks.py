"""Tests the rankings file: the copy bundled with bgg_search, the Lambda that updates the live one, and what reads it.

AWS is faked in memory by moto, and nothing is downloaded. To check a file by hand:

  BGG_RANKS_CSV=/tmp/ranks_test.csv python -m pytest tests/unit/test_bgg_ranks.py -k bundled
"""
import io
import os
import re
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
import requests
from moto import mock_aws

ROOT = Path(__file__).parents[2]
os.environ.update({'MODE': 'test', 'ALERT_EMAIL_PARAM': '/test/alert-email', 'CLOUDFRONT_DISTRIBUTION_ID': 'unused'})
with mock_aws():
  # These read their settings when imported
  for name in ('/test/bgg-token', '/test/alert-email'):
    boto3.client('ssm').put_parameter(Name=name, Value='fake', Type='SecureString', Overwrite=True)
  from bgg_ranks import app
  from bgg_ranks.validate import validate
  from bgg_search import bgg_search
  from ops_digest import app as digest_app

BUNDLED = Path(os.environ.get('BGG_RANKS_CSV') or ROOT / 'bgg_search' / 'boardgames_ranks.csv').read_bytes()
LINES = BUNDLED.split(b'\n')
DIGEST_FILTER = re.compile(re.search(r'@message like /(.+?)/', (ROOT / 'ops_digest' / 'app.py').read_text()).group(1))
TODAY = datetime.now(timezone.utc).date()
PASSWORD = 'secret-password'
SIGNATURE = 'secret-signature'


def test_bundled_file_is_valid():
  problems, counts = validate(BUNDLED)
  assert problems == []
  assert counts['games'] == len(LINES) - (2 if LINES[-1] == b'' else 1)


@pytest.mark.parametrize('damaged, problem', [
  (lambda: b'', 'unexpected columns'),
  (lambda: b'<html>Access denied</html>', 'unexpected columns'),
  (lambda: BUNDLED.replace(b'usersrated', b'num_votes', 1), 'unexpected columns'),
  (lambda: b'\n'.join(LINES[:100_000]), 'only 99999 games'),
  (lambda: b'\n'.join(LINES[:-2] + [LINES[-2].split(b',')[0]]), 'incomplete rows'),
  (lambda: BUNDLED[:len(BUNDLED) // 2] + b'\xff' + BUNDLED[len(BUNDLED) // 2:], 'not a readable CSV file'),
  (lambda: b'\n'.join([LINES[0], LINES[2], LINES[1]] + LINES[3:]), 'out of order at rank 1'),
  (lambda: BUNDLED + LINES[-2] + b'\n', 'appear more than once'),
  (lambda: BUNDLED + b'999999999,"",2000,0,0,0,0,0,,,,,,,,\n', 'no name: ids 999999999'),
  (lambda: BUNDLED + b'999999999,"A",2000,0,0,11,0,0,,,,,,,,\n', 'invalid average: ids 999999999'),
  (lambda: BUNDLED + b'999999999,"A",soon,0,0,0,0,0,,,,,,,,\n', 'invalid yearpublished: ids 999999999'),
  (lambda: BUNDLED.replace(b'"Ark Nova"', b'"x"', 1).replace(b'\n822,Carcassonne,', b'\n822,x,', 1), 'well-known games'),
])
def test_damaged_file_is_rejected(damaged, problem):
  problems, _ = validate(damaged())
  assert any(problem in p for p in problems), problems


def test_one_renamed_game_does_not_stop_updates():
  assert validate(BUNDLED.replace(b'"Ark Nova"', b'"Ark Nova (First Edition)"', 1))[0] == []


def test_much_smaller_than_the_current_file_is_rejected():
  games = validate(BUNDLED)[1]['games']
  assert validate(BUNDLED, int(games * 1.01))[0] == []
  assert 'the current file has' in validate(BUNDLED, int(games * 1.1))[0][0]


def zipped(content, name='boardgames_ranks.csv'):
  file = io.BytesIO()
  with zipfile.ZipFile(file, 'w', zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
    archive.writestr(name, content)
  return file.getvalue()


class Response:
  def __init__(self, status=200, text='', content=b''):
    self.status_code, self.text, self.content = status, text, content

  def iter_content(self, size):
    return iter([self.content])

  def __enter__(self):
    return self

  def __exit__(self, *args):
    pass


def page(day=TODAY, host='geek-export-stats.s3.amazonaws.com'):
  return Response(text=f'<a href="https://{host}/boardgames_export/boardgames_ranks_{day}.zip?a=1&amp;s={SIGNATURE}">Download</a>')


@pytest.fixture
def aws(monkeypatch):
  with mock_aws():
    s3, ssm = boto3.client('s3'), boto3.client('ssm')
    s3.create_bucket(Bucket=app.BUCKET)
    ssm.put_parameter(Name='/test/bgg-username', Value='someone', Type='SecureString')
    ssm.put_parameter(Name='/test/bgg-password', Value=PASSWORD, Type='SecureString')
    monkeypatch.setattr(app, '_s3', s3)
    monkeypatch.setattr(app, '_ssm', ssm)
    monkeypatch.setattr(bgg_search, '_s3', s3)
    monkeypatch.setattr(digest_app, '_s3', s3)
    yield SimpleNamespace(s3=s3, ssm=ssm)


@pytest.fixture
def bgg(monkeypatch):
  """A working BGG site. Tests replace one part to break it."""
  site = SimpleNamespace(login=Mock(return_value=Response(204)), page=Mock(return_value=page()), file=Mock(return_value=Response(content=GOOD_ZIP)))
  monkeypatch.setattr(requests.Session, 'post', lambda self, url, **kwargs: site.login(url, **kwargs))
  monkeypatch.setattr(requests.Session, 'get', lambda self, url, **kwargs: site.page(url, **kwargs))
  monkeypatch.setattr(requests, 'get', lambda url, **kwargs: site.file(url, **kwargs))
  return site


GOOD_ZIP = zipped(BUNDLED)


def save(s3, content=b'current file', **metadata):
  s3.put_object(Bucket=app.BUCKET, Key=app.KEY, Body=content, Metadata=metadata)


def saved(s3):
  return s3.get_object(Bucket=app.BUCKET, Key=app.KEY)


class TestRefresh:
  def test_first_run_saves_the_file(self, aws, bgg, capsys):
    result = app.lambda_handler({}, None)
    assert result['dump_date'] == str(TODAY)
    file = saved(aws.s3)
    assert file['Body'].read() == BUNDLED
    assert file['Metadata'] == {'dump-date': str(TODAY), 'games': str(result['games']), 'ranked': str(result['ranked'])}
    assert bgg.login.call_args.kwargs['json'] == {'credentials': {'username': 'someone', 'password': PASSWORD}}
    # The link is unescaped, and the login is not sent to it
    assert bgg.file.call_args.args[0].endswith(f'.zip?a=1&s={SIGNATURE}')
    output = capsys.readouterr().out
    assert not DIGEST_FILTER.search(output)
    assert PASSWORD not in output and SIGNATURE not in output

  def test_next_run_replaces_the_file(self, aws, bgg):
    save(aws.s3, **{'dump-date': str(TODAY - timedelta(days=7)), 'games': '175000'})
    assert app.lambda_handler({}, None)['previous_games'] == 175000
    assert saved(aws.s3)['Body'].read() == BUNDLED

  @pytest.mark.parametrize('part, broken, message', [
    ('login', Response(401), 'login: BGG answered with status 401'),
    ('login', requests.ConnectTimeout(PASSWORD), r'login: could not reach BGG \(ConnectTimeout\)'),
    ('page', Response(403), 'data dumps page: BGG answered with status 403'),
    ('page', Response(text="Error: You don't have access to this page"), 'does not have access'),
    ('page', Response(text='<html></html>'), 'page may have changed'),
    ('page', page(host='example.com'), 'no download link'),
    ('page', page(TODAY - timedelta(days=30)), 'has not published a new file since'),
    ('page', page(TODAY - timedelta(days=2)), 'older than the current one'),
    ('file', Response(403), 'download: BGG answered with status 403'),
    ('file', requests.ConnectionError(f'https://x/?s={SIGNATURE}'), 'download: could not reach BGG'),
    ('file', Response(content=b'<html></html>'), 'not a valid zip file'),
    ('file', Response(content=zipped(b'', 'readme.txt')), 'found 0'),
    ('file', Response(content=zipped(b'\n'.join(LINES[:1000]))), 'rejected, so the current one was kept: .*only 999 games'),
  ])
  def test_failure_is_reported_and_keeps_the_current_file(self, aws, bgg, part, broken, message):
    save(aws.s3, **{'dump-date': str(TODAY - timedelta(days=1)), 'games': '175000'})
    setattr(bgg, part, Mock(side_effect=broken) if isinstance(broken, Exception) else Mock(return_value=broken))
    with pytest.raises(app.RefreshError, match=message) as error:
      app.lambda_handler({}, None)
    assert saved(aws.s3)['Body'].read() == b'current file'
    # Lambda logs an uncaught error with its type and full traceback
    import traceback
    log = '[ERROR] ' + ''.join(traceback.format_exception(error.value))
    assert DIGEST_FILTER.search(log)
    assert PASSWORD not in log and SIGNATURE not in log

  def test_huge_download_is_stopped(self, aws, bgg, monkeypatch):
    monkeypatch.setattr(app, 'MAX_ZIP_BYTES', 1000)
    with pytest.raises(app.RefreshError, match='zip file is far larger'):
      app.lambda_handler({}, None)

  def test_huge_csv_is_not_unzipped(self, aws, bgg, monkeypatch):
    monkeypatch.setattr(app, 'MAX_CSV_BYTES', 1000)
    with pytest.raises(app.RefreshError, match='CSV file is far larger'):
      app.lambda_handler({}, None)

  def test_missing_login_is_reported(self, aws, bgg):
    aws.ssm.delete_parameter(Name='/test/bgg-password')
    with pytest.raises(app.RefreshError, match='missing SSM parameters: /test/bgg-password'):
      app.lambda_handler({}, None)


def small_file(name):
  return LINES[0] + b'\n1,' + name + b',2000,1,8,8,1,0,,,,,,,,\n'


class TestSearchReadsS3:
  @pytest.fixture(autouse=True)
  def use_s3(self, monkeypatch, aws):
    monkeypatch.setattr(bgg_search, 'RANKS_BUCKET', app.BUCKET)
    monkeypatch.setattr(bgg_search, '_ranks', {'rows': None, 'etag': None, 'checked': 0})

  def names(self):
    return [row['name'] for row in bgg_search.load_ranks()[:2]]

  def an_hour_passes(self):
    bgg_search._ranks['checked'] -= bgg_search.RANKS_CHECK_SECONDS

  def test_picks_up_a_new_file_within_an_hour(self, aws, capsys):
    save(aws.s3, small_file(b'Old'))
    assert self.names() == ['Old']
    save(aws.s3, small_file(b'New'))
    assert self.names() == ['Old']
    self.an_hour_passes()
    assert self.names() == ['New']
    rows = bgg_search.load_ranks()
    self.an_hour_passes()
    assert bgg_search.load_ranks() is rows # unchanged, so not read again
    assert capsys.readouterr().out == ''

  def test_uses_the_bundled_copy_before_the_first_refresh(self, aws, capsys):
    assert self.names()[0] == 'Brass: Birmingham'
    output = capsys.readouterr().out
    assert '(NoSuchKey), using the bundled copy' in output and DIGEST_FILTER.search(output)

  def test_keeps_its_copy_if_s3_stops_working(self, aws, capsys):
    save(aws.s3, small_file(b'Old'))
    assert self.names() == ['Old']
    aws.s3.delete_object(Bucket=app.BUCKET, Key=app.KEY)
    self.an_hour_passes()
    assert self.names() == ['Old']
    assert 'using the copy in memory' in capsys.readouterr().out


class TestDigest:
  def test_reports_rankings_that_are_missing_or_old(self, aws):
    now = datetime.now(timezone.utc)
    assert 'Could not check the BGG rankings' in digest_app.check_ranks_age(now)[0]
    save(aws.s3)
    assert digest_app.check_ranks_age(now + timedelta(days=8)) == []
    assert 'more than 9 days ago' in digest_app.check_ranks_age(now + timedelta(days=10))[0]

  def test_old_rankings_send_an_email(self, aws, monkeypatch):
    sent = Mock()
    monkeypatch.setattr(digest_app, 'send_email', sent)
    monkeypatch.setattr(digest_app, 'query_log_group', lambda *args: [])
    digest_app.lambda_handler({}, None)
    assert '(1 issue)' in sent.call_args.args[0]
    assert 'BGG rankings file' in sent.call_args.args[1]

  def test_timeouts_are_reported(self):
    assert DIGEST_FILTER.search('2030-01-01T00:00:00Z 1234 Task timed out after 180.00 seconds')

  def test_every_lambda_is_monitored(self):
    functions = set(re.findall(r'FunctionName: !Sub "?(\w+)_\$\{Mode\}', (ROOT / 'template.yaml').read_text()))
    monitored = {group.removeprefix('/aws/lambda/').removesuffix('_test') for group in digest_app.LOG_GROUPS}
    assert 'BggRanksRefresh' in functions
    assert functions - {'OpsDigest'} == monitored
