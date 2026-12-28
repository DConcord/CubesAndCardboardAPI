"""
Checks that nothing private is published. Anyone can read events.json, players_groups.json and game_tutorials.json
without signing in. AWS is faked in memory by moto, and each test sends the requests that make the API publish.
POST /players/import is the one route not covered, because moto cannot fake Cognito's import jobs.

Publishing a new field must be a deliberate choice: only add one to these lists if everyone on the internet may see it.
"""
import json
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import boto3
import pytest
import yaml
from moto import mock_aws

from manage_events import app

PUBLIC_EVENT_FIELDS = {
  'event_id', 'event_type', 'date', 'host', 'organizer', 'format', 'open_rsvp_eligibility', 'game', 'bgg_id',
  'total_spots', 'status', 'attending', 'not_attending', 'player_pool', 'organizer_pool', 'finalScore', 'tbd_pic', 'pic_url',
}
PUBLIC_SCORE_FIELDS = {'place', 'player', 'score'}
PUBLIC_PLAYER_FIELDS = {'groups', 'attrib'}
PUBLIC_PLAYER_ATTRIBUTES = {'given_name', 'custom:prev_sub'}
PUBLIC_TUTORIAL_FIELDS = {'bgg_id', 'game', 'type', 'content'}
PUBLIC_FILES = {'events.json', 'players_groups.json', 'game_tutorials.json'} # and game images

SWAGGER = yaml.safe_load((Path(__file__).parents[2] / 'swagger.yaml').read_text())
ORIGIN = 'https://sandbox-events.dissonantconcord.com'
# Outside sandbox and prod, only this user may change players (manage_events/app.py)
ADMIN = '34f8c488-0061-70bb-a6bd-ca58ce273d9c'
OPEN_EVENT = '00000000-0000-4000-8000-0000000000e1'
PRIVATE_EVENT = '00000000-0000-4000-8000-0000000000e2'
PRIVATE_DETAILS = ['SecretFamily', 'secret@example.com', 'new-secret@example.com', '+15555550123', '+15555550199', 'secret-access-token']


def every_field(path, method, **values):
  """A request body with every field the contract allows, so a field added to it later cannot be missed here."""
  properties = SWAGGER['paths'][path][method]['requestBody']['content']['application/json']['schema']['properties']
  assert set(properties) == set(values), 'update this test to match swagger.yaml'
  return values


def event(method='post', **changes):
  values = {
    'event_id': OPEN_EVENT, 'event_type': 'GameKnight', 'format': 'Open', 'game': 'Test Game', 'bgg_id': 1,
    'date': (datetime.now(ZoneInfo('America/Denver')) + timedelta(days=30)).isoformat()[:19],
    'host': ADMIN, 'organizer': '', 'total_spots': 4, 'registered': [], 'attending': [ADMIN], 'not_attending': [],
    'player_pool': [ADMIN], 'organizer_pool': [ADMIN], 'tbd_pic': 'Game_TBD_1.jpeg', 'pic_url': 'https://example.com/a.png',
    'status': 'Normal', 'open_rsvp_eligibility': False, 'migrated': True,
    'finalScore': [{'place': 1, 'player': ADMIN, 'score': '10'}],
    **({'refresh_image': True} if method == 'put' else {}), **changes,
  }
  return every_field('/event', method, **values)


