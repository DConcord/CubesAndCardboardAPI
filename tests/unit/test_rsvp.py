"""RSVP tests for manage_events. AWS is faked in memory by moto."""
import json
import os
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import boto3
import pytest
from moto import mock_aws

# app.py reads its settings when imported. The credentials are fakes, so nothing can reach a real account.
os.environ.pop('AWS_PROFILE', None)
os.environ.update({
  'AWS_ACCESS_KEY_ID': 'testing',
  'AWS_SECRET_ACCESS_KEY': 'testing',
  'AWS_SESSION_TOKEN': 'testing',
  'AWS_DEFAULT_REGION': 'us-east-1',
  'mode': 'test',
  'table_name': 'events-test',
  'table_name_prod': 'events-prod-unused',
  's3_bucket': 'frontend-test',
  'backend_bucket': 'backend-test',
  'rsvp_sqs_url': 'set-by-fixture',
  'sns_topic': 'unused',
  'bgg_picture_fn': 'unused',
  'user_pool_id': 'unused',
  'user_pool_id_prod': 'unused',
  'cognito_cloudwatch_role': 'unused',
})

from manage_events import app

PLAYER = 'player-1'
OTHER_PLAYER = 'player-2'
EVENT_ID = 'event-1'
ORIGIN = 'https://sandbox-events.dissonantconcord.com'
TOKEN = 'fake-login-token'
MISSING = object()
INVALID_VALUES = [
  pytest.param('maybe', id='unknown'),
  pytest.param('Attending', id='wrong-case'),
  pytest.param('', id='empty'),
  pytest.param(None, id='null'),
  pytest.param(MISSING, id='missing'),
]


class FakeAws:
  def __init__(self):
    self.table = boto3.resource('dynamodb').create_table(
      TableName='events-test',
      KeySchema=[{'AttributeName': 'event_id', 'KeyType': 'HASH'}],
      AttributeDefinitions=[{'AttributeName': n, 'AttributeType': 'S'} for n in ('event_id', 'event_type', 'date')],
      GlobalSecondaryIndexes=[{
        'IndexName': 'EventTypeByDate',
        'KeySchema': [
          {'AttributeName': 'event_type', 'KeyType': 'HASH'},
          {'AttributeName': 'date', 'KeyType': 'RANGE'},
        ],
        'Projection': {'ProjectionType': 'ALL'},
      }],
      BillingMode='PAY_PER_REQUEST',
    )
    self.s3 = boto3.client('s3')
    self.s3.create_bucket(Bucket='frontend-test')
    self.s3.put_object(
      Bucket='frontend-test',
      Key='players_groups.json',
      Body=json.dumps({'Groups': {'player': [PLAYER, OTHER_PLAYER], 'organizer': ['host-1']}}),
    )
    self.sqs = boto3.client('sqs')
    self.queue_url = self.sqs.create_queue(
      QueueName='rsvp.fifo',
      Attributes={'FifoQueue': 'true', 'ContentBasedDeduplication': 'true'},
    )['QueueUrl']
    scheduler = boto3.client('scheduler')
    scheduler.create_schedule_group(Name='rsvp_alerts_test')
    scheduler.create_schedule(
      Name='rsvp_alerts_schedule_test',
      GroupName='rsvp_alerts_test',
      ScheduleExpression='at(2024-04-02T03:59:00)',
      State='DISABLED',
      FlexibleTimeWindow={'Mode': 'OFF'},
      Target={
        'Arn': 'arn:aws:lambda:us-east-1:123456789012:function:unused',
        'RoleArn': 'arn:aws:iam::123456789012:role/unused',
      },
    )

  def add_event(self, attending=(), not_attending=()):
    self.table.put_item(Item={
      'event_id': EVENT_ID,
      'event_type': 'GameKnight',
      'date': (datetime.now(ZoneInfo('America/Denver')) + timedelta(days=30)).isoformat(),
      'format': 'Open',
      'game': 'Test Game',
      'host': 'host-1',
      'organizer': '',
      'total_spots': 4,
      'attending': {'placeholder', *attending},
      'not_attending': {'placeholder', *not_attending},
      # OTHER_PLAYER is left out, so an unwanted player pool update would show up as a change.
      'player_pool': {'placeholder', PLAYER},
      'organizer_pool': {'host-1'},
    })

  def event(self):
    return self.table.get_item(Key={'event_id': EVENT_ID})['Item']

  def messages(self):
    found = self.sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=10).get('Messages', [])
    return [json.loads(m['Body']) for m in found]

  def files(self):
    return {o['Key'] for o in self.s3.list_objects_v2(Bucket='frontend-test')['Contents']}


