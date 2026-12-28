"""Checks which log lines the daily ops digest picks up. AWS is faked in memory by moto."""
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from manage_events import app

with mock_aws():
  # bgg_picture reads its API token when imported
  boto3.client('ssm').put_parameter(Name='/test/bgg-token', Value='fake', Type='SecureString')
  from bgg_picture import app as picture_app

# Use the digest's own filter, so these tests follow any change to it
DIGEST_SOURCE = (Path(__file__).parents[2] / 'ops_digest' / 'app.py').read_text()
DIGEST_FILTER = re.compile(re.search(r'@message like /(.+?)/', DIGEST_SOURCE).group(1))

PLAYER = 'player-1'
ORIGIN = 'https://sandbox-events.dissonantconcord.com'


@pytest.fixture
def digest(capsys):
  """Returns the lines logged so far that the digest would report."""
  return lambda: [line for line in capsys.readouterr().out.splitlines() if DIGEST_FILTER.search(line)]


def aws_error(code):
  return ClientError({'Error': {'Code': code, 'Message': 'test'}}, 'TestOperation')


def request(resource, method, data, groups='player'):
  return {
    'resource': resource,
    'headers': {'Origin': ORIGIN, 'Content-Type': 'application/json'},
    'requestContext': {
      'httpMethod': method,
      'authorizer': {'claims': {'sub': PLAYER, 'cognito:groups': groups}},
    },
    'body': json.dumps(data) if method != 'GET' else None,
    'queryStringParameters': data if method == 'GET' else None,
  }


@pytest.mark.parametrize('module', ['manage_events', 'bgg_picture'])
class TestKeyExists:
  def check(self, monkeypatch, module, code):
    s3 = Mock()
    s3.head_object.side_effect = aws_error(code)
    if module == 'bgg_picture':
      return picture_app.key_exists(s3, 'bucket', '1.png')
    monkeypatch.setattr(app.boto3, 'client', lambda *args, **kwargs: s3)
    return app.key_exists('bucket', '1.png')

  def test_unexpected_error_is_reported(self, monkeypatch, digest, module):
    with pytest.raises(ClientError):
      self.check(monkeypatch, module, '403')
    [line] = digest()
    assert line.startswith("ERROR: Unexpected S3 error checking key '1.png'")

  def test_missing_image_is_not_reported(self, monkeypatch, digest, module):
    assert self.check(monkeypatch, module, '404') is False
    assert digest() == []


def test_failed_image_delete_is_reported(monkeypatch, digest):
  s3 = Mock()
  s3.delete_object.side_effect = aws_error('AccessDenied')
  monkeypatch.setattr(app.boto3, 'client', lambda *args, **kwargs: s3)
  app.process_bgg_image(1, refresh_image=True)
  [line] = digest()
  assert line.startswith("ERROR: delete_object '1.png' failed")


@mock_aws
def test_failed_profile_update_is_reported(digest):
  s3 = boto3.client('s3')
  s3.create_bucket(Bucket='backend-test')
  s3.put_object(Bucket='backend-test', Key='players_groups.json', Body=json.dumps({
    'Users': {PLAYER: {'groups': ['player'], 'Attributes': [
      {'Name': 'sub', 'Value': PLAYER}, {'Name': 'given_name', 'Value': 'Old'},
    ]}},
    'Groups': {'player': [PLAYER]},
  }))
  response = app.lambda_handler(request('/player/self', 'PUT', {
    'user_id': PLAYER, 'given_name': 'New', 'accessToken': 'not-a-real-token',
  }), None)
  assert response['statusCode'] == 400
  assert any(line.startswith(f'ERROR: update_user_attributes failed for {PLAYER}') for line in digest())


def test_image_wait_failure_is_reported_and_event_is_still_created(monkeypatch, digest):
  monkeypatch.setattr(app, 'pull_bgg_pic', True)
  monkeypatch.setattr(app, 'createEvent', lambda data: {'event_id': 'event-1'})
  monkeypatch.setattr(app, 'updatePlayerPools', Mock())
  monkeypatch.setattr(app, 'updatePublicEventsJson', Mock())
  monkeypatch.setattr(app, 'waitForBggPic', Mock(side_effect=RuntimeError('timed out')))
  response = app.lambda_handler(
    request('/event', 'POST', {'date': '2030-01-01T18:00:00', 'format': 'Open', 'bgg_id': 1}, groups='admin'), None)
  assert response['statusCode'] == 201
  assert digest() == ['WARNING: waitForBggPic failed: timed out']


@pytest.mark.parametrize('method', ['GET', 'PUT'])
def test_alert_settings_of_another_player_are_reported(digest, method):
  response = app.lambda_handler(request('/alerts/player', method, {'user_id': '00000000-0000-4000-8000-000000000002'}), None)
  assert response['statusCode'] == 401
  assert [line.startswith('WARNING: Unauthorized') for line in digest()] == [True]


@pytest.mark.parametrize('event, line', [
  ({'unknown': 'shape'}, 'WARNING: Unexpected Event (1)'),
  ({}, 'WARNING: Unexpected Event (2)'),
])
def test_unexpected_event_is_reported(digest, event, line):
  assert app.lambda_handler(event, None)['statusCode'] == 401
  assert line in digest()


class TestScheduleFallbacks:
  """Reserved event schedules often need the fallback, so it should not reach the digest."""
  GROUP = 'reserved_rsvp_refresh_test'

  @pytest.fixture
  def scheduler(self):
    with mock_aws():
      client = boto3.client('scheduler')
      client.create_schedule_group(Name=self.GROUP)
      yield client

  def params(self, days):
    when = (datetime.now() + timedelta(days=days)).isoformat()[:19]
    return {
      'Name': 'event_start_event-1',
      'GroupName': self.GROUP,
      'ScheduleExpression': f'at({when})',
      'FlexibleTimeWindow': {'Mode': 'OFF'},
      'Target': {
        'Arn': 'arn:aws:lambda:us-east-1:123456789012:function:unused',
        'RoleArn': 'arn:aws:iam::123456789012:role/unused',
      },
    }

  def saved(self, scheduler):
    names = [s['Name'] for s in scheduler.list_schedules(GroupName=self.GROUP)['Schedules']]
    return [scheduler.get_schedule(GroupName=self.GROUP, Name=n)['ScheduleExpression'] for n in names]

  def test_create_existing(self, scheduler, digest):
    scheduler.create_schedule(**self.params(days=10))
    new = self.params(days=20)
    app.reserved_event_scheduled_tasks_crud('create', new)
    assert self.saved(scheduler) == [new['ScheduleExpression']]
    assert digest() == []

  def test_update_missing(self, scheduler, digest):
    new = self.params(days=20)
    app.reserved_event_scheduled_tasks_crud('update', new)
    assert self.saved(scheduler) == [new['ScheduleExpression']]
    assert digest() == []

  def test_delete_missing(self, scheduler, digest):
    app.reserved_event_scheduled_tasks_crud('delete', self.params(days=20))
    assert self.saved(scheduler) == []
    assert digest() == []