class Site:
  """The API with fake AWS behind it, and the files anyone can read."""
  def __init__(self, monkeypatch):
    boto3.resource('dynamodb').create_table(
      TableName='events-test',
      KeySchema=[{'AttributeName': 'event_id', 'KeyType': 'HASH'}],
      AttributeDefinitions=[{'AttributeName': n, 'AttributeType': 'S'} for n in ('event_id', 'event_type', 'date')],
      GlobalSecondaryIndexes=[{
        'IndexName': 'EventTypeByDate',
        'KeySchema': [{'AttributeName': 'event_type', 'KeyType': 'HASH'}, {'AttributeName': 'date', 'KeyType': 'RANGE'}],
        'Projection': {'ProjectionType': 'ALL'},
      }],
      BillingMode='PAY_PER_REQUEST',
    )
    self.s3 = boto3.client('s3')
    for bucket in ('frontend-test', 'backend-test'):
      self.s3.create_bucket(Bucket=bucket)
    self.cognito = boto3.client('cognito-idp')
    pool = self.cognito.create_user_pool(
      PoolName='test', UsernameAttributes=['email'],
      Schema=[{'Name': 'prev_sub', 'AttributeDataType': 'String', 'Mutable': True}])['UserPool']['Id']
    monkeypatch.setattr(app.env, 'COGNITO_POOL_ID', pool)
    for group in ('admin', 'host', 'organizer', 'player'):
      self.cognito.create_group(UserPoolId=pool, GroupName=group)
    self.pool = pool
    # Not part of publishing: images, RSVP alerts and schedules
    real_client = boto3.client
    monkeypatch.setattr(
      app.boto3, 'client', lambda name, **kwargs: Mock() if name == 'lambda' else real_client(name, **kwargs))
    for name in ('process_bgg_image', 'process_reserved_event_scheduled_tasks', 'process_rsvp_alert_task', 'send_rsvp_sqs'):
      monkeypatch.setattr(app, name, Mock())
    app.updatePlayersGroupsJson(players_groups={'Users': {}, 'Groups': {g: [ADMIN] for g in ('admin', 'host', 'organizer', 'player')}})

  def send(self, method, path, body=None, query=None, user=ADMIN, groups='admin,host,player'):
    response = app.lambda_handler({
      'resource': path,
      'headers': {'Origin': ORIGIN, 'Content-Type': 'application/json'},
      'requestContext': {'httpMethod': method, 'authorizer': {'claims': {'sub': user, 'cognito:groups': groups}}},
      'body': json.dumps(body) if body is not None else None,
      'queryStringParameters': query,
    }, Mock())
    assert response['statusCode'] in (200, 201), response['body']
    return json.loads(response['body'])

  def public(self, name):
    return json.loads(self.s3.get_object(Bucket='frontend-test', Key=name)['Body'].read())

  def check_everything_public(self):
    """Runs after every test, so it covers every request any of them sends."""
    files = {o['Key'] for o in self.s3.list_objects_v2(Bucket='frontend-test').get('Contents', [])}
    assert files <= PUBLIC_FILES, 'a new public file needs its own checks'
    for name in files:
      assert [detail for detail in PRIVATE_DETAILS if detail in json.dumps(self.public(name))] == [], name
    if 'events.json' in files:
      for published in self.public('events.json'):
        assert published['format'] != 'Private'
        assert set(published) <= PUBLIC_EVENT_FIELDS
        assert all(set(score) <= PUBLIC_SCORE_FIELDS for score in published.get('finalScore', []))
    if 'players_groups.json' in files:
      published = self.public('players_groups.json')
      assert set(published) == {'Users', 'Groups'}
      for player in published['Users'].values():
        assert set(player) <= PUBLIC_PLAYER_FIELDS
        assert set(player['attrib']) <= PUBLIC_PLAYER_ATTRIBUTES
    if 'game_tutorials.json' in files:
      assert all(set(tutorial) <= PUBLIC_TUTORIAL_FIELDS for tutorial in self.public('game_tutorials.json').values())

  def public_event_ids(self):
    return {e['event_id'] for e in self.public('events.json')}

  def add_player(self):
    body = every_field('/player', 'post', given_name='Pat', family_name='SecretFamily', email='secret@example.com',
                       phone_number='+15555550123', groups=['player'])
    [user_id] = self.send('POST', '/player', body)['Users']
    self.cognito.admin_update_user_attributes(
      UserPoolId=self.pool, Username=user_id, UserAttributes=[{'Name': 'custom:prev_sub', 'Value': 'previous-id'}])
    return user_id

  def check_players(self, expected):
    assert set(self.public('players_groups.json')['Users']) == {expected}
    self.check_everything_public()
    # The full details are in the private copy, so this test would notice them being published
    private = self.s3.get_object(Bucket='backend-test', Key='players_groups.json')['Body'].read().decode()
    assert 'SecretFamily' in private