@pytest.fixture
def aws(monkeypatch):
  with mock_aws():
    fake = FakeAws()
    monkeypatch.setattr(app.env, 'RSVP_SQS_URL', fake.queue_url)
    yield fake


def send(method, rsvp, user_id=PLAYER):
  """Send a request as PLAYER, shaped the way React sends it."""
  data = {'event_id': EVENT_ID, 'user_id': user_id}
  if rsvp is not MISSING:
    data['rsvp'] = rsvp
  return app.lambda_handler({
    'resource': '/event/rsvp',
    'headers': {'Origin': ORIGIN, 'Authorization': TOKEN},
    'requestContext': {
      'httpMethod': method,
      'authorizer': {'claims': {'sub': PLAYER, 'cognito:groups': 'player'}},
    },
    'body': json.dumps(data) if method == 'POST' else None,
    'queryStringParameters': data if method == 'DELETE' else None,
  }, None)


def assert_response(response, status, body):
  assert response['statusCode'] == status
  assert response['headers'] == {'Access-Control-Allow-Origin': ORIGIN}
  assert json.loads(response['body']) == body


@pytest.mark.parametrize('rsvp, other', [('attending', 'not_attending'), ('not_attending', 'attending')])
class TestValidRsvp:
  def check_saved(self, aws, action, rsvp):
    [message] = aws.messages()
    assert (message['action'], message['rsvp'], message['user_id']) == (action, rsvp, PLAYER)
    assert aws.event()['player_pool'] == {PLAYER, OTHER_PLAYER}
    assert 'events.json' in aws.files()

  def test_add(self, aws, rsvp, other):
    aws.add_event()
    assert_response(send('POST', rsvp), 201, {'result': 'RSVP Added'})
    assert aws.event()[rsvp] == {'placeholder', PLAYER}
    assert aws.event()[other] == {'placeholder'}
    self.check_saved(aws, 'add', rsvp)

  def test_change(self, aws, rsvp, other):
    aws.add_event(**{other: [PLAYER]})
    assert_response(send('POST', rsvp), 201, {'result': 'RSVP Added'})
    assert aws.event()[rsvp] == {'placeholder', PLAYER}
    assert aws.event()[other] == {'placeholder'}
    self.check_saved(aws, 'update', rsvp)

  def test_remove(self, aws, rsvp, other):
    aws.add_event(**{rsvp: [PLAYER, OTHER_PLAYER]})
    assert_response(send('DELETE', rsvp), 201, {'result': 'RSVP Removed'})
    assert aws.event()[rsvp] == {'placeholder', OTHER_PLAYER}
    assert aws.event()[other] == {'placeholder'}
    self.check_saved(aws, 'delete', rsvp)


@pytest.mark.parametrize('method', ['POST', 'DELETE'])
class TestRejectedRsvp:
  def check_rejected(self, aws, capsys, method, rsvp, user_id, status, message):
    aws.add_event(attending=[PLAYER, OTHER_PLAYER])
    before = aws.event()
    with patch.object(app, 'boto3', wraps=boto3) as app_boto3:
      response = send(method, rsvp, user_id)
    assert_response(response, status, {'message': message})
    # The Lambda made no AWS calls at all: no database, queue, player pool or public file.
    app_boto3.client.assert_not_called()
    app_boto3.resource.assert_not_called()
    assert aws.event() == before
    assert aws.messages() == []
    log = capsys.readouterr().out
    assert 'WARNING:' in log
    assert TOKEN not in log

  @pytest.mark.parametrize('rsvp', INVALID_VALUES)
  def test_invalid_value(self, aws, capsys, method, rsvp):
    self.check_rejected(aws, capsys, method, rsvp, PLAYER, 400, 'Invalid RSVP value')

  # The invalid value shows that the user check runs first.
  @pytest.mark.parametrize('rsvp', ['attending', 'not_attending', 'maybe'])
  def test_other_player(self, aws, capsys, method, rsvp):
    self.check_rejected(aws, capsys, method, rsvp, OTHER_PLAYER, 401, 'Not authorized')


@pytest.mark.parametrize('function', [app.updateRSVP, app.deleteRSVP])
@pytest.mark.parametrize('rsvp', ['maybe', '', None])
def test_functions_refuse_invalid_value(aws, function, rsvp):
  aws.add_event(attending=[PLAYER])
  before = aws.event()
  with pytest.raises(ValueError, match='Invalid RSVP value'):
    function(EVENT_ID, PLAYER, rsvp)
  assert aws.event() == before