@pytest.fixture
def site(monkeypatch):
  with mock_aws():
    site = Site(monkeypatch)
    yield site
    site.check_everything_public()


class TestEvents:
  @pytest.mark.parametrize('format', ['Open', 'Reserved'])
  def test_only_approved_fields_are_published(self, site, format):
    site.send('POST', '/event', event(format=format))
    site.check_everything_public()
    site.send('PUT', '/event', event('put', format=format, game='New Game'))
    assert [e['game'] for e in site.public('events.json')] == ['New Game']

  def test_new_private_event_is_not_published(self, site):
    site.send('POST', '/event', event())
    site.send('POST', '/event', event(event_id=PRIVATE_EVENT, format='Private', game='Secret Game'))
    assert site.public_event_ids() == {OPEN_EVENT}
    assert 'Secret Game' not in json.dumps(site.public('events.json'))

  def test_event_made_private_is_removed(self, site):
    site.send('POST', '/event', event())
    assert site.public_event_ids() == {OPEN_EVENT}
    site.send('PUT', '/event', event('put', format='Private'))
    assert site.public_event_ids() == set()

  @pytest.mark.parametrize('publish', [
    pytest.param(lambda site: site.send('POST', '/event/rsvp', {'event_id': PRIVATE_EVENT, 'user_id': ADMIN, 'rsvp': 'not_attending'}), id='rsvp'),
    pytest.param(lambda site: site.send('DELETE', '/event/rsvp', query={'event_id': PRIVATE_EVENT, 'user_id': ADMIN, 'rsvp': 'attending'}), id='rsvp-removed'),
    pytest.param(lambda site: site.send('PUT', '/event', event('put', event_id=PRIVATE_EVENT, format='Private', game='New Secret')), id='edit'),
    pytest.param(lambda site: site.send('PUT', '/event', event('put', game='Changed')), id='edit-another-event'),
    pytest.param(lambda site: app.lambda_handler({'action': 'updatePlayerPools'}, None), id='schedule'),
    pytest.param(lambda site: app.lambda_handler({'action': 'initBootstrap'}, None), id='bootstrap'),
  ])
  def test_private_event_stays_unpublished(self, site, monkeypatch, publish):
    monkeypatch.setattr(app.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(app, 'updatePlayersGroupsJson', Mock()) # bootstrap would drop ADMIN, who is not in Cognito
    site.send('POST', '/event', event())
    site.send('POST', '/event', event(event_id=PRIVATE_EVENT, format='Private'))
    site.s3.delete_object(Bucket='frontend-test', Key='events.json') # proves the request below published it again
    publish(site)
    assert site.public_event_ids() == {OPEN_EVENT}

  def test_deleting_an_event_does_not_publish_a_private_one(self, site):
    site.send('POST', '/event', event())
    site.send('POST', '/event', event(event_id=PRIVATE_EVENT, format='Private'))
    site.send('DELETE', '/event', query={'event_id': OPEN_EVENT})
    assert site.public_event_ids() == set()

  def test_host_edit_of_a_private_event_is_not_published(self, site):
    site.send('POST', '/event', event(event_id=PRIVATE_EVENT, format='Private'))
    site.s3.delete_object(Bucket='frontend-test', Key='events.json')
    site.send('PUT', '/event', event('put', event_id=PRIVATE_EVENT, format='Private', game='New Secret'), groups='host,player')
    assert site.public_event_ids() == set()

  @pytest.mark.xfail(strict=True, raises=AssertionError, reason='events.json is every stored field, not an approved list. Nothing private is stored today')
  def test_field_only_in_the_database_is_not_published(self, site):
    site.send('POST', '/event', event())
    boto3.resource('dynamodb').Table('events-test').update_item(
      Key={'event_id': OPEN_EVENT}, UpdateExpression='SET admin_note = :n', ExpressionAttributeValues={':n': 'secret'})
    app.updatePublicEventsJson()
    published = site.public('events.json')
    site.s3.delete_object(Bucket='frontend-test', Key='events.json') # so the check after every test does not fail too
    assert set(published[0]) <= PUBLIC_EVENT_FIELDS


class TestPlayers:
  def test_new_player(self, site):
    site.check_players(site.add_player())

  def test_edit_by_admin(self, site):
    user_id = site.add_player()
    body = every_field('/player', 'put', user_id=user_id, given_name='Pat', family_name='SecretFamily',
                       email='new-secret@example.com', phone_number='+15555550199', groups=['player', 'host'])
    site.send('PUT', '/player', body)
    site.check_players(user_id)
    assert set(site.public('players_groups.json')['Users'][user_id]['groups']) == {'player', 'host'}

  def test_edit_by_the_player(self, site, monkeypatch):
    user_id = site.add_player()
    # The fake Cognito needs a real sign-in for this call, so make the same change as an admin
    real_client = boto3.client
    def client(name, **kwargs):
      result = real_client(name, **kwargs)
      if name == 'cognito-idp':
        result.update_user_attributes = lambda UserAttributes, AccessToken: result.admin_update_user_attributes(
          UserPoolId=site.pool, Username=user_id, UserAttributes=[a for a in UserAttributes if a['Name'] != 'sub'])
      return result
    monkeypatch.setattr(app.boto3, 'client', client)
    body = every_field('/player/self', 'put', **{
      'user_id': user_id, 'given_name': 'Pat', 'family_name': 'SecretFamily', 'email': 'new-secret@example.com',
      'phone_number': '+15555550199', 'accessToken': 'secret-access-token', 'groups': ['player'], 'custom:prev_sub': 'previous-id'})
    site.send('PUT', '/player/self', body, user=user_id, groups='player')
    site.check_players(user_id)

  def test_full_refresh_from_cognito(self, site):
    user_id = site.add_player()
    site.send('GET', '/players', query={'refresh': 'yes'})
    site.check_players(user_id)
    assert site.public('players_groups.json')['Users'][user_id]['attrib'] == {'given_name': 'Pat', 'custom:prev_sub': 'previous-id'}


class TestTutorials:
  @pytest.fixture(autouse=True)
  def tutorials(self, site):
    for bgg_id in (1, 2):
      site.send('PUT', '/gametutorial', every_field(
        '/gametutorial', 'put', bgg_id=bgg_id, game='Test Game', type='video', content='https://example.com/video'))

  def test_only_approved_fields_are_published(self, site):
    assert set(site.public('game_tutorials.json')) == {'1', '2'}

  def test_delete(self, site):
    site.send('DELETE', '/gametutorial', query={'bgg_id': '1'})
    assert set(site.public('game_tutorials.json')) == {'2'}

  def test_refactor(self, site):
    app.lambda_handler({'action': 'refactorGameTutorials'}, None)
    assert set(site.public('game_tutorials.json')) == {'1', '2'}


def test_alert_settings_are_not_published(site):
  site.s3.put_object(Bucket='backend-test', Key='email_alert_preferences.json', Body=json.dumps(
    {'rsvp_all_debug': [], 'rsvp_all': [], 'rsvp_hosted': []}))
  site.send('PUT', '/alerts/player', {'user_id': ADMIN, 'alert_subscriptions': {'rsvp_all': True}})
  assert ADMIN in site.s3.get_object(Bucket='backend-test', Key='email_alert_preferences.json')['Body'].read().decode()
